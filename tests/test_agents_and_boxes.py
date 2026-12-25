"""Many agents on a server with few boxes: the limit on working agents
(backend/agentslots.py) and the queue for a box (vm/boxes.turn_box) at once.

Everything but Docker and the model loop is real here: the real guest_turn takes the
box, and the far end of its socket is a script (as in tests/fake_guest.py)."""
import asyncio
import base64
import io
import json
import socket
import tarfile

import pytest

from backend import agentslots, subagents
from backend.agent import budget as budget_mod
from backend.config import settings
from backend.db import get_db
from backend.vm import boxes, broker, transport_unix
from backend.vm.turn import run_agent_turn
from tests.fake_guest import Turn, results
from tests.test_docker_only import Ctl
from tests.test_subagents import Chat, _ids, _new_chat, _ok, _until, chat  # noqa: F401


class Guests:
    """The guest end of every box. `where` = (task, box id) of each turn, in order."""

    def __init__(self, monkeypatch, pick):
        self.where, self.pick, self.tasks = [], pick, set()
        me = self

        async def connect(self, port):
            host, guest = socket.socketpair()
            host.setblocking(False)
            guest.setblocking(False)
            t = asyncio.create_task(me._serve(guest, self.box.id))
            me.tasks.add(t)
            t.add_done_callback(me.tasks.discard)
            return host
        monkeypatch.setattr(transport_unix.UnixTransport, "connect", connect)

    async def _serve(self, s, box):
        loop, buf = asyncio.get_running_loop(), b""
        try:
            while not buf.endswith(b"\n"):
                buf += await loop.sock_recv(s, 1 << 20)
            spec = json.loads(buf)
            out = {"prime": {"type": "primed", "ok": True},
                   "drop": {"type": "dropped"},
                   "pull": {"type": "staged", "tar_b64": _EMPTY}}.get(spec.get("mode"))
            if out is None:
                g = Turn(spec["conversation_id"], spec["system_prompt"], spec["history"],
                         spec["op_id"], {t["function"]["name"] for t in spec["tool_specs"]})
                self.where.append((g.task.split()[0], box))
                out = {"type": "final", "content": await self.pick(g)(g)}
            await loop.sock_sendall(s, json.dumps(out).encode() + b"\n")
        finally:
            s.close()


def _empty() -> str:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz"):
        pass
    return base64.b64encode(buf.getvalue()).decode()


_EMPTY = _empty()


@pytest.fixture
def one_box(chat, monkeypatch):  # noqa: F811
    """No KVM, room for one box, and one agent working at a time."""
    monkeypatch.setattr(boxes, "docker_only", lambda: True)
    for k, v in {"vm_boxes_enabled": True, "docker_enabled": True, "vm_max_boxes": 10,
                 "vm_guest_ram_budget_mb": 10**6, "vm_max_project_boxes": 1,
                 "vm_box_wait_seconds": 60, "agents_max_working": 1}.items():
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr(boxes, "WAIT_POLL_SECONDS", 0.01)
    monkeypatch.setitem(boxes._DRIVERS, "docker", lambda b: Ctl())

    async def destroy(box, delete_data=False):
        boxes.registry.release(box.id)
    monkeypatch.setattr(boxes, "destroy", destroy)
    boxes.registry.reset()
    yield
    boxes.registry.reset()


async def _sit_in(c: Chat, project=None) -> str:
    """The chat's own turn is in its box, as a real one is."""
    key = boxes.turn_key(project, c.cid)
    async for what, got in boxes.turn_box(key):
        assert what == "box"
        boxes.bind_op(c.op, got, key)
    return got.id


def _leave(c: Chat) -> None:
    boxes.unbind_op(c.op)
    c.end()


async def _run(c: Chat, task: str) -> str:
    """A run of its own (a schedule, an agent the operator started)."""
    async for ev in run_agent_turn(c.cid, "s", [{"role": "user", "content": task}], tools=[]):
        if ev["type"] == "final":
            return ev["content"]


@pytest.mark.parametrize("how", ["batch", "spawn"])
async def test_a_turn_waiting_for_a_box_holds_no_place(one_box, chat, monkeypatch, how):  # noqa: F811
    """The other run took the only place and waits for a box; the chat has the only box
    and waits for an agent, which waits for the place."""
    here = await _sit_in(chat)
    guests = Guests(monkeypatch, lambda g: _ok)
    other = await _new_chat()
    run = asyncio.create_task(_run(other, "other"))
    await _until(lambda: boxes.budget()["waiting"] == 1)
    call = (chat.agents("batch", tasks=["mine"], wait=True) if how == "batch" else
            chat.call("spawn_temp_agent", task="mine", prompt="p"))
    out = await asyncio.wait_for(call, 5)
    assert "did mine" in out and guests.where == [("mine", here)] and not run.done()
    _leave(chat)
    assert (await asyncio.wait_for(run, 5)).startswith("did other")
    assert guests.where[1] == ("other", f"p-chat-{other.cid}")
    chat.start()


async def test_a_run_that_gets_its_box_waits_for_a_place_again(one_box, chat, monkeypatch):  # noqa: F811
    """...and says so: nobody works beyond the limit because he had to wait for a box."""
    monkeypatch.setattr(settings, "vm_max_project_boxes", 2)
    gate, most = asyncio.Event(), []

    async def work(g):
        most.append(agentslots.snapshot()["working"])
        await gate.wait()
        return "ok"
    Guests(monkeypatch, lambda g: work)
    await _sit_in(chat)
    blocker, first, second = await _new_chat(), await _new_chat(), await _new_chat()
    await _sit_in(blocker)
    a = asyncio.create_task(_run(first, "a"))
    await _until(lambda: boxes.budget()["waiting"] == 1)
    ids = _ids(await chat.agents("batch", tasks=["b"]))       # in the chat's box: starts now
    await _until(lambda: len(most) == 1)
    boxes.unbind_op(blocker.op)                               # room for the first run
    await _until(lambda: agentslots.queued(f"guest:{first.cid}"))
    assert most == [1]
    gate.set()
    assert await asyncio.wait_for(a, 5) == "ok" and most == [1, 1]
    assert list(results(await chat.agents("wait"))) == ids
    boxes.unbind_op(chat.op)
    del second


async def test_agents_stay_in_the_box_of_a_chat_that_has_answered(one_box, chat, monkeypatch):  # noqa: F811
    here = await _sit_in(chat)
    gate = asyncio.Event()

    async def work(g):
        await gate.wait()
        if g.task.startswith("lead"):
            out = await g.agents("batch", tasks=["leaf"], wait=True)
            assert "did leaf" in out
            await g.call("spawn_temp_agent", task="alone", prompt="p")
        return await _ok(g)
    guests = Guests(monkeypatch, lambda g: work)
    ids = _ids(await chat.agents("batch", tasks=["one", "lead", "two"]))
    _leave(chat)                    # its turn is over; the box has no turn but theirs
    other = await _new_chat()
    run = asyncio.create_task(_run(other, "other"))
    await asyncio.sleep(0.1)
    gate.set()
    await _until(lambda: all(subagents._kids[i].over for i in ids), 10)
    assert {subagents._kids[i].state for i in ids} == {"done"}
    mine = [w for w in guests.where if w[0] != "other"]
    assert len(mine) == 5 and {b for _, b in mine} == {here}
    assert (await asyncio.wait_for(run, 5)).startswith("did other")    # and then it is free
    chat.start()


async def test_agents_in_a_project_keep_its_box_and_files_after_the_chat(
        one_box, chat, monkeypatch):  # noqa: F811
    from backend.vm import guest_turn
    d = settings.projects_dir / "alpha"
    d.mkdir(parents=True)
    (d / "project.md").write_text("# alpha\n")
    db = await get_db()
    try:
        await db.execute("INSERT INTO projects (slug, name, path) VALUES ('alpha', 'a', ?)",
                         (str(d),))
        await db.commit()
    finally:
        await db.close()
    c = await _new_chat("alpha")
    budget_mod.register(c.op, c.budget)
    broker.register_turn(broker.TurnEnvelope(op_id=c.op, conversation_id=c.cid,
                                             active_project="alpha"))
    assert await _sit_in(c, "alpha") == "p-alpha"
    gate = asyncio.Event()

    async def work(g):
        await gate.wait()
        assert guest_turn._ws_holds.get("alpha")          # the copy is still there
        return await _ok(g)
    guests = Guests(monkeypatch, lambda g: _ok if g.task.startswith("other") else work)
    ids = _ids(await asyncio.wait_for(c.agents("batch", tasks=["one", "two"]), 5))
    _leave(c)
    other = await _new_chat()
    run = asyncio.create_task(_run(other, "other"))
    await asyncio.sleep(0.1)
    gate.set()
    await _until(lambda: all(subagents._kids[i].over for i in ids), 10)
    assert [subagents._kids[i].state for i in ids] == ["done", "done"]
    assert guests.where[:2] == [("one", "p-alpha"), ("two", "p-alpha")]
    assert (await asyncio.wait_for(run, 5)).startswith("did other")
    assert not guest_turn._ws_holds and not boxes.registry._op_box


async def test_an_agent_that_waits_for_a_box_says_so_and_can_be_cancelled(
        one_box, chat, monkeypatch):  # noqa: F811
    """The spawn returns at once: it is the agent that waits, not the chat."""
    other = await _new_chat()
    await _sit_in(other)
    guests = Guests(monkeypatch, lambda g: _ok)
    out = await asyncio.wait_for(chat.agents("batch", tasks=["a", "b"]), 3)
    one, two = _ids(out)
    await asyncio.sleep(0.05)
    assert "waiting for a box" in await chat.agents("status")
    assert agentslots.snapshot()["working"] == 0
    out = await asyncio.wait_for(chat.agents("cancel", ids=[one]), 3)
    assert results(out)[one]["status"] == "stopped"
    boxes.unbind_op(other.op)
    out = await asyncio.wait_for(chat.agents("wait"), 5)
    assert results(out)[two]["status"] == "done" and len(guests.where) == 1
