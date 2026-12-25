"""A turn calls only the tools it was handed, whatever its guest asks for.

The guest hides what was not granted, but the guest is also where the model's code
runs. The host knows what it shipped, so the host decides (broker._not_granted).
"""
import asyncio
import socket

import pytest

from backend import permissions, runtime
from backend.agent.tools import registry
from backend.vm import boxes, broker
from backend.vm.gateway_server import handle_conn
from tests.test_calls_log import _done, _q, _turn, gw  # noqa: F401
from tests.test_fx1_guest_turn import _drive, _read_spec as _line, _send, env  # noqa: F401


def _spec(name):
    return {"type": "function", "function": {"name": name, "description": "", "parameters": {}}}


@pytest.fixture
def ran(monkeypatch):
    """The names that reached a tool, whatever they are."""
    names = []

    async def dispatch(name, args):
        names.append(name)
        return "ran"

    monkeypatch.setattr(registry, "dispatch", dispatch)
    return names


async def test_a_guest_turn_calls_only_what_it_was_handed(env, ran, monkeypatch):  # noqa: F811
    got = {}

    async def scenario(loop, sock, spec):
        assert "granted" not in spec            # the host's own note, never the guest's
        for name in ("read_file", "spawn_agent", "write_note", "inbox_fetch"):
            got[name] = await broker.broker_dispatch(spec["op_id"], name, {})
        await _send(loop, sock, {"type": "final", "content": "done"})

    await _drive(monkeypatch, scenario, tool_specs=[_spec("read_file"), _spec("web_read")])
    assert ran == ["read_file", "inbox_fetch"]      # the second is the loop's own mail check
    for name in ("spawn_agent", "write_note"):
        assert got[name]["refused"] == "not_granted"
        assert name in got[name]["result"] and "Nothing ran" in got[name]["result"]


async def test_a_turn_without_tools_calls_none(env, ran, monkeypatch):  # noqa: F811
    got = []

    async def scenario(loop, sock, spec):
        got.append(await broker.broker_dispatch(spec["op_id"], "web_read", {"url": "x"}))
        await _send(loop, sock, {"type": "final", "content": "done"})

    await _drive(monkeypatch, scenario)
    assert got[0]["refused"] == "not_granted" and ran == []


async def test_a_refused_call_leaves_the_turn_as_it_was(tmp_env, ran):
    """No taint, and no context left behind for the next call."""
    broker.register_turn(broker.TurnEnvelope(op_id="op-g", active_project="p",
                                             granted=frozenset({"read_file"})))
    try:
        out = await broker.broker_dispatch("op-g", "web_read", {"url": "http://x"})
        assert out["refused"] == "not_granted" and out["taint"] == "trusted"
        assert not broker.taint_sources("op-g") and runtime.active_project.get() != "p"
    finally:
        broker.release_turn("op-g")
    assert ran == []


async def test_an_ungranted_tool_never_asks_the_operator(tmp_env, monkeypatch):
    asked = []

    async def gate(args):
        asked.append(args["tool"])
        return "allow"

    monkeypatch.setattr(permissions, "gate_from_guest", gate)
    broker.register_turn(broker.TurnEnvelope(op_id="op-g", granted=frozenset({"edit_file"})))
    try:
        yes = await broker.broker_dispatch("op-g", permissions.GATE_OP,
                                           {"tool": "edit_file", "args": {}})
        no = await broker.broker_dispatch("op-g", permissions.GATE_OP,
                                          {"tool": "run_code", "args": {}})
        odd = await broker.broker_dispatch("op-g", permissions.GATE_OP, None)
    finally:
        broker.release_turn("op-g")
    assert yes["result"] == "allow" and asked == ["edit_file"]
    assert no["refused"] == odd["refused"] == "not_granted"


async def test_the_refusal_is_logged_and_the_connection_goes_on(gw, ran):  # noqa: F811
    box = boxes.allocate("project", project="homelab")
    _turn("op-g", box)
    broker.get_turn("op-g").granted = frozenset({"read_file"})
    loop = asyncio.get_running_loop()
    a, b = socket.socketpair()
    a.setblocking(False)
    b.setblocking(False)
    task = asyncio.create_task(handle_conn(loop, b, box=box))
    replies = []
    try:
        for name in ("delete_everything", "read_file"):
            await _send(loop, a, {"op": "tool_broker_call", "op_id": "op-g", "op_token": "tok",
                                  "name": name, "args": {}})
            replies.append(await asyncio.wait_for(_line(loop, a), 5))
    finally:
        a.close()
        await asyncio.wait_for(task, 5)
        _done("op-g")
        broker.release_turn("op-g")
    # a tool result, not a protocol error: the model reads why and carries on
    assert [r["type"] for r in replies] == ["broker_result"] * 2
    assert "was not given the tool" in replies[0]["result"] and replies[1]["result"] == "ran"
    rows = await _q("SELECT op_name, reason FROM gateway_refusals")
    assert [tuple(r.values()) for r in rows] == [("tool_broker_call", "not_granted")]
    assert ran == ["read_file"]
