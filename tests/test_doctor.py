"""backend.cli doctor: read-only install report, one stage per step, each
unfinished one with its fix and who can do it (docs/AGENT-INSTALL.md)."""
import json
import time
import types

import httpx
import pytest

from backend import doctor, providers
from backend.config import settings
from backend.db import init_db


def test_unknown_flag_prints_usage(capsys):
    assert doctor.run(["--fix"]) == 64
    assert "usage" in capsys.readouterr().err


def test_json_shape(capsys, monkeypatch, tmp_env):
    monkeypatch.setattr(doctor, "_health", lambda port: False)
    rc = doctor.run(["--json"])
    d = json.loads(capsys.readouterr().out)
    assert rc == (0 if d["ready"] else 1)
    ids = [s["id"] for s in d["stages"]]
    for want in ("venv", "frontend", "config", "service", "health", "docker",
                 "login", "provider", "profile", "gitea"):
        assert want in ids, want
    for s in d["stages"]:
        assert s["ok"] in (True, False, None)
        if s["ok"] is False:
            assert s["fix"] and s["who"] in ("agent", "human"), s
        else:
            assert s["fix"] == "" and s["who"] == ""
    health = next(s for s in d["stages"] if s["id"] == "health")
    assert health["ok"] is False and not d["ready"]
    assert d["next"] == next(s["id"] for s in d["stages"]
                             if s["ok"] is False and not s["optional"])


def test_unit_follows_the_config_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(doctor, "CONFIG_DIR", tmp_path / "cntrl-test")
    assert doctor.unit_name() == "cntrl-test.service"
    monkeypatch.setattr(doctor, "CONFIG_DIR", tmp_path / "cntrl")
    assert doctor.unit_name() == "cntrl.service"
    monkeypatch.setattr(doctor, "CONFIG_DIR", tmp_path / "elsewhere")
    assert doctor.unit_name() == "cntrl.service"
    # an install from before the rename, not moved yet: its units have the old names
    monkeypatch.setattr(doctor, "CONFIG_DIR", tmp_path / "jarvis-test")
    assert doctor.unit_name() == "jarvis-test.service"
    monkeypatch.setattr(doctor, "CONFIG_DIR", tmp_path / "jarvis")
    assert doctor.unit_name() == "jarvis.service"


# --- where turns would really run -------------------------------------------------

READY = {"runs_in": "docker", "place": "container", "kvm_missing": ["/dev/kvm"],
         "docker_on": True, "docker_problem": None}


@pytest.fixture
def host(monkeypatch):
    """A Docker-only host with Docker installed; the shell itself can use Docker."""
    from backend import docker_setup
    monkeypatch.setattr(doctor.shutil, "which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr(docker_setup, "check_docker", lambda: None)
    monkeypatch.setattr(doctor, "_user", lambda: "op")
    monkeypatch.setattr(doctor, "_in_docker_group", lambda user: True)


def _runtime(inside=True, **facts):
    st = doctor._runtime_stages({**READY, **facts}, inside, "/repo", "/repo/py", "cntrl.service")
    return {s["id"]: s for s in st}


def test_a_shared_default_without_kvm_is_not_ready(host):
    """It said Docker carries the turns while the default profile ran them in the
    shared box, a KVM guest this host cannot start."""
    st = _runtime(runs_in="kvm", place="shared")
    assert st["docker"]["ok"] is True and st["kvm"]["ok"] is None
    t = st["turns"]
    assert t["ok"] is False and not t["optional"] and "the shared box" in t["detail"]
    assert t["fix"] == "/repo/py -m backend.cli setup --profile-only --placement container --yes"
    assert _runtime()["turns"]["ok"] is True


def test_the_service_is_asked_not_the_shell(host, monkeypatch):
    """Docker answers this shell, but the service started before the group did."""
    st = _runtime(docker_problem="docker daemon unavailable: permission denied")
    assert st["docker"]["ok"] is False and st["turns"]["ok"] is False
    assert st["docker"]["fix"].startswith("sudo systemctl restart user@")
    assert "checked inside the running service" in st["turns"]["detail"]
    monkeypatch.setattr(doctor, "_in_docker_group", lambda user: False)
    st = _runtime(docker_problem="docker daemon unavailable: permission denied")
    assert st["docker"]["fix"].startswith("sudo usermod -aG docker op && ")
    assert "not from the service" in _runtime(inside=False)["turns"]["detail"]


def test_each_docker_problem_has_its_own_fix(host, monkeypatch):
    fix = lambda **f: _runtime(**f)["docker"]["fix"]                       # noqa: E731
    off = {"docker_on": False, "runs_in": "kvm", "place": "shared"}
    assert "docker-setup" in fix(**off)
    # switched on in the config after the service started: only a restart is missing
    monkeypatch.setattr(settings, "docker_enabled", True)
    monkeypatch.setattr(settings, "vm_boxes_enabled", True)
    assert fix(**off) == "systemctl --user restart cntrl.service"
    assert "docker-setup" in fix(docker_problem=doctor.NO_BOX_IMAGE)
    assert fix(docker_problem="docker daemon unavailable: cannot connect") \
        == "sudo systemctl enable --now docker"
    monkeypatch.setattr(doctor.shutil, "which", lambda b: None)
    assert fix(**off) == "bash /repo/scripts/install.sh"


def test_a_kvm_host_does_not_need_docker(host, monkeypatch):
    st = _runtime(runs_in="kvm", place="shared", kvm_missing=[], docker_on=False)
    assert st["turns"]["ok"] is True and st["image"]["ok"] is True
    assert st["docker"]["optional"] is True
    st = _runtime(runs_in="kvm", place="shared", kvm_missing=["guest image"], docker_on=False)
    assert st["turns"]["ok"] is False and "build_base.sh" in st["turns"]["fix"]


async def test_turn_facts_follow_the_default_profile(tmp_env, monkeypatch):
    from backend import setup_api
    from backend.vm import docker_runtime
    await init_db()

    async def up(*, refresh=False):
        return {"available": True, "reason": None}

    class NoImage:
        async def run(self, *a, timeout=0):
            return 1, "", "No such image"
    monkeypatch.setattr(docker_runtime, "availability", up)
    monkeypatch.setattr(docker_runtime, "cli", NoImage())
    f = await doctor.turn_facts()
    assert (f["runs_in"], f["place"], f["docker_on"]) == ("kvm", "shared", False)
    monkeypatch.setattr(settings, "docker_enabled", True)
    monkeypatch.setattr(settings, "vm_boxes_enabled", True)

    async def where():
        yes = {"available": True, "reason": None}
        return {"shared": yes, "vm": yes, "container": yes}
    monkeypatch.setattr(setup_api, "where_options", where)
    await setup_api.apply_profile({"placement": "container"})
    f = await doctor.turn_facts()
    assert (f["runs_in"], f["place"]) == ("docker", "container")
    assert f["docker_problem"] == doctor.NO_BOX_IMAGE


async def test_turn_facts_say_where_a_chat_without_a_project_runs(tmp_env, monkeypatch):
    from backend.vm import boxes, docker_runtime
    await init_db()

    async def up(*, refresh=False):
        return {"available": True, "reason": None}
    monkeypatch.setattr(docker_runtime, "availability", up)
    monkeypatch.setattr(boxes, "docker_only", lambda: True)
    assert (await doctor.turn_facts())["chats_in"] == "docker"
    monkeypatch.setattr(boxes, "docker_only", lambda: False)
    assert (await doctor.turn_facts())["chats_in"] == "kvm"


def test_chats_without_a_project_are_checked_too(host, monkeypatch):
    c = _runtime(chats_in="docker")["chats"]
    assert c["ok"] is True and "a small container per chat" in c["detail"]
    # Docker's image, or Docker itself, is missing: said in those words, with the fix
    c = _runtime(chats_in="docker", docker_problem=doctor.NO_BOX_IMAGE)["chats"]
    assert c["ok"] is False and not c["optional"]
    assert doctor.NO_BOX_IMAGE in c["detail"] and "docker-setup" in c["fix"]
    monkeypatch.setattr(doctor.shutil, "which", lambda b: None)
    c = _runtime(chats_in="kvm", runs_in="kvm", place="shared", docker_on=False)["chats"]
    assert c["ok"] is False and "Docker is not installed" in c["detail"]
    assert c["fix"] == "bash /repo/scripts/install.sh" and c["who"] == "human"
    # a service from before this check does not say: nothing is claimed about it
    assert "chats" not in _runtime()


def test_on_a_kvm_host_chats_need_the_guest_even_when_projects_use_docker(host):
    """The report said ready, and the first chat failed: no guest image."""
    st = _runtime(chats_in="kvm", kvm_missing=["guest image"])
    assert st["turns"]["ok"] is True
    assert st["chats"]["ok"] is False and "the shared box" in st["chats"]["detail"]
    assert "build_base.sh" in st["chats"]["fix"]
    assert st["image"]["ok"] is False and not st["image"]["optional"]
    # KVM is there but not usable: Docker does not take the chats over then
    st = _runtime(chats_in="kvm", kvm_missing=["/dev/vhost-vsock", "guest image"])
    assert st["kvm"]["ok"] is False and not st["kvm"]["optional"]
    assert st["chats"]["fix"] == "bash /repo/scripts/install.sh --check"
    st = _runtime(chats_in="kvm", kvm_missing=[])
    assert st["chats"]["ok"] is True and "the shared box" in st["chats"]["detail"]


# --- the service, the port, the model, the disk ---------------------------------------

def _show(monkeypatch, **kv):
    monkeypatch.setattr(doctor, "_systemctl",
                        lambda *a: "\n".join(f"{k}={v}" for k, v in kv.items()))


def test_a_unit_that_keeps_restarting_is_not_steady(monkeypatch):
    now = int(time.monotonic() * 1e6)
    _show(monkeypatch, ActiveState="active", SubState="running", NRestarts=0,
          ActiveEnterTimestampMonotonic=now)
    assert doctor._unit_state("u") == (True, True, "active")
    _show(monkeypatch, ActiveState="active", SubState="running", NRestarts=4,
          ActiveEnterTimestampMonotonic=now)
    active, steady, detail = doctor._unit_state("u")
    assert active and not steady and "4 times" in detail
    _show(monkeypatch, ActiveState="active", SubState="running", NRestarts=4,
          ActiveEnterTimestampMonotonic=now - 3600 * 10**6)
    assert doctor._unit_state("u")[1] is True               # it settled long ago
    _show(monkeypatch, ActiveState="activating", SubState="auto-restart", NRestarts=9)
    assert doctor._unit_state("u")[:2] == (False, False)
    _show(monkeypatch, ActiveState="inactive", SubState="dead", NRestarts=0)
    assert doctor._unit_state("u") == (False, True, "installed, not running")


def test_a_port_someone_else_has_gets_another_port(tmp_env, monkeypatch):
    monkeypatch.setattr(doctor, "_health", lambda port: False)
    monkeypatch.setattr(doctor, "_port_busy", lambda port: port == settings.lan_port)
    st = {s["id"]: s for s in doctor.stages()}
    assert "another program" in st["health"]["detail"]
    assert st["health"]["fix"].endswith(f"install.sh --port {settings.lan_port + 1}")
    free = doctor._free_port(settings.pages_port)
    assert free != settings.pages_port                      # never one of our own


@pytest.fixture
def model(monkeypatch):
    """providers.test_provider scripted; the default model is `id`."""
    def set_(mid, **res):
        seen = {}

        async def tester(pid, api_key=None, base_url=None, free=False):
            seen.update(pid=pid, free=free)
            return {"ok": True, "detail": "", "models_found": [], **res}
        monkeypatch.setattr(providers, "test_provider", tester)
        monkeypatch.setattr(providers, "default_model", lambda st=None: mid)
        st = doctor._model_stage("py")
        assert seen["free"] is True                         # never a billed call
        return st
    return set_


def test_the_default_model_is_checked(tmp_env, model):
    st = model("deepseek/deepseek-v4-pro", models_found=["deepseek-v4-pro"])
    assert st["ok"] is True
    st = model("deepseek/deepseek-v4-pro", ok=False, detail="Key rejected (401)")
    assert st["ok"] is False and st["fix"] == "py -m backend.cli setup --provider-only"
    # an alias the cloud does not list is no failure; a local model that is gone is
    assert model("deepseek/deepseek-v4-pro", models_found=["x"])["ok"] is True
    st = model("ollama/qwen3:8b", models_found=["llama3:8b"])
    assert st["ok"] is False and st["fix"] == "ollama pull qwen3:8b"
    st = model("ollama/qwen3:8b", ok=False, detail="Can't reach localhost (ConnectError)")
    assert st["fix"] == "sudo systemctl enable --now ollama"
    assert model("cohere/x", ok=None, detail="no free way")["ok"] is None


async def test_the_free_key_test_never_makes_a_billed_call(tmp_env, monkeypatch):
    asked = []

    def handler(req):
        asked.append((req.method, req.url.path))
        return httpx.Response(404)
    monkeypatch.setattr(providers, "HTTP_TRANSPORT", httpx.MockTransport(handler))
    r = await providers.test_provider("openai", api_key="sk", free=True)
    assert r["ok"] is None and [m for m, _ in asked] == ["GET"]
    asked.clear()
    r = await providers.test_provider("cohere", api_key="sk", free=True)   # lists nothing
    assert r["ok"] is None and asked == []


def test_disk(monkeypatch, tmp_env):
    usage = lambda gb: lambda d: types.SimpleNamespace(free=gb * 1e9)      # noqa: E731
    monkeypatch.setattr(doctor.shutil, "disk_usage", usage(28))
    assert doctor._disk_stage()["ok"] is True
    monkeypatch.setattr(doctor.shutil, "disk_usage", usage(3))
    assert doctor._disk_stage()["ok"] is False and doctor._disk_stage()["optional"]
    monkeypatch.setattr(doctor.shutil, "disk_usage", usage(0.4))
    assert not doctor._disk_stage()["optional"]


def test_the_report_leads_with_a_summary_and_repeats_no_command(capsys, monkeypatch):
    s = doctor._stage
    monkeypatch.setattr(doctor, "stages", lambda: [
        s("venv", "python venv", True, "/venv"),
        s("docker", "Docker boxes", False, "down", "sudo systemctl enable --now docker"),
        s("turns", "agent turns can run", False, "Docker is down",
          "sudo systemctl enable --now docker"),
        s("gitea", "Gitea", False, "not set up", "gitea-setup", optional=True)])
    assert doctor.run([]) == 1
    out = capsys.readouterr().out
    first = out.splitlines()[0]
    assert "not ready, 2 things to fix, first: Docker boxes" in first
    assert out.count("sudo systemctl enable --now docker") == 1
    monkeypatch.setattr(doctor, "stages", lambda: [
        s("turns", "agent turns can run", True, "in Docker, a container per project (x)")])
    assert doctor.run([]) == 0
    assert "ready. Agent turns run in Docker, a container per project" \
        in capsys.readouterr().out.splitlines()[0]
