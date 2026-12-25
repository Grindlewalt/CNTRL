"""A host with Docker and no KVM (boxes.docker_only): everything runs by default. There
is no shared box, so a project set to it (or to a VM) runs in its own Docker box, and a
chat outside a project in a small one of its own. Docker itself is faked here; what the
containers do is checked on a real server."""
import asyncio
import types

import pytest

from backend import db as db_mod
from backend import egress, profiles
from backend.config import settings
from backend.vm import boxes, broker, docker_runtime, egress_proxy, guest_turn, lifecycle, placement


class Ctl:
    def __init__(self):
        self.inflight, self.up, self.idle_since, self.booted_at = 0, False, 0.0, 1.0
        self.pid = self.error = None

    def running(self):
        return self.up

    async def acquire(self):
        self.inflight, self.up = self.inflight + 1, True

    def release(self):
        self.inflight -= 1

    async def teardown(self):
        self.up = False


@pytest.fixture(autouse=True)
def host(tmp_env, monkeypatch):
    monkeypatch.setattr(boxes, "docker_only", lambda: True)
    monkeypatch.setattr(settings, "vm_boxes_enabled", True)
    monkeypatch.setattr(settings, "docker_enabled", True)
    monkeypatch.setattr(settings, "vm_guest_ram_budget_mb", 28200)
    monkeypatch.setattr(settings, "vm_max_boxes", 82)
    monkeypatch.setattr(settings, "vm_max_project_boxes", 40)
    monkeypatch.setattr(settings, "docker_box_mem_mb", 3840)
    monkeypatch.setattr(settings, "docker_chat_box_mem_mb", 1024)
    monkeypatch.setitem(boxes._DRIVERS, "docker", lambda b: Ctl())
    boxes.registry.reset()
    egress._stack.clear()
    yield
    boxes.registry.reset()
    egress._stack.clear()


@pytest.fixture
async def db(tmp_env):
    await db_mod.init_db()
    conn = await db_mod.get_db()
    yield conn
    await conn.close()


async def project(db, slug, **prof):
    pid = None
    if prof:
        pid = (await profiles.create(db, {"name": f"P {slug}", **prof}))["id"]
    await db.execute("INSERT INTO projects(slug, name, path, profile_id) VALUES (?,?,?,?)",
                     (slug, slug, f"/tmp/{slug}", pid))
    await db.commit()


# --- placement ---------------------------------------------------------------------

async def test_a_project_on_the_default_profile_gets_its_own_docker_box(db):
    await project(db, "alpha")
    b = await boxes.for_project("alpha")
    assert (b.id, b.runtime, b.mem_mb, b.image[0]) == ("p-alpha", "docker", 3840, "main")


@pytest.mark.parametrize("prof", [
    {"separate_box": True, "box_runtime": "kvm", "box_image": "main", "box_mem_mb": 768},
    {"separate_box": True, "box_runtime": "docker"},
    {"separate_box": False}])
async def test_a_profile_written_for_a_kvm_host_works(db, prof):
    await project(db, "alpha", **prof)
    b = await boxes.for_project("alpha")
    assert (b.id, b.runtime, b.mem_mb) == ("p-alpha", "docker", 3840)


async def test_a_docker_boxes_own_size_is_kept(db):
    await project(db, "alpha", separate_box=True, box_runtime="docker", box_mem_mb=700)
    assert (await boxes.for_project("alpha")).mem_mb == 700


async def test_the_answer_says_what_was_asked_and_why_it_differs(db):
    await project(db, "alpha")
    out = await placement.put(db, "alpha", {"mode": "shared"})
    assert out["setting"]["mode"] == "shared"               # kept for a host with KVM
    eff = out["effective"]
    assert (eff["mode"], eff["runtime"], eff["asked"]) == ("own", "docker", "shared")
    assert any("no KVM" in w for w in out["warnings"])
    view = await placement.overview(db, "alpha")
    assert "no KVM" in view["note"] and "container p-alpha" in view["described"]
    shared = next(r for r in view["boxes"] if r["id"] == "shared")
    assert shared["available"] is False and shared["used_by"] == []


async def test_joining_a_project_on_the_default_profile_works(db):
    await project(db, "alpha")
    await project(db, "beta")
    await placement.put(db, "beta", {"mode": "join:p-alpha"})
    b = await boxes.for_project("beta")
    assert b.id == "p-alpha" and b.joined == {"beta"}


async def test_the_shared_row_is_honest_and_costs_nothing(db):
    row = boxes.status_json(boxes.shared())
    assert row["available"] is False and "no KVM" in row["unavailable"]
    assert row["ram_cost_mb"] == 0
    assert boxes.budget()["ram_mb_used"] == 0 and boxes.budget()["boxes"] == 0


def test_an_image_with_no_container_gets_advice_that_can_be_followed():
    b = boxes.allocate("project", project="alpha", runtime="docker", variant="desktop")
    msg = docker_runtime.no_variant_image_message(b)
    assert "Set the image to `main`" in msg and "in a KVM box instead" not in msg


# --- chats outside a project --------------------------------------------------------

async def test_each_chat_has_a_small_box_of_its_own(db):
    a, b = await boxes.for_project("chat-41"), await boxes.for_project("chat-42")
    assert (a.id, a.runtime, a.mem_mb) == ("p-chat-41", "docker", 1024)
    assert b.id == "p-chat-42" and a.transport.host_dir != b.transport.host_dir
    assert await boxes.for_project("chat-41") is a


async def test_setup_can_ask_where_a_chat_runs(monkeypatch):
    here = placement.for_chat()
    assert (here["mode"], here["runtime"]) == ("own", "docker")
    assert await placement.effective("chat-41") == placement.for_chat("chat-41")
    monkeypatch.setattr(boxes, "docker_only", lambda: False)
    assert placement.for_chat()["mode"] == "shared"


def test_which_box_a_turn_outside_a_project_uses():
    key = boxes.turn_key
    assert key("alpha", 7) == "alpha"
    assert key(None, 7, None, "chat-7") == "chat-7"
    assert key(None, 7) == "chat-7"                         # incognito: no store
    assert key(None, 0) == key(None, None) == boxes.SCRATCH
    # started by another turn outside a project: the same box
    boxes.bind_op("op-parent", boxes.allocate("project", project="chat-7", runtime="docker"))
    assert key(None, 9, "op-parent") == "chat-7"
    # started by a project's turn: never the project's box, whose traffic is its own
    boxes.bind_op("op-proj", boxes.allocate("project", project="alpha", runtime="docker"))
    assert key(None, 9, "op-proj") == "chat-9"


async def test_a_chats_traffic_is_no_projects_but_is_its_turns(db):
    b = await boxes.for_project("chat-41")
    boxes.bind_op("op-41", b, "chat-41")
    egress.set_context(None, "op-41", 41)
    att = egress_proxy.attribute(box=b)
    assert (att["project"], att["op_id"], att["conversation_id"], att["box_id"]) == (
        None, "op-41", 41, "p-chat-41")
    # a second chat at the same time does not blur it, as the shared box did
    c = await boxes.for_project("chat-42")
    boxes.bind_op("op-42", c, "chat-42")
    egress.set_context(None, "op-42", 42)
    assert egress_proxy.attribute(box=b)["conversation_id"] == 41


async def test_a_turn_outside_a_project_runs(db, monkeypatch):
    seen = {}

    async def connect(self, port):
        import json
        import socket
        a, g = socket.socketpair()
        a.setblocking(False)
        g.setblocking(False)

        async def guest():
            loop = asyncio.get_running_loop()
            seen["spec"] = json.loads(await loop.sock_recv(g, 1 << 20))
            seen["box"] = self.box.id
            await loop.sock_sendall(g, b'{"type": "final", "content": "hi"}\n')
            g.close()
        seen["task"] = asyncio.create_task(guest())
        return a
    monkeypatch.setattr(type(boxes.allocate("project", project="chat-1",
                                            runtime="docker").transport), "connect", connect)
    env = broker.TurnEnvelope(op_id="op-9", web_session="ws", active_project=None,
                              conversation_id=9)
    evs = [e async for e in guest_turn.guest_turn(9, "s", [], op_id="op-9", envelope=env)]
    assert evs == [{"type": "final", "content": "hi"}] and seen["box"] == "p-chat-9"


async def test_the_weak_isolation_warning_is_not_repeated_per_chat(db):
    from backend import security
    for n in (1, 2, 3):
        await security.raise_event(
            db, kind="docker_weak_isolation", severity="warn", summary="docker boxes of chats",
            detail={"box": "chats", "allocation": None, "userns": "none"})
    async with db.execute("SELECT COUNT(*) n FROM security_events WHERE kind = "
                          "'docker_weak_isolation'") as cur:
        assert (await cur.fetchone())["n"] == 1


# --- the operator's tools -------------------------------------------------------------

async def test_the_self_test_runs_in_a_scratch_box_and_removes_it(db, monkeypatch):
    monkeypatch.setattr(lifecycle, "docker_only_host", lambda: True)

    async def turn(**kw):
        assert kw["conversation_id"] == 0
        await boxes.for_project(boxes.turn_key(None, 0))
        yield {"type": "final", "content": "PONG"}
    monkeypatch.setattr(guest_turn, "guest_turn", turn)
    out = await lifecycle.GuestVM().selftest()
    assert out["reply"] == "PONG" and out["isolation"]["runtime"] == "docker"
    assert boxes.get("p-chat-0") is None


async def test_the_shell_opens_in_the_projects_own_box(db, monkeypatch):
    from backend import guest_shell
    await project(db, "alpha")
    monkeypatch.setattr(settings, "guest_shell_enabled", True)
    used = []

    class Conn(types.SimpleNamespace):
        async def readline(self):
            return b""

        def close(self):
            pass

    async def connect(port, box=None):
        used.append((port, box.id, box.ctl.inflight))
        return Conn()

    async def prime(slug, box=None):
        used.append((slug, box.id))
    monkeypatch.setattr(guest_shell, "_connect_guest", connect)
    monkeypatch.setattr(guest_shell, "_prime_project", prime)

    async def recv():
        return None

    async def send(line):
        raise AssertionError(line)
    await guest_shell._session(recv, send, "alpha")
    assert used == [("alpha", "p-alpha"), (settings.vm_shell_port, "p-alpha", 1)]
    assert boxes.get("p-alpha").ctl.inflight == 0


async def test_a_shell_never_replaces_a_copy_an_agent_is_working_on(monkeypatch):
    from backend import guest_shell

    async def connect(*a):
        raise AssertionError("it would wipe the agent's edits")
    monkeypatch.setattr(guest_shell, "_connect_guest", connect)
    assert guest_turn.acquire_workspace("alpha")
    try:
        await guest_shell._prime_project("alpha")
    finally:
        guest_turn.release_workspace("alpha")


def test_a_profile_says_where_its_projects_really_run(monkeypatch):
    p = {"name": "Default", **profiles.setup_fields("ask", "shared", True, True)}
    monkeypatch.setattr(boxes, "docker_only", lambda: True)
    assert "runs in its own container" in profiles.describe(p)
    monkeypatch.setattr(boxes, "docker_only", lambda: False)
    assert "runs in the shared box" in profiles.describe(p)
