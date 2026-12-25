"""`python -m backend.cli doctor [--json]`: where this install stands, stage by
stage, and the one command that moves each unfinished stage forward.

The installer's `--check` answers "can this machine host CNTRL" before there is
a venv; this answers "how far did the install get" once there is one. Both are
written for a person AND for an installing agent (docs/AGENT-INSTALL.md): each
stage says who can do the fix — `agent` (a plain command as the service user)
or `human` (sudo, BIOS, a password or an API key only the person has).

What only the running service can know (does its process reach Docker and KVM,
which runtime would a turn use) is asked of the service itself, over loopback
(backend/locallink.py); while it does not answer, the same questions are put from
this shell and the report says so: a shell may have a group the service lacks.

Read-only: nothing here starts, writes or installs anything, and no model call
is billed. Exit 0 when every required stage is ok, 1 otherwise (optional stages
never fail the run).
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .config import CONFIG_DIR, settings
from .version import __version__

USAGE = "usage: python -m backend.cli doctor [--json]"


def unit_name() -> str:
    """cntrl.service, or cntrl-<name>.service for a named instance: the unit
    is named after its config dir exactly as install.sh names both. An install
    from before the rename that the installer has not upgraded yet still runs
    from ~/.config/jarvis[-<name>] as jarvis[-<name>].service."""
    d = CONFIG_DIR.name
    return f"{d}.service" if d.startswith(("cntrl", "jarvis")) else "cntrl.service"


def _stage(sid: str, title: str, ok: bool | None, detail: str = "", fix: str = "",
           who: str = "agent", optional: bool = False) -> dict:
    # ok None = not applicable here (skipped), never a failure: like a passed stage it
    # carries no fix. (It used to keep one: on a KVM host without Docker the skipped
    # docker stage told the agent to hand "install Docker" to the person.)
    todo = ok is False
    return {"id": sid, "title": title, "ok": ok, "optional": optional,
            "detail": detail, "fix": fix if todo else "", "who": who if todo else ""}


def _systemctl(*args: str) -> str:
    if not shutil.which("systemctl"):
        return ""
    try:
        r = subprocess.run(["systemctl", "--user", *args], capture_output=True,
                           text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip()


STEADY_SECONDS = 60       # a service that restarted by itself is trusted again after this


def _unit_state(unit: str) -> tuple[bool, bool, str]:
    """(active, steady, detail). Not steady: systemd keeps restarting it, which
    `is-active` alone reports as active in between."""
    kv = dict(line.partition("=")[::2] for line in _systemctl(
        "show", unit, "-p", "ActiveState,SubState,NRestarts,ActiveEnterTimestampMonotonic"
    ).splitlines())
    n = int(kv.get("NRestarts") or 0) if (kv.get("NRestarts") or "0").isdigit() else 0
    times = f"{n} time{'' if n == 1 else 's'}"
    if kv.get("SubState") == "auto-restart":
        return False, False, f"it stops by itself; systemd has restarted it {times}"
    if kv.get("ActiveState") != "active":
        return False, True, "installed, not running"
    since = kv.get("ActiveEnterTimestampMonotonic") or ""
    up = time.monotonic() - int(since) / 1e6 if since.isdigit() else STEADY_SECONDS
    if n and up < STEADY_SECONDS:
        return True, False, f"it restarted by itself {times}, last {max(0, int(up))} s ago"
    return True, True, "active"


def _user() -> str:
    import getpass
    return getpass.getuser()


def _linger() -> bool | None:
    """None where there is no loginctl to ask (not a failure)."""
    if not shutil.which("loginctl"):
        return None
    try:
        r = subprocess.run(["loginctl", "show-user", _user(), "-p", "Linger", "--value"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() == "yes"


def _health(port: int) -> bool:
    import httpx
    try:
        return httpx.get(f"http://127.0.0.1:{port}/api/health", timeout=3).status_code == 200
    except httpx.HTTPError:
        return False


def _serves_web_ui(port: int) -> bool:
    """The app decides at startup whether there is a web UI to serve, so one built
    later is a 404 until it restarts. True when it cannot be asked."""
    import httpx
    try:
        r = httpx.get(f"http://127.0.0.1:{port}/", timeout=3)
    except httpx.HTTPError:
        return True
    return r.status_code == 200 and "html" in r.headers.get("content-type", "")


def _port_busy(port: int) -> bool:
    import socket
    with socket.socket() as c:
        c.settimeout(1)
        return c.connect_ex(("127.0.0.1", port)) == 0


def _free_port(start: int) -> int:
    ours = {settings.lan_port, settings.pages_port, settings.gitea_port}
    return next((p for p in range(start, start + 200)
                 if p not in ours and not _port_busy(p)), start)


def _set_env(name: str, value, *units: str) -> str:
    """One command that sets a value in the config file (the last one wins) and
    restarts what reads it."""
    return (f"echo {name}={value} >> {CONFIG_DIR / 'env'} && "
            f"systemctl --user restart {' '.join(units)}")


async def _db_facts() -> dict:
    from . import setup_api
    from .db import init_db
    await init_db()
    out = {"login": await setup_api.users_exist(), "profile": None}
    try:
        cur = (await setup_api.profile_state())["current"]
        out["profile"] = cur and cur["summary"]
    except Exception:          # noqa: BLE001 — advice only; a stage says unknown
        out["profile"] = None
    return out


def _provider() -> tuple[bool, str]:
    from . import providers
    try:
        pid = providers.default_provider()
        p = providers.provider(pid)
    except Exception as e:     # noqa: BLE001
        return False, f"no default provider ({type(e).__name__})"
    if providers.needs_key(p) and not providers.api_key(pid):
        return False, f"default provider {pid} has no API key"
    return True, f"default provider {pid}"


async def turn_facts() -> dict:
    """Where an agent turn of a new project, and one of a chat without a project,
    would run and what is in the way, as THIS process sees it: its groups, its
    settings. The running service answers with it on /api/local/status."""
    from . import profiles
    from .db import get_db
    from .vm import boxes, docker_runtime, lifecycle, placement
    db = await get_db()
    try:
        prof = await profiles.current_default(db)
    finally:
        await db.close()
    prof = prof or profiles.default_body()          # what the first use would create
    eff = placement.resolve(None, prof, "new-project")
    in_docker = boxes.enabled() and eff.get("runtime") == "docker"
    kvm = [name for name, ok in (
        ("/dev/kvm", os.access("/dev/kvm", os.R_OK | os.W_OK)),
        ("/dev/vhost-vsock", os.path.exists("/dev/vhost-vsock")),
        ("guest image", lifecycle.base_built())) if not ok]
    on = bool(settings.docker_enabled and boxes.enabled())
    problem = None
    if on:
        d = await docker_runtime.availability(refresh=True)
        problem = None if d["available"] else (d["reason"] or "not available")
        if problem is None:
            rc, _, _ = await docker_runtime.cli.run(
                "image", "inspect", settings.docker_image_turn, timeout=20)
            problem = None if rc == 0 else NO_BOX_IMAGE
    return {"runs_in": "docker" if in_docker else "kvm",
            "chats_in": "docker" if placement.for_chat()["runtime"] == "docker" else "kvm",
            "place": profiles.setup_choices(prof)["placement"],
            "kvm_missing": kvm, "docker_on": on, "docker_problem": problem}


NO_BOX_IMAGE = "the Docker box image is not built"
_PLACE = {"shared": "the shared box", "vm": "a VM per project",
          "container": "a container per project"}


def _in_docker_group(user: str) -> bool:
    """On the group's list, whether or not this process started before that."""
    try:
        import grp
        return user in grp.getgrnam("docker").gr_mem
    except (KeyError, ImportError):
        return False


def _docker_fix(facts: dict, inside: bool, shell_problem: str | None,
                repo, py: str, unit: str) -> tuple[str, str, str]:
    """(what is wrong, the one command, who) for a Docker that cannot carry turns."""
    problem = facts["docker_problem"] or shell_problem or ""
    if shutil.which(settings.docker_bin) is None:
        return "Docker is not installed", f"bash {repo}/scripts/install.sh", "human"
    if "permission denied" in problem.lower():
        user = _user()
        # systemd's user manager keeps the groups it started with, and so does the
        # service under it: only starting that manager again gives it the new one
        again = f"sudo systemctl restart user@{os.getuid()}.service"
        if _in_docker_group(user):
            return (f"{'the service' if inside else 'this login'} started before {user} joined "
                    "the docker group (the fix restarts all your user services)", again, "human")
        return (f"{user} is not in the docker group (the fix restarts all your user services)",
                f"sudo usermod -aG docker {user} && {again}", "human")
    if not facts["docker_on"]:
        if inside and settings.docker_enabled and settings.vm_boxes_enabled:
            return ("switched on after the service started",
                    f"systemctl --user restart {unit}", "agent")
        if shell_problem is None:
            return ("Docker works here, but its boxes are not set up",
                    f"{py} -m backend.cli docker-setup && systemctl --user restart {unit}",
                    "agent")
    if "setfacl" in problem:
        return problem, f"bash {repo}/scripts/install.sh", "human"
    if problem == NO_BOX_IMAGE:
        return problem, f"{py} -m backend.cli docker-setup", "agent"
    return problem, "sudo systemctl enable --now docker", "human"


def _runtime_stages(facts: dict, inside: bool, repo, py: str, unit: str) -> list[dict]:
    """KVM, Docker, and whether a turn can run where the default profile puts projects
    and where chats without a project go. What those two use has to work; the rest is
    reported, never required."""
    out = []
    missing = facts["kvm_missing"]
    devices = [m for m in missing if m.startswith("/dev/")]
    shell_problem = None
    if not facts["docker_on"] and shutil.which(settings.docker_bin):
        from .docker_setup import check_docker
        shell_problem = check_docker()
    docker_ready = facts["docker_on"] and not facts["docker_problem"]
    in_docker = facts["runs_in"] == "docker"
    chats = facts.get("chats_in")          # None: a service from before this was asked
    # this host has KVM, so chats without a project stay in the shared box whatever
    # Docker can do. (Without /dev/kvm they move to Docker once its boxes are on.)
    chats_need_kvm = chats == "kvm" and (facts["docker_on"] or "/dev/kvm" not in missing)

    if devices:
        out.append(_stage("kvm", "KVM runtime",
                          None if docker_ready and not chats_need_kvm else False,
                          "missing " + ", ".join(devices)
                          + ("" if docker_ready or chats_need_kvm
                             else "; or use Docker instead"),
                          f"bash {repo}/scripts/install.sh --check", who="human",
                          optional=(docker_ready or in_docker) and not chats_need_kvm))
        kvm_fix = out[-1]
    else:
        out.append(_stage("image", "guest golden image (KVM)", not missing,
                          str(settings.vm_dir) + ("" if not missing else ", not built (~10 min)"),
                          f"VM_DIR={settings.vm_dir} bash {repo}/vm/build_base.sh",
                          optional=in_docker and docker_ready and not chats_need_kvm))
        kvm_fix = out[-1]

    if docker_ready:
        out.append(_stage("docker", "Docker boxes", True, "ready"))
    else:
        what, fix, who = _docker_fix(facts, inside, shell_problem, repo, py, unit)
        needed = in_docker or bool(devices)
        # a KVM host nobody gave Docker to does not need it: not applicable there
        ok = False if needed or shutil.which(settings.docker_bin) else None
        out.append(_stage("docker", "Docker boxes", ok, what, fix, who=who,
                          optional=not needed))
    docker_fix = out[-1]

    where = _PLACE["container" if in_docker else facts["place"]]
    seen = ("checked inside the running service" if inside else
            "checked from this shell, not from the service")
    title = "agent turns can run"
    if in_docker and docker_ready:
        out.append(_stage("turns", title, True, f"in Docker, {where} ({seen})"))
    elif not in_docker and not missing:
        out.append(_stage("turns", title, True, f"in KVM, {where} ({seen})"))
    elif not in_docker and docker_ready:
        out.append(_stage(
            "turns", title, False,
            f"new projects run in {where}, which needs KVM ({', '.join(missing)} missing); "
            f"Docker is ready ({seen})",
            f"{py} -m backend.cli setup --profile-only --placement container --yes"))
    else:
        # the runtime itself is what is wrong: its own stage says how to fix it.
        # Without KVM devices Docker is the way that needs no trip to the BIOS.
        via = docker_fix if in_docker or devices else kvm_fix
        out.append(_stage("turns", title, False, f"{where}: {via['detail']} ({seen})",
                          via["fix"], who=via["who"]))
    if chats is None:
        return out

    title = "chats without a project can run"
    if chats_need_kvm or not missing:
        where, ok, via = "in KVM, the shared box", not missing, kvm_fix
    else:
        where, ok, via = "in Docker, a small container per chat", docker_ready, docker_fix
    out.append(_stage("chats", title, ok,
                      f"{where} ({seen})" if ok else f"{where}: {via['detail']} ({seen})",
                      via["fix"], who=via["who"]))
    return out


def _model_stage(py: str) -> dict:
    """The default model's provider takes the key and still has the model: one
    free listing call, never a completion."""
    from . import providers, setup_api
    title = "default model answers"
    human = f"{py} -m backend.cli setup --provider-only"
    try:
        pid, mid = providers.split_id(providers.default_model())
        p = providers.provider(pid or providers.default_provider())
        r = asyncio.run(providers.test_provider(p["id"], free=True))
    except Exception as e:     # noqa: BLE001 — a report line, never a crash
        return _stage("model", title, False, f"could not check it ({type(e).__name__})",
                      human, who="human")
    full = f"{p['id']}/{mid}"
    if r["ok"] is None:
        return _stage("model", title, None, f"{full}: {r['detail']}")
    known = setup_api.LOCAL_SERVERS.get(p["id"], {})
    if not r["ok"]:
        # a server of the operator's own that is down is started, not re-keyed
        start = known.get("start") if "reach" in r["detail"] else None
        return _stage("model", title, False, f"{full}: {r['detail']}", start or human,
                      who="human")
    if mid in r["models_found"] or not r["models_found"] and providers.needs_key(p):
        return _stage("model", title, True, f"{full}, the key works" if providers.needs_key(p)
                      else full)
    if providers.needs_key(p):
        # many clouds serve aliases they do not list, so this is not a failure
        return _stage("model", title, True, f"{full}, the key works (the provider does not "
                      "list this model by that name)")
    return _stage("model", title, False, f"{p['label']} does not have {mid}",
                  f"ollama pull {mid}" if p["id"] == "ollama" else human, who="human")


DISK_LOW, DISK_FULL = 5, 1       # GB free: say so, and call it broken


def _disk_stage() -> dict:
    d = settings.state_dir if settings.state_dir.exists() else Path.home()
    free = shutil.disk_usage(d).free / 1e9
    return _stage("disk", "free disk space", free >= DISK_LOW, f"{free:.1f} GB free at {d}",
                  f"du -xh --max-depth=2 {d} | sort -h | tail -20", who="human",
                  optional=free >= DISK_FULL)


def stages() -> list[dict]:
    from . import locallink
    repo = settings.base_dir
    py = f"{repo}/.venv/bin/python"
    unit = unit_name()
    port = settings.lan_port
    healthy = _health(port)
    out = []

    out.append(_stage("venv", "python venv + dependencies", True, sys.prefix))

    dist = Path(repo) / "frontend" / "dist" / "index.html"
    if dist.exists() and healthy and not _serves_web_ui(port):
        out.append(_stage("frontend", "web UI built", False,
                          "built after the service started, which does not serve it yet",
                          f"systemctl --user restart {unit}"))
    else:
        out.append(_stage("frontend", "web UI built", dist.exists(),
                          str(dist.parent) + ("" if dist.exists() else " is not there"),
                          # without npm the installer brings a Node of its own
                          f"cd {repo}/frontend && npm ci && npm run build" if shutil.which("npm")
                          else f"bash {repo}/scripts/install.sh"))

    env = CONFIG_DIR / "env"
    out.append(_stage("config", "config file", env.exists(),
                      str(env) + ("" if env.exists() else " is not there"),
                      f"bash {repo}/scripts/install.sh"))

    unit_file = Path.home() / ".config" / "systemd" / "user" / unit
    logs = f"journalctl --user -u {unit} -n 50 --no-pager"
    active = steady = False
    if not unit_file.exists():
        out.append(_stage("service", f"{unit} running", False, "unit not installed",
                          f"bash {repo}/scripts/install.sh"))
    else:
        active, steady, detail = _unit_state(unit)
        out.append(_stage("service", f"{unit} running", active and steady,
                          detail + ("" if steady else "; its log says why"),
                          f"systemctl --user restart {unit}" if steady else logs))
        linger = _linger()
        out.append(_stage("linger", "service survives logout", linger,
                          "" if linger else "systemd linger is off",
                          f"sudo loginctl enable-linger {_user()}", who="human"))

    detail, fix = f"http://127.0.0.1:{port}/api/health", logs
    if not healthy and not active and _port_busy(port):
        detail = f"another program has port {port}"
        fix = f"bash {repo}/scripts/install.sh --port {_free_port(port + 1)}"
    elif not healthy and not active:
        fix = f"systemctl --user restart {unit}"
    out.append(_stage("health", f"answers on port {port}", healthy,
                      detail if healthy or "another" in detail else f"no answer at {detail}", fix))

    status = locallink.ask_service() if healthy else None
    db = asyncio.run(_db_facts())
    turns = status["turns"] if status else asyncio.run(turn_facts())
    out += _runtime_stages(turns, status is not None, repo, py, unit)

    out.append(_stage("login", "first login created", db["login"],
                      "" if db["login"] else "or open the one-time link that "
                      "`setup --status` prints", f"{py} -m backend.cli setup", who="human"))
    ok, detail = _provider()
    out.append(_stage("provider", "model provider with a key", ok, detail,
                      f"{py} -m backend.cli setup --provider-only", who="human"))
    if ok:
        out.append(_model_stage(py))
    out.append(_stage("profile", "default security profile", bool(db["profile"]),
                      db["profile"] or "none yet",
                      f"{py} -m backend.cli setup --profile-only --yes"))
    out.append(_disk_stage())

    gitea_ok, gitea_detail, gitea_fix = None, "not set up", f"{py} -m backend.cli gitea-setup"
    if settings.gitea_enabled:
        from .gitea_setup import _healthy
        gitea_ok = _healthy()
        gitea_detail = "running" if gitea_ok else "enabled, not answering"
        if not gitea_ok and _port_busy(settings.gitea_port):
            gitea_detail = f"another program has port {settings.gitea_port}"
            gitea_fix += f" --port {_free_port(settings.gitea_port + 1)}"
        gaps = _gitea_gaps() if gitea_ok else []
        if gaps:
            gitea_ok = False
            gitea_detail = (f"running; {', '.join(sorted({g['login'] for g in gaps}))} "
                            f"cannot open every repo yet ({len(gaps)} grants missing)")
            gitea_fix = f"{py} -m backend.cli gitea-setup --access"
    out.append(_stage("gitea", "Gitea (agent pull requests)",
                      gitea_ok if settings.gitea_enabled else False,
                      gitea_detail, gitea_fix, optional=True))
    out.append(_search_stage())
    out.append(pages_stage())
    out.append(_backup_stage())
    return out


def _backup_stage() -> dict:
    """Off is fine; on and not running is not, and the timer does not fail over it."""
    from . import backup
    title = "backups"
    cfg = backup.load_config()
    if not backup.valid_remote(cfg["remote"]):
        return _stage("backups", title, None, "off (no remote set: Settings > Backup)", optional=True)
    if not backup.rclone_path(cfg):
        return _stage("backups", title, False, "a remote is set, but rclone is not installed: "
                      "nothing is backed up", backup.INSTALL_COMMAND or backup.INSTALL_HINT,
                      who="human", optional=True)
    return _stage("backups", title, True, f"to {cfg['remote']}", optional=True)


def pages_stage() -> dict:
    """The pages server answers on its port and sends the sandbox CSP (without it a
    published page could use the operator's login: see backend/pages_server.py)."""
    import httpx
    title = "published pages server"
    unit = f"{unit_name().removesuffix('.service')}-pages.service"
    fix = f"systemctl --user restart {unit}"
    if not settings.pages_enabled:
        return _stage("pages", title, None, "off (pages_enabled)", optional=True)
    try:
        r = httpx.get(f"http://127.0.0.1:{settings.pages_port}/p/doctor-probe/", timeout=3)
    except httpx.HTTPError as e:
        return _stage("pages", title, False, f"not answering on :{settings.pages_port} "
                      f"({type(e).__name__})", fix, optional=True)
    if "sandbox" not in r.headers.get("content-security-policy", ""):
        return _stage("pages", title, False,
                      "answers, but without the sandbox header: something else is on "
                      f"port {settings.pages_port}",
                      _set_env("CNTRL_PAGES_PORT", _free_port(settings.pages_port + 1),
                               unit_name(), unit), optional=True)
    return _stage("pages", title, True, f"answering on :{settings.pages_port}", optional=True)


def _search_stage() -> dict:
    """One canary query: how many engines answer and whether the results are on topic."""
    from . import webtools
    title = "web search (SearXNG)"
    # engines blocked or rate-limited: it mostly passes by itself, so look again
    fix = f"{settings.base_dir}/.venv/bin/python -m backend.cli doctor"
    later = " (try again in an hour, or name other engines: CNTRL_SEARXNG_ENGINES)"
    r = asyncio.run(webtools.search_probe())
    if not r["ok"]:
        return _stage("search", title, False, f"{settings.searxng_url} did not answer a search: "
                      + r["error"].partition(" for url")[0].splitlines()[0],
                      _set_env("CNTRL_SEARXNG_URL", "http://HOST:8080", unit_name()),
                      who="human", optional=True)
    if r["results"] and r["relevant"] * 2 < r["results"]:
        return _stage("search", title, False,
                      f"results do not match the query ({r['relevant']} of {r['results']} "
                      f"relevant). {r['health'] or ''}".strip() + later, fix, optional=True)
    if r["health"] or not r["results"]:
        return _stage("search", title, False,
                      (r["health"] or "no results for the canary query") + later, fix,
                      optional=True)
    return _stage("search", title, True,
                  f"all engines answered, {r['relevant']} relevant results", optional=True)


def _gitea_gaps() -> list[dict]:
    """Enabled Gitea accounts that cannot open a repo yet (read-only: nothing is
    granted here). [] when Gitea cannot be asked."""
    from . import gitea
    if not gitea.enabled():
        return []
    try:
        return asyncio.run(gitea.backfill_access(dry=True))["missing"]
    except Exception:
        return []


def _headline(st: list[dict]) -> str:
    """The report in one line."""
    todo = [s for s in st if s["ok"] is False and not s["optional"]]
    if todo:
        return (f"not ready, {len(todo)} thing{'' if len(todo) == 1 else 's'} to fix, "
                f"first: {todo[0]['title']}")
    turns = next((s["detail"] for s in st if s["id"] == "turns"), "")
    return "ready" + (f". Agent turns run {turns}" if turns else "")


def summary(st: list[dict]) -> dict:
    todo = [s for s in st if s["ok"] is False and not s["optional"]]
    return {"ready": not todo, "version": __version__, "unit": unit_name(),
            "port": settings.lan_port,
            "config_dir": str(CONFIG_DIR), "state_dir": str(settings.state_dir),
            "repo_dir": str(settings.base_dir), "summary": _headline(st),
            "next": todo[0]["id"] if todo else None, "stages": st}


def _print_report(rep: dict) -> None:
    """The headline, what needs doing with one command each, then the rest."""
    print(f"CNTRL {rep['version']}: {rep['summary']}")
    by = {True: [], None: [], "todo": [], "opt": []}
    for s in rep["stages"]:
        by[s["ok"] if s["ok"] is not False else "opt" if s["optional"] else "todo"].append(s)
    shown = set()
    for key, head in (("todo", "To fix"), ("opt", "Optional")):
        if by[key]:
            print(f"\n{head}")
        for s in by[key]:
            print(f"  {s['title']}: {s['detail'] or 'not done'}")
            if s["fix"] in shown:
                print("      (the same command fixes it)")
            else:
                print(f"      {s['fix']}")
            shown.add(s["fix"])
    if by[True]:
        print("\nFine")
        for s in by[True]:
            print(f"  {s['title']:<30} {s['detail']}".rstrip())
    if by[None]:
        print("\nNot used here")
        for s in by[None]:
            print(f"  {s['title']:<30} {s['detail']}".rstrip())


def run(args: list[str]) -> int:
    if any(a not in ("--json",) for a in args):
        print(USAGE, file=sys.stderr)
        return 64
    rep = summary(stages())
    if "--json" in args:
        print(json.dumps(rep, indent=1))
    else:
        _print_report(rep)
    return 0 if rep["ready"] else 1
