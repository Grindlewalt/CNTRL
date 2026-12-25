"""Admin CLI:
  python -m backend.cli setup                        # first run: a login and a model provider
                             [--status | --add-user | --profile-only | --provider-only]
                             [--username U --password-stdin]
                             [--provider ID [--api-key-stdin] [--base-url URL] [--model M]] [--no-test]
                             # not asked, defaults printed; --profile-only asks:
                             [--network ask|allow|off] [--placement shared|vm|container]
                             [--[no-]services] [--[no-]packages] [--change-profile] [--yes]
  python -m backend.cli link [--browser] [--user U] [--address HOST:PORT] [--json]
                                   # sign in another computer (or a browser), once, for 10 minutes
  python -m backend.cli create-user <username> [password]  # omit it: hidden prompt
  python -m backend.cli guest-shell [project-slug]   # drop into the sandbox guest
  python -m backend.cli services-check               # probe the companion services
  python -m backend.cli paths [name]                 # resolved state paths
  python -m backend.cli migrate-state [--to DIR]     # move checkout state to the state dir
  python -m backend.cli backup [--if-configured]     # rclone the state to the remote
  python -m backend.cli restore [REMOTE] [--to DIR] [--secrets|--no-secrets] [--force]
  python -m backend.cli gitea-setup [--dry-run] [--user U] [--port N] [--password-stdin]
                                   [--reset-password] [--yes] [--access]  # install/configure Gitea
                                   # --access: only give every enabled account read on every repo
  python -m backend.cli docker-setup [--dry-run] [--rebuild] [--yes]  # build + enable Docker boxes
  python -m backend.cli doctor [--json]              # how far the install got; the next fix per stage
  python -m backend.cli import-skill <folder|https-git-url[#subdir]|clawhub:slug> [--name N] [--replace]
  python -m backend.cli dev-agent-setup [--refresh]   # the dev install's dev-agent project + skill
                                   # --refresh: also bring its copy of the code up to the checkout
"""
import asyncio
import getpass
import sys

from .auth import hash_password
from .db import get_db, init_db


async def create_user(username: str, password: str) -> None:
    await init_db()
    db = await get_db()
    try:
        await db.execute(
            "INSERT INTO users (username, password_hash) VALUES (?, ?) "
            "ON CONFLICT(username) DO UPDATE SET password_hash = excluded.password_hash",
            (username, hash_password(password)),
        )
        await db.commit()
    finally:
        await db.close()
    print(f"user '{username}' created/updated")


def guest_shell(slug: str | None) -> None:
    """Co-work in the guest from a terminal (you're already SSH'd to the Pi).
    Bridges this TTY to the running app's guest-shell Unix socket, which pins
    the guest and relays the PTY. Ctrl-] detaches without killing the guest."""
    import base64
    import fcntl
    import json
    import os
    import signal
    import socket
    import struct
    import termios
    import tty
    from .config import settings

    sock_path = settings.vm_dir / "guest-shell.sock"
    if not sock_path.exists():
        print(f"no guest-shell socket at {sock_path} — is the app running with "
              "guest_shell_enabled on?", file=sys.stderr)
        sys.exit(1)
    if not sys.stdin.isatty():
        print("guest-shell needs an interactive terminal", file=sys.stderr)
        sys.exit(1)

    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(str(sock_path))
    s.setblocking(False)

    def winsize():
        try:
            r, c, _, _ = struct.unpack(
                "HHHH", fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ,
                                    b"\0" * 8))
            return r, c
        except OSError:
            return 24, 80

    loop = asyncio.new_event_loop()
    rows, cols = winsize()
    init = {"type": "init", "rows": rows, "cols": cols}
    if slug:
        init["slug"] = slug
    s.sendall((json.dumps(init) + "\n").encode())

    old = termios.tcgetattr(sys.stdin)
    tty.setraw(sys.stdin.fileno())
    inbuf = {"data": b""}

    def on_stdin():
        try:
            data = os.read(sys.stdin.fileno(), 4096)
        except OSError:
            return
        if b"\x1d" in data:                          # Ctrl-] -> detach
            loop.stop()
            return
        frame = json.dumps({"type": "i", "data": base64.b64encode(data).decode()})
        s.sendall((frame + "\n").encode())

    def on_sock():
        try:
            chunk = s.recv(65536)
        except BlockingIOError:
            return
        if not chunk:
            loop.stop()
            return
        inbuf["data"] += chunk
        while b"\n" in inbuf["data"]:
            line, inbuf["data"] = inbuf["data"].split(b"\n", 1)
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "o":
                os.write(sys.stdout.fileno(), base64.b64decode(ev.get("data") or ""))
            elif ev.get("type") == "exit":
                loop.stop()

    def on_winch():
        r, c = winsize()
        s.sendall((json.dumps({"type": "r", "rows": r, "cols": c}) + "\n").encode())

    loop.add_reader(sys.stdin.fileno(), on_stdin)
    loop.add_reader(s.fileno(), on_sock)
    try:
        loop.add_signal_handler(signal.SIGWINCH, on_winch)
    except (NotImplementedError, ValueError):
        pass
    print("[co-working in the guest — Ctrl-] to detach]\r")
    try:
        loop.run_forever()
    finally:
        termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old)
        s.close()
        print("\r\n[detached from guest]")


def services_check() -> None:
    """Which companion services (derived from CNTRL_SERVICES_HOST unless set
    explicitly) answer a 1s TCP connect from here."""
    from .config import settings
    from .lan import probe
    print(f"services_host: {settings.services_host}")
    for r in asyncio.run(probe()):
        print(f"  {'ok  ' if r['reachable'] else 'DOWN'}  {r['service']:<14} {r['url']}")


def _prompt_password() -> str:
    if not sys.stdin.isatty():
        sys.exit("create-user: no terminal to read a password from — use "
                 "`python -m backend.cli setup --add-user --username U --password-stdin`")
    pw = getpass.getpass("password: ")
    if not pw:
        sys.exit("empty password refused")
    if getpass.getpass("again: ") != pw:
        sys.exit("passwords did not match")
    return pw


def main() -> None:
    if len(sys.argv) >= 3 and sys.argv[1] == "create-user":
        username = sys.argv[2]
        # argv is kept for scripts, but it lands in shell history and `ps`;
        # interactively, leave it off and type it at the hidden prompt
        password = sys.argv[3] if len(sys.argv) > 3 else _prompt_password()
        asyncio.run(create_user(username, password))
    elif len(sys.argv) >= 2 and sys.argv[1] == "setup":
        setup_command(sys.argv[2:])
    elif len(sys.argv) >= 2 and sys.argv[1] == "link":
        from . import locallink
        sys.exit(locallink.run(sys.argv[2:]))
    elif len(sys.argv) >= 2 and sys.argv[1] == "guest-shell":
        guest_shell(sys.argv[2] if len(sys.argv) > 2 else None)
    elif len(sys.argv) >= 2 and sys.argv[1] == "services-check":
        services_check()
    elif len(sys.argv) >= 2 and sys.argv[1] == "paths":
        paths(sys.argv[2] if len(sys.argv) > 2 else None)
    elif len(sys.argv) >= 2 and sys.argv[1] == "gitea-setup":
        from . import gitea_setup
        gitea_setup.run(sys.argv[2:])
    elif len(sys.argv) >= 2 and sys.argv[1] == "docker-setup":
        from . import docker_setup
        sys.exit(docker_setup.run(sys.argv[2:]))
    elif len(sys.argv) >= 2 and sys.argv[1] == "doctor":
        from . import doctor
        sys.exit(doctor.run(sys.argv[2:]))
    elif len(sys.argv) >= 2 and sys.argv[1] == "import-skill":
        import_skill_command(sys.argv[2:])
    elif len(sys.argv) >= 2 and sys.argv[1] == "dev-agent-setup":
        from . import devagent
        sys.exit(devagent.run(sys.argv[2:]))
    elif len(sys.argv) >= 2 and sys.argv[1] in ("migrate-state", "backup", "restore"):
        state_command(sys.argv[1], sys.argv[2:])
    else:
        print(__doc__.split("\n", 1)[1].rstrip())
        sys.exit(1)


def server_urls() -> list[str]:
    """Where to open the GUI: the mDNS name the running server advertises
    (`<instance>.local`), then each LAN IP, all on the configured port."""
    from . import lan
    from .config import settings
    try:
        from .main import app
        title = app.title
    except Exception:          # noqa: BLE001 — a URL hint is never fatal
        title = ""
    port = settings.lan_port
    hosts = [f"{lan.instance_name(title)}.local"] if settings.mdns else []
    try:
        hosts += lan.lan_ips()
    except Exception:          # noqa: BLE001
        pass
    return [f"http://{h}:{port}/" for h in dict.fromkeys(hosts)] \
        or [f"http://localhost:{port}/"]


def _ask(prompt: str, default: str = "") -> str:
    try:
        v = input(prompt).strip()
    except EOFError:
        sys.exit("\nsetup: input ended")
    return v or default


def _yes(prompt: str, default: bool) -> bool:
    v = _ask(f"{prompt} [{'Y/n' if default else 'y/N'}] ").lower()
    return default if not v else v.startswith("y")


def _stdin_line(what: str) -> str:
    line = sys.stdin.readline()
    if not line:
        sys.exit(f"setup: expected the {what} on stdin")
    return line.rstrip("\r\n")


MODEL_MENU_MAX = 15


def _price(m: dict) -> str:
    pi, po = m.get("price_in"), m.get("price_out")
    if pi is None and po is None:
        return ""
    if not pi and not po:
        return "free"
    # modelInfo.js's usd(): two places, three under a dime
    usd = lambda p: f"${p:.3f}".rstrip("0") if 0 < p < 0.1 else f"${p:.2f}"  # noqa: E731
    return f"{usd(pi or 0)} / {usd(po or 0)} per Mtok"


def _pick_model(offer: dict) -> str:
    """The numbered model menu: the default first, Enter takes it. A model that
    is not on the (short) list can be typed by its id."""
    rec, ids = offer["recommended"], {m["id"] for m in offer["models"]}
    models = sorted(offer["models"], key=lambda m: m["id"] != rec)[:MODEL_MENU_MAX]
    if len(models) < 2:
        return rec or ""
    print("   the model for new chats:")
    for i, m in enumerate(models, 1):
        price = _price(m)
        tag = "  (default)" if m["id"] == rec else ""
        print(f"   {i}) {m['label']}" + (f"  · {price}" if price else "") + tag)
    more = len(ids) - len(models)
    if more > 0:
        print(f"   …and {more} more: type a model's id")
    while True:
        pick = _ask("   choose a number [1]: ", "1")
        if pick.isdigit() and 1 <= int(pick) <= len(models):
            return models[int(pick) - 1]["id"]
        if pick in ids:
            return pick
        print("   not on the list")


def _pick(prompt: str, options: list[tuple[str, str]], default: str) -> str:
    """Numbered choice; Enter takes `default`. options = [(value, label)]."""
    for i, (v, label) in enumerate(options, 1):
        print(f"   {i}) {label}" + ("   (default)" if v == default else ""))
    while True:
        pick = _ask("   choose a number: ", "")
        if not pick:
            return default
        if pick.isdigit() and 1 <= int(pick) <= len(options):
            return options[int(pick) - 1][0]
        print("   not on the list")


def _profile_step(a, *, ask: bool, change: bool) -> dict | None:
    """The default profile's four answers: the flags, else (with `ask`, that is
    --profile-only) the person, else what the profile has now or the defaults.
    Returns {choices, change} for _apply_profile, or None to keep the existing
    default untouched."""
    from . import setup_api
    state = asyncio.run(setup_api.profile_state())
    cur, opts = state["current"], state["options"]
    if cur is not None:
        print(f"\ndefault profile: {cur['summary']}")
        if not change:
            print("   kept (change it: python -m backend.cli setup --profile-only)")
            return None
    flags = {k: v for k in ("network", "placement", "services", "packages")
             if (v := getattr(a, k)) is not None}
    choices = {**state["defaults"], **(cur["choices"] if cur else {})}
    if not opts[choices["placement"]]["available"]:
        choices["placement"] = state["defaults"]["placement"]
    choices.update(flags)
    if ask and not flags:
        print("   network, when an agent reaches a new site:")
        choices["network"] = _pick(prompt="", default=choices["network"], options=[
            ("ask", "ask me (deny until I approve it)"),
            ("allow", "allow it"), ("off", "no network at all")])
        where = [(k, label) for k, label in (
            ("shared", "the shared box"), ("vm", "each project in its own VM"),
            ("container", "each project in its own container (lighter, less isolated)"))
            if opts[k]["available"]]
        if len(where) > 1:
            print("   where projects run:")
            choices["placement"] = _pick(prompt="", options=where,
                                         default=choices["placement"])
        else:
            choices["placement"] = where[0][0]
            print(f"   where projects run: {where[0][1]}, the only choice on this host")
        if not opts["shared"]["available"]:
            print(f"      the shared box is not available: {opts['shared']['reason']}")
        choices["services"] = _yes("   may agents request services?", choices["services"])
        choices["packages"] = _yes("   may agents request packages?", choices["packages"])
    try:
        choices = asyncio.run(setup_api.check_profile_choices(choices))
    except setup_api.SetupError as e:
        sys.exit(f"setup: {e.detail}")
    return {"choices": choices, "change": change}


def _apply_profile(prof: dict | None, asked: bool = False) -> None:
    from . import setup_api
    if prof is None:
        return
    try:
        r = asyncio.run(setup_api.apply_profile(prof["choices"], change=prof["change"]))
    except setup_api.SetupError as e:
        print(f"profile not saved: {e.detail} (set it on the Profiles page)")
        return
    print(f"default profile {r['action']}: {r['summary']}")
    if not asked:
        print("   not asked; change it under Security > Profiles in the web app, or with: "
              "python -m backend.cli setup --profile-only")


def _choose_provider(setup_api) -> str:
    """The provider menu: a local server that answers here first, then the usual
    ones; the whole catalogue (some 180) only when asked for. "" = skip."""
    from .providers import ALIASES
    cat = setup_api.catalogue()
    here = asyncio.run(setup_api.local_servers())
    print("\n2. Connect a model provider")
    if here:
        print(f"   {setup_api.WEAK_LOCAL}")
    ids = [s["id"] for s in here]
    menu = [(s["id"], f"{s['label']}: running on this machine, " + (
        f"{len(s['models'])} model{'' if len(s['models']) == 1 else 's'}"
        if s["models"] else "no model yet")) for s in here]
    menu += [(p["id"], p["label"]) for p in cat
             if p["id"] in setup_api.POPULAR and p["id"] not in ids]
    if not menu:                    # a catalogue of the operator's own
        menu = [(p["id"], p["label"]) for p in cat]
    for i, (_, label) in enumerate(menu, 1):
        print(f"   {i}) {label}")
    known = {p["id"] for p in cat}
    if len(known) > len(menu):
        print(f"   …or type the id of any of the {len(known)} providers (? lists them)")
    print("   0) skip for now (add one later in Settings)")
    while True:
        pick = _ask("   choose a number [0]: ", "0").lower()
        if pick == "0":
            return ""
        if pick.isdigit() and 1 <= int(pick) <= len(menu):
            return menu[int(pick) - 1][0]
        if pick == "?":
            for p in cat:
                print(f"      {p['id']:<28} {p['label']}")
        elif ALIASES.get(pick, pick) in known:
            return ALIASES.get(pick, pick)
        else:
            print("   not on the list")


NO_LOCAL_MODEL = ("note: its models are unknown, so no default model is set and chats cannot "
                  "run on it yet. Later: python -m backend.cli setup --provider-only")


def _ask_provider(a, setup_api, pid: str) -> tuple[str, str, str] | None:
    """(key, base URL, model) for a provider someone chose at the terminal: the
    key is tested first, then the models it really has are offered. None = go
    back to the provider menu."""
    entry = setup_api._entry(pid)
    base, saved_anyway = a.base_url or "", False
    if entry["needs_key"]:
        print("   the key is stored on this server, never in the sandbox")
    while True:
        if not base and entry["needs_base_url"]:
            base = _ask(f"   its address (like {entry['base_url']}): ")
        key = (getpass.getpass("   API key (paste; hidden): ").strip()
               if entry["needs_key"] else "")
        try:
            setup_api.check_provider(pid, key, base, a.model or "")
        except setup_api.SetupError as e:
            print(f"   {e.detail}")
            if not _yes("   try again?", True):
                return None
            base = a.base_url or ""
            continue
        if a.no_test:
            offer = setup_api.offered_models(pid, [])
            break
        print("   checking… ", end="", flush=True)
        res = asyncio.run(setup_api.test_provider(pid, key, base))
        offer = setup_api.offered_models(pid, res["models_found"])
        if res["ok"] and (offer["models"] or entry["needs_key"]):
            print(f"ok, {len(res['models_found'])} models")
            break
        if res["ok"]:
            print(f"it answers, but {setup_api.no_models_message(pid)}")
        elif entry["needs_key"]:
            print(f"it did not work: {res['detail']}")
        else:
            print(setup_api.no_answer_message(pid, res["detail"]))
        pick = _ask("   Enter = try again, s = save it anyway, b = back"
                    + ("" if entry["needs_key"] else ", or type its address") + ": ")
        if pick.lower().startswith(("http://", "https://")):
            base = pick
        elif pick.lower().startswith("b"):
            return None
        elif pick.lower().startswith("s"):
            saved_anyway = True
            break
    model = (a.model or "").strip()
    if not model and not a.yes and not saved_anyway:
        model = _pick_model(offer)
    model = model or offer["recommended"] or ""
    if not model and not entry["needs_key"]:
        print("   " + NO_LOCAL_MODEL)
    return key, base, model


def _provider_step(a, tty: bool, scripted: bool,
                   offer_menu: bool) -> tuple[str, str, str, str]:
    """(provider id, key, base URL, model) from the flags or the terminal;
    ("", "", "", "") = none; model "" = the recommended one. Checks the entry
    and runs the test call; a script exits on a refusal, a person tries again."""
    from . import setup_api
    from .setup_api import SetupError
    named = "" if (a.provider or "none").lower() == "none" else a.provider.strip().lower()
    if tty and not scripted and (named or (offer_menu and not a.provider)):
        while True:
            pid = named or _choose_provider(setup_api)
            if not pid:
                return "", "", "", ""
            try:
                got = _ask_provider(a, setup_api, pid)
            except SetupError as e:
                sys.exit(f"setup: {e.detail}")
            if got is not None:
                return (pid, *got)
            named = ""
    if not named:
        return "", "", "", ""
    key = _stdin_line("API key").strip() if a.api_key_stdin else ""
    base, model = a.base_url or "", (a.model or "").strip()
    try:
        entry = setup_api._entry(named)
        setup_api.check_provider(named, key, base, model)
    except SetupError as e:
        sys.exit(f"setup: {e.detail}")
    if a.no_test:
        if not entry["needs_key"] and not model:
            print(NO_LOCAL_MODEL)
        return named, key, base, model
    res = asyncio.run(setup_api.test_provider(named, key, base))
    if not res["ok"]:
        sys.exit(f"setup: provider test failed: {res['detail']} (nothing was created; "
                 "--no-test skips the check)")
    found = res["models_found"]
    print(f"   ok, {len(found)} models")
    if model and found and model not in found:
        print(f"   note: the server does not list '{model}'; it is used as you typed it")
    elif not model and (found or not entry["needs_key"]):
        # the recommended one if it is really there, else the first that is
        model = setup_api.offered_models(named, found)["recommended"] or ""
        if not model and not entry["needs_key"]:
            sys.exit(f"setup: {setup_api.no_models_message(named)} (nothing was created)")
    return named, key, base, model


def _new_password(setup_api) -> str:
    """The hidden prompt, twice, until it is a password setup takes."""
    while True:
        pw = getpass.getpass(f"   password (at least {setup_api.MIN_PASSWORD} characters): ")
        if len(pw) < setup_api.MIN_PASSWORD:
            print(f"   at least {setup_api.MIN_PASSWORD} characters; a few unrelated "
                  "words beat one clever one")
        elif getpass.getpass("   again: ") != pw:
            print("   they did not match")
        else:
            return pw


def setup_command(args: list[str]) -> None:
    """The terminal twin of the web /setup page. It asks for a user name, a
    password and a model provider with its key; the rest gets the defaults,
    printed with where to change them. Scriptable with the flags (secrets on
    stdin, one per line, password first — never in argv, where `ps` can read
    them)."""
    import argparse
    from . import setup_api
    from .setup_api import SetupError

    ap = argparse.ArgumentParser(prog="python -m backend.cli setup")
    ap.add_argument("--username")
    ap.add_argument("--password-stdin", action="store_true")
    ap.add_argument("--provider", help="provider id, or 'none' to skip")
    ap.add_argument("--api-key-stdin", action="store_true")
    ap.add_argument("--base-url")
    ap.add_argument("--model", help="the provider's own model id to make the "
                    "default (default: the recommended one)")
    ap.add_argument("--no-test", action="store_true", help="skip the test call")
    ap.add_argument("--add-user", action="store_true",
                    help="add another login even though setup is done")
    ap.add_argument("--status", action="store_true",
                    help="print needed/done and the URLs; exit 0 iff needed")
    # the default security profile (the one new projects use)
    ap.add_argument("--network", choices=("ask", "allow", "off"),
                    help="new sites: ask me (default), allow, or no network")
    ap.add_argument("--placement", choices=("shared", "vm", "container"),
                    help="where projects run (default: the shared box, or a "
                    "container per project where only Docker can run them)")
    ap.add_argument("--services", action=argparse.BooleanOptionalAction, default=None,
                    help="agents may request services (default: yes, each one waits for you)")
    ap.add_argument("--packages", action=argparse.BooleanOptionalAction, default=None,
                    help="agents may request packages (default: yes, each one waits for you)")
    ap.add_argument("--change-profile", action="store_true",
                    help="re-apply the answers to an existing default profile")
    ap.add_argument("--profile-only", action="store_true",
                    help="only the default profile, asked question by question "
                    "(works after setup is done)")
    ap.add_argument("--list-providers", action="store_true",
                    help="print the provider ids --provider accepts, and exit")
    ap.add_argument("--provider-only", action="store_true",
                    help="only the provider step (works after setup is done)")
    ap.add_argument("--yes", action="store_true",
                    help="no questions: flags, else the defaults")
    a = ap.parse_args(args)
    tty = sys.stdin.isatty()
    scripted = a.password_stdin or a.api_key_stdin

    asyncio.run(init_db())
    exists = asyncio.run(setup_api.users_exist())
    if a.status:
        print("done" if exists else "needed")
        for url in server_urls():
            # while setup is open, the link carries the one-time token the
            # web /setup page needs (setup_api.setup_token)
            print(url if exists else setup_api.setup_link(url))
        sys.exit(1 if exists else 0)
    if a.profile_only:
        prof = _profile_step(a, ask=tty and not a.yes, change=True)
        _apply_profile(prof, asked=True)
        return
    if a.list_providers:
        for p in setup_api.catalogue():
            print(f"{p['id']:<16} {p['label']}"
                  + ("" if p.get("needs_key", True) else "   (no key; local)"))
        return
    if a.provider_only:
        if not a.provider and not tty:
            sys.exit("setup: no terminal — pass --provider ID (and --api-key-stdin)")
        pid, key, base, model = _provider_step(a, tty, scripted, offer_menu=True)
        if not pid:
            return
        try:
            r = setup_api.store_provider(pid, key, base, model)
        except SetupError as e:
            sys.exit(f"setup: {e.detail}")
        print(f"provider {pid} saved" + (f" · default model {r['default']}"
                                         if r.get("default") else ""))
        return
    if exists and not a.add_user:
        print("setup is already done (a login exists). To add another login: "
              "python -m backend.cli setup --add-user", file=sys.stderr)
        sys.exit(1)
    if not tty and not (a.username and a.password_stdin):
        print("setup: no terminal — pass --username and --password-stdin",
              file=sys.stderr)
        sys.exit(2)

    # 1. the login
    print("\n1. Create your login")
    you = getpass.getuser()
    you = you if setup_api.USERNAME_RE.match(you) and you != "root" else ""
    username = a.username or _ask("   user name" + (f" [{you}]" if you else "") + ": ", you)
    password = _stdin_line("password") if a.password_stdin else _new_password(setup_api)
    try:
        username = setup_api.validate_credentials(username, password)
    except SetupError as e:
        sys.exit(f"setup: {e.detail}")

    # 2. the provider (skipped by --add-user unless one is named)
    pid, key, base, model = _provider_step(a, tty, scripted,
                                           offer_menu=not a.add_user)

    # 3. the default security profile (skipped by --add-user): never asked here
    prof = None if a.add_user else _profile_step(a, ask=False, change=a.change_profile)

    # 4. finish
    try:
        if exists:
            asyncio.run(add_user(username, password))
        else:
            asyncio.run(setup_api.create_first_user(username, password))
            setup_api.drop_setup_token()
    except SetupError as e:
        sys.exit(f"setup: {e.detail}")
    print(f"\nlogin '{username}' created")
    if pid:
        try:
            r = setup_api.store_provider(pid, key, base, model)
            print(f"provider {pid} saved" + (f" · default model {r['default']}"
                                             if r.get("default") else ""))
        except SetupError as e:
            print(f"provider not saved: {e.detail} (add it in Settings)")
    elif not a.add_user:
        print("no model provider yet, so agents cannot answer. Add one: "
              "python -m backend.cli setup --provider-only")
    if prof is not None:
        _apply_profile(prof)
    urls = server_urls()
    print("\nopen " + urls[0] + ("   (or " + ", ".join(urls[1:]) + ")"
                                  if len(urls) > 1 else ""))
    print("check it: python -m backend.cli doctor   ·   sign in a terminal: "
          "python -m backend.cli link")


async def add_user(username: str, password: str) -> None:
    """A further login; refuses an existing name (create-user overwrites)."""
    from .setup_api import SetupError
    await init_db()
    db = await get_db()
    try:
        cur = await db.execute(
            "INSERT OR IGNORE INTO users (username, password_hash) VALUES (?, ?)",
            (username, hash_password(password)))
        await db.commit()
        if cur.rowcount != 1:
            raise SetupError(409, f"a login named '{username}' already exists")
    finally:
        await db.close()


_PATHS = ("state_dir", "data_dir", "db_path", "memory_dir", "projects_dir",
          "skills_dir", "agents_dir", "tools_dir", "vm_dir")


def paths(name: str | None) -> None:
    """One path (for scripts: `VM_DIR=$(python -m backend.cli paths vm_dir)`)
    or all of them, resolved exactly as the service resolves them."""
    from .config import settings
    if name:
        if name not in _PATHS:
            print(f"unknown path '{name}' (one of: {', '.join(_PATHS)})", file=sys.stderr)
            sys.exit(1)
        print(getattr(settings, name))
        return
    for n in _PATHS:
        print(f"{n:13} {getattr(settings, n)}")
    if settings.legacy_layout:
        print("\nnote: running from the legacy in-checkout layout; "
              "run `python -m backend.cli migrate-state`")


def state_command(cmd: str, args: list[str]) -> None:
    import argparse
    from pathlib import Path
    from . import backup
    from .statemigrate import MigrateError, migrate_state

    ap = argparse.ArgumentParser(prog=f"python -m backend.cli {cmd}")
    if cmd == "migrate-state":
        ap.add_argument("--to", type=Path)
    elif cmd == "backup":
        ap.add_argument("--if-configured", action="store_true",
                        help="exit 0 when no remote is set or rclone is missing (the timer)")
    else:
        ap.add_argument("remote", nargs="?")
        ap.add_argument("--to", type=Path)
        ap.add_argument("--secrets", action=argparse.BooleanOptionalAction,
                        default=None)
        ap.add_argument("--force", action="store_true")
    a = ap.parse_args(args)
    try:
        if cmd == "migrate-state":
            lines = migrate_state(a.to)
        elif cmd == "backup":
            if a.if_configured and not backup.valid_remote(backup.load_config()["remote"]):
                print("backups not configured (no remote) — skipping")
                return
            if a.if_configured and not backup.rclone_path():
                # not a failed unit every hour: Settings and the doctor say it
                print(f"NOT backed up, rclone is not installed: {backup.INSTALL_HINT}")
                return
            st = backup.run_backup()
            lines = [f"backed up {st['bytes']:,} bytes to {st['remote']} "
                     f"in {st['seconds']}s"]
        else:
            lines = backup.restore(a.remote, a.to, a.secrets, a.force)
    except (MigrateError, backup.BackupError) as e:
        print(f"{cmd}: {e}", file=sys.stderr)
        sys.exit(1)
    for line in lines:
        print(line)


def import_skill_command(args: list[str]) -> None:
    """Vendor an OpenClaw skill into skills/oc-<name>/, pinned and NOT
    granted — grant it on the Tools page after reading it."""
    import argparse
    from .skillimport import SkillImportError, import_skill

    ap = argparse.ArgumentParser(prog="python -m backend.cli import-skill")
    ap.add_argument("source")
    ap.add_argument("--name", help="register under this tool name instead")
    ap.add_argument("--replace", action="store_true",
                    help="re-import over an existing copy (re-pins, revokes the grant)")
    a = ap.parse_args(args)
    asyncio.run(init_db())
    try:
        r = import_skill(a.source, name=a.name, replace=a.replace)
    except SkillImportError as e:
        print(f"import-skill: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"imported {r['name']} -> skills/{r['slug']} ({r['files']} files, "
          f"ref {r['ref'] or '-'}) — not granted")
    for f in r["flags"]:
        print(f"  flag  {f['trigger']:<14} {f['file']}")
    for q in r["requirements"]:
        print(f"  {'ok  ' if q['met'] else 'NEED'}  {q['kind']:<11} {q['name']}"
              + (f"  ({q['reason']})" if q["reason"] else ""))
    for h in r["install_hints"]:
        print(f"  hint  {h}  (not run)")
    if r["blocked"]:
        print(f"  blocked: {r['blocked']}")


if __name__ == "__main__":
    main()
