"""The nesting cap, through the real dispatch.

`runtime.spawn_depth` is a context variable, and a brokered call does not run in
the context of the turn that asked for it: it runs in a gateway task, and
broker_dispatch restores only what the TurnEnvelope carries. The depth was not on
it, so every generation arrived at depth 0, was handed the spawn tools again, and
only the token budget (unlimited under a plan) ended the recursion. The older
tests set the variable by hand and passed.

Here a scripted guest does what a model with nothing better to do would: it spawns
an agent whenever it is offered the tool. Everything between two generations is
the real thing (broker_dispatch, the registry, the handler, agents_run,
run_agent_turn, the envelope)."""
import asyncio
import contextvars

import pytest

from backend import autonomy, runtime
from backend.agent import budget as budget_mod
from backend.db import get_db, init_db, open_conversation
from backend.memory import ensure_memory_seeds
from backend.vm import broker, guest_turn as gt

RUNAWAY = 8          # generations after which the test gives up on the cap


@pytest.fixture
async def chat(tmp_env):
    await init_db()
    ensure_memory_seeds()
    db = await get_db()
    try:
        cid = await open_conversation(db, project=None, title="head")
    finally:
        await db.close()
    op = f"chat:{cid}"
    budget_mod.register(op, budget_mod.Budget(10**15, 10**15))
    broker.register_turn(broker.TurnEnvelope(op_id=op, conversation_id=cid))
    yield op
    broker.release_turn(op)
    budget_mod.release(op)


def _fresh(coro):
    """Run it the way the gateway does: in a task with none of the caller's
    context, so nothing leaks down except what the envelope carries."""
    return asyncio.create_task(coro, context=contextvars.Context())


def _eager_guest(monkeypatch, seen: list, call: str, args: dict, *, force=False):
    async def fake(conversation_id, system_prompt, history, *, tool_specs=None,
                   op_id=None, envelope=None, **kw):
        names = {s["function"]["name"] for s in tool_specs or []}
        seen.append({"depth": envelope.spawn_depth, "offered": call in names})
        broker.register_turn(envelope)
        out = ""
        try:
            if (call in names or force) and len(seen) < RUNAWAY:
                out = (await _fresh(broker.broker_dispatch(op_id, call, args)))["result"]
        finally:
            broker.release_turn(op_id)
        yield {"type": "final", "content": f"spawned: {out}" if out else "leaf"}
    monkeypatch.setattr(gt, "guest_turn", fake)


async def test_the_cap_ends_the_recursion(chat, monkeypatch):
    seen = []
    args = {"task": "go deeper", "prompt": "You delegate."}
    _eager_guest(monkeypatch, seen, "spawn_temp_agent", args)
    out = await _fresh(broker.broker_dispatch(chat, "spawn_temp_agent", args))
    assert not out["result"].startswith("error"), out
    assert [s["depth"] for s in seen] == list(range(1, autonomy.MAX_SPAWN_DEPTH + 1))
    assert [s["offered"] for s in seen] == [True] * (autonomy.MAX_SPAWN_DEPTH - 1) + [False]


async def test_a_call_past_the_cap_is_refused_not_only_unoffered(chat, monkeypatch):
    """A guest can name a tool it was not offered: the handler holds the line."""
    seen = []
    args = {"task": "go deeper", "prompt": "You delegate."}
    _eager_guest(monkeypatch, seen, "spawn_temp_agent", args, force=True)
    out = await _fresh(broker.broker_dispatch(chat, "spawn_temp_agent", args))
    assert len(seen) == autonomy.MAX_SPAWN_DEPTH
    assert "too deep" in out["result"]


async def test_the_depth_is_put_back_after_the_call(chat, monkeypatch):
    _eager_guest(monkeypatch, [], "spawn_temp_agent", {"task": "t", "prompt": "p"})
    await broker.broker_dispatch(chat, "spawn_temp_agent", {"task": "t", "prompt": "p"})
    assert runtime.spawn_depth.get() == 0
