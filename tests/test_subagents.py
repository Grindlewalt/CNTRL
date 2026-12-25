"""Many agents at once (backend/subagents.py), through the real dispatch: a scripted
guest (tests/fake_guest.py) stands in for the model loop and nothing else."""
import asyncio
import contextlib
import json

import pytest

from backend import agentmsg, agentresults, agents_run, agentslots, autonomy, bus, subagents
from backend.agent import budget as budget_mod
from backend.config import settings
from backend.db import get_db, init_db, open_conversation
from backend.memory import ensure_memory_seeds
from backend.vm import broker, turn as vm_turn
from tests.fake_guest import Guest, Turn, results


class Chat(Turn):
    """The operator's chat turn: calls tools, is not a script."""

    def __init__(self, cid):
        super().__init__(cid, "", [{"content": ""}], f"chat:{cid}", set())
        self.budget = budget_mod.Budget(10**9, 10**9)

    def start(self):
        budget_mod.register(self.op, self.budget)
        broker.register_turn(broker.TurnEnvelope(op_id=self.op, conversation_id=self.cid))
        return self

    def end(self):
        broker.cancel_inflight(self.op)
        broker.release_turn(self.op)
        budget_mod.release(self.op)

    async def inbox(self) -> str:
        return await self.call("inbox_fetch")


async def _new_chat(project=None) -> Chat:
    db = await get_db()
    try:
        return Chat(await open_conversation(db, project=project, title="head"))
    finally:
        await db.close()


@pytest.fixture
async def chat(tmp_env, monkeypatch):
    await init_db()
    ensure_memory_seeds()
    monkeypatch.setattr(subagents, "TICK_S", 0.02)
    monkeypatch.setattr(subagents, "NEWS_S", 0.05)
    c = (await _new_chat()).start()
    yield c
    c.end()
    subagents.stop(None)
    for k in list(subagents._kids.values()):
        await asyncio.wait_for(k.done.wait(), 5)
    await _settle()
    assert agentslots.snapshot()["working"] == agentslots.snapshot()["queued"] == 0
    assert not vm_turn._kept and not subagents._runs       # nothing left behind
    agentslots.reset_for_tests()
    subagents.reset_for_tests()


async def _settle():
    for _ in range(200):
        if not subagents._crews and not subagents._later:
            return
        await asyncio.sleep(0.01)


async def _until(what, timeout=5):
    async def loop():
        while not what():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(loop(), timeout)


async def _rows(sql, *args):
    db = await get_db()
    try:
        async with db.execute(sql, args) as cur:
            return [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()


def _ids(text: str) -> list[int]:
    return [int(ln.split()[0]) for ln in text.splitlines() if ln.startswith("  ")]


async def _ok(g):
    return f"did {g.task.splitlines()[0]}"


async def _hang(g):
    await asyncio.Event().wait()


# --- spawning ------------------------------------------------------------------------

async def test_a_batch_returns_ids_at_once_and_the_children_run_together(chat, monkeypatch):
    gate = asyncio.Event()

    async def work(g):
        await gate.wait()
        return await _ok(g)
    guest = Guest(monkeypatch, lambda g: work)
    out = await chat.agents("batch", tasks=["one", {"task": "two", "label": "second"}, "three"])
    ids = _ids(out)
    assert out.startswith("Started 3 agents:") and len(ids) == 3 and '"second"' in out
    await _until(lambda: guest.now == 3)                    # all three, before any is done
    st = await chat.agents("status")
    assert st.count("working") >= 3 and "0 queued" in st
    gate.set()
    got = results(await chat.agents("wait"))
    assert list(got) == ids
    assert [r["status"] for r in got.values()] == ["done"] * 3
    assert got[ids[1]]["claimed"]["summary"] == "did two"
    assert await chat.inbox() == ""                         # handed over once, not twice
    assert (await chat.agents("wait")).startswith("Nothing to wait for")


async def test_nothing_starts_when_one_task_is_wrong(chat, monkeypatch):
    guest = Guest(monkeypatch, lambda g: _ok)
    out = await chat.agents("batch", tasks=[
        "fine", {"task": "", "agent": "ghost"}, {"task": "x", "isolation": "moon", "tset": 1},
        {"task": "y", "result": {"a": "strng"}}, {"task": "z", "isolation": "copy"}])
    assert out.startswith("error: nothing was started")
    for bit in ("task 2: needs a `task`", "task 2: no agent named 'ghost'", "task 3: unknown field",
                "task 3: isolation", "task 4: unknown type"):
        assert bit in out, bit
    assert "task 1" not in out and not guest.turns
    assert await _rows("SELECT 1 FROM agent_runs") == []
    monkeypatch.setattr(settings, "agents_max_batch", 2)
    assert "over the limit of 2" in await chat.agents("batch", tasks=["a", "b", "c"])
    # a copy needs a project to copy
    assert "needs a project" in await chat.agents("batch", tasks=[{"task": "z", "isolation": "copy"}])


async def test_the_open_limit_counts_the_whole_tree(chat, monkeypatch):
    Guest(monkeypatch, lambda g: _hang)
    monkeypatch.setattr(settings, "agents_max_open", 3)
    await chat.agents("batch", tasks=["a", "b"])
    out = await chat.agents("batch", tasks=["c", "d"])
    assert "2 agents under this chat have not finished" in out and "limit of 3" in out


async def test_the_single_spawn_is_as_it_was(chat, monkeypatch):
    Guest(monkeypatch, lambda g: _ok)
    out = await chat.call("spawn_temp_agent", task="look", prompt="You look.", label="scout")
    assert out.startswith("[scout reports]\ndid look")
    assert (await chat.agents("status")).startswith("You have started no agents")


# --- waiting ---------------------------------------------------------------------------

async def test_wait_for_any_and_for_a_while(chat, monkeypatch):
    gates = {"slow": asyncio.Event(), "fast": asyncio.Event()}

    async def work(g):
        await gates[g.task.splitlines()[0]].wait()
        return await _ok(g)
    Guest(monkeypatch, lambda g: work)
    slow, fast = _ids(await chat.agents("batch", tasks=["slow", "fast"]))
    out = await chat.agents("wait", timeout=0)
    assert out.startswith("0 of 2 ended. Waited 0s.") and "Still at work" in out
    gates["fast"].set()
    out = await chat.agents("wait", any=True)
    assert list(results(out)) == [fast] and f"{slow} \"agent 1\"" in out
    gates["slow"].set()
    assert list(results(await chat.agents("wait", ids=[slow, fast]))) == [slow, fast]


async def test_a_message_ends_the_wait_but_a_sibling_result_does_not(chat, monkeypatch):
    gate = asyncio.Event()

    async def work(g):
        if "quick" not in g.task:
            await gate.wait()
        return await _ok(g)
    Guest(monkeypatch, lambda g: work)
    slow, quick = _ids(await chat.agents("batch", tasks=["slow", "quick"]))
    waiting = asyncio.create_task(chat.agents("wait", ids=[slow]))
    await _until(lambda: subagents._kids[quick].mail)       # its result is in the inbox
    await asyncio.sleep(0.2)
    assert not waiting.done()
    agentmsg.open_operator_inbox(chat.cid)
    assert await agentmsg.queue_operator_message(chat.cid, "change of plan")
    assert "A message arrived for you" in await asyncio.wait_for(waiting, 5)
    agentmsg.forget_operator_inbox(chat.cid)
    box = await chat.inbox()
    assert "change of plan" in box and list(results(box)) == [quick]
    gate.set()


@pytest.mark.parametrize("limit", [1, 2])
@pytest.mark.parametrize("how", ["batch", "spawn", "answer first"])
async def test_waiting_parents_do_not_block_their_children(chat, monkeypatch, limit, how):
    """The deadlock: with as many waiting parents as slots, a parent that kept its
    slot would hold up the children it waits for, for good."""
    monkeypatch.setattr(settings, "agents_max_working", limit)
    at_work = {"now": 0, "most": 0}

    async def leaf(g):
        at_work["now"] += 1
        at_work["most"] = max(at_work["most"], at_work["now"])
        await asyncio.sleep(0.02)
        at_work["now"] -= 1
        return await _ok(g)

    async def lead(g):
        if how == "batch":
            got = results(await g.agents("batch", tasks=["leaf a", "leaf b"], wait=True))
            assert [r["status"] for r in got.values()] == ["done", "done"]
        elif how == "spawn":
            out = await g.call("spawn_temp_agent", task="leaf", prompt="p")
            assert "did leaf" in out
        else:                       # and is only over when they are
            await g.agents("batch", tasks=["leaf a", "leaf b"])
        return "led"
    guest = Guest(monkeypatch, lambda g: lead if g.task.startswith("lead") else leaf)
    ids = _ids(await chat.agents("batch", tasks=["lead 1", "lead 2", "lead 3"]))
    got = results(await asyncio.wait_for(chat.agents("wait"), 20))
    assert all(got[i]["claimed"]["summary"].startswith("led") for i in ids)
    assert at_work["most"] <= limit
    assert len(guest.of("leaf")) == (3 if how == "spawn" else 6)


@pytest.mark.parametrize("tool", ["deploy_agents", "research"])
async def test_a_turn_that_waits_for_a_job_gives_its_place_to_the_workers(
        chat, monkeypatch, tool):
    """Jobs take their places from the same queue (orchestrator.agent_slot)."""
    from backend import orchestrator
    from backend.agent.tools import registry
    real, seen = registry.dispatch, []

    async def job(name, args):
        if name != tool:
            return await real(name, args)
        async with orchestrator.agent_slot(chat.cid + 1000):
            seen.append(agentslots.snapshot()["working"])
        return "the workers are done"
    monkeypatch.setattr(registry, "dispatch", job)
    monkeypatch.setattr(settings, "agents_max_working", 1)

    async def lead(g):
        broker.get_turn(g.op).granted |= {tool}        # as a scheduled run has it
        assert agentslots.snapshot()["working"] == 1
        return await g.call(tool)
    Guest(monkeypatch, lambda g: lead)
    out = await asyncio.wait_for(chat.agents("batch", tasks=["a"], wait=True), 10)
    assert "the workers are done" in out and seen == [1]


async def test_a_queued_child_says_why(chat, monkeypatch):
    monkeypatch.setattr(settings, "agents_max_working", 1)
    Guest(monkeypatch, lambda g: _hang)
    ids = _ids(await chat.agents("batch", tasks=["a", "b"]))
    await _until(lambda: agentslots.snapshot()["queued"] == 1)
    st = await chat.agents("status")
    assert f"{ids[1]} \"agent 2\" · queued: 1 agent working now" in st


async def test_whoever_watches_a_queued_run_sees_why_nothing_happens(chat, monkeypatch):
    monkeypatch.setattr(settings, "agents_max_working", 1)
    monkeypatch.setattr(agentslots, "QUEUE_BEAT_S", 0.02)
    heard = []
    real = bus.publish
    monkeypatch.setattr(bus, "publish", lambda ch, ev: (heard.append((ch, ev)), real(ch, ev))[1])
    Guest(monkeypatch, lambda g: _hang)
    ids = _ids(await chat.agents("batch", tasks=["a", "b"]))
    solo = asyncio.create_task(chat.call("spawn_temp_agent", task="t", prompt="p"))
    for cid in (ids[1], ids[1] + 1):                        # one of a batch, and one alone
        await _until(lambda: sum(1 for ch, ev in heard if ch == vm_turn.node_chan(cid)
                                 and ev["type"] == "queued"
                                 and ev["reason"].startswith("queued: 1 agent working")) > 2)
    solo.cancel()


# --- results ---------------------------------------------------------------------------

async def test_the_record_is_not_the_claim(chat, monkeypatch):
    async def liar(g):
        await g.call("run_code", "exit 1 · 0.50s\n--- stdout ---\n1 failed", command="pytest")
        return ("Everything passes.\n```json\n" + json.dumps(
            {"summary": "all tests pass, I wrote big.py", "open_problems": []}) + "\n```")
    Guest(monkeypatch, lambda g: liar)
    out = await chat.agents("batch", tasks=["test it"], wait=True)
    (r,) = results(out).values()
    assert r["claimed"]["summary"] == "all tests pass, I wrote big.py"
    assert r["recorded"]["commands"] == [{"cmd": "pytest", "exit": 1}]
    assert r["recorded"]["files_changed"] == []
    assert "unverified" in out


async def test_a_wrong_result_gets_one_repair_in_the_same_child(chat, monkeypatch):
    def block(n):
        return "Counted.\n```json\n" + json.dumps({"summary": "s", "result": {"n": n}}) + "\n```"

    async def count(g):
        if len(g.history) == 1:
            return block("three")
        assert "result.n: expected integer, got string" in g.task
        return block(3 if "good" in g.history[0]["content"] else "still three")
    guest = Guest(monkeypatch, lambda g: count)
    good, bad = _ids(await chat.agents("batch", tasks=[
        {"task": "good", "result": {"n": "integer"}}, {"task": "bad", "result": {"n": "integer"}}]))
    got = results(await chat.agents("wait"))
    assert got[good]["status"] == "done" and got[good]["claimed"]["result"] == {"n": 3}
    assert got[bad]["status"] == "partial" and "result" not in got[bad]["claimed"]
    assert "does not match the schema" in got[bad]["why"]
    assert len(guest.turns) == 4 and {t.cid for t in guest.turns} == {good, bad}


async def test_reasoning_is_kept_with_the_answer_and_shown_to_nobody(chat, monkeypatch):
    """A provider that wants it back (DeepSeek) gets it: with the message in the
    transcript, and in the repair turn, which is the same conversation."""
    async def count(g):
        if len(g.history) == 1:
            told.append(bus.subscribe(vm_turn.node_chan(g.cid)))
            return "no block", "thinking once"
        assert g.history[1]["provider_blocks"] == {"kind": "deepseek",
                                                   "reasoning_content": "thinking once"}
        return '```json\n{"summary": "s", "result": {"n": 3}}\n```', "thinking twice"
    told = []
    Guest(monkeypatch, lambda g: count)
    out = await chat.agents("batch", tasks=[{"task": "a", "result": {"n": "integer"}}], wait=True)
    (r,) = results(out).values()
    assert r["status"] == "done" and "thinking" not in out
    rows = await _rows("SELECT deepseek_reasoning AS r FROM messages WHERE conversation_id = ? "
                       "ORDER BY id", r["id"])
    assert [m["r"] for m in rows] == [None, "thinking once", None, "thinking twice"]
    assert "thinking" not in await chat.agents("read", id=r["id"])
    seen = []
    while not told[0].empty():
        seen.append(told[0].get_nowait())
    assert seen and not any("thinking" in json.dumps(e) for e in seen)


async def test_read_gives_the_whole_report_in_slices(chat, monkeypatch):
    report = "".join(f"line {i:05d}\n" for i in range(2000))

    async def long(g):
        return report
    Guest(monkeypatch, lambda g: long)
    (cid,) = _ids(await chat.agents("batch", tasks=["write"]))
    (r,) = results(await chat.agents("wait")).values()
    assert r["report_chars"] == len(report) and r["claimed"]["summary"].endswith("…")
    text, at = "", 0
    while at < len(report):
        out = await chat.agents("read", id=cid, offset=at, limit=9000)
        head, _, part = out.partition("\n")
        assert f"of {len(report):,}" in head
        text, at = text + part, at + len(part)
    assert text == report
    assert "nothing at" in await chat.agents("read", id=cid, offset=10**6)


async def test_read_reaches_a_run_that_was_spawned_alone(chat, monkeypatch):
    async def long(g):
        return "x" * 20_000 + "THE END"
    Guest(monkeypatch, lambda g: long)

    async def no_model(*a, **k):
        raise RuntimeError("no model in tests")
        yield
    monkeypatch.setattr(agents_run.model, "complete", no_model)
    out = await chat.call("spawn_temp_agent", task="t", prompt="p")
    kid = (await _rows("SELECT conversation_id AS id FROM agent_runs"))[0]["id"]
    assert f'agents(action="read", id={kid})' in out and "THE END" not in out
    assert (await chat.agents("read", id=kid, offset=20_000)).endswith("THE END")


# --- limits and budgets -------------------------------------------------------------------

async def test_a_child_out_of_time_gives_what_it_has(chat, monkeypatch):
    monkeypatch.setattr(subagents, "MIN_SECONDS", 0)
    monkeypatch.setattr(subagents, "_whole", lambda v, lo, hi: v)

    async def slow(g):
        g.say("Found the bug in parser.py line 40.")
        await g.call("run_code", "exit 0 · 0.10s\n(no output)", command="grep x")
        await asyncio.Event().wait()
    Guest(monkeypatch, lambda g: slow)
    (cid,) = _ids(await chat.agents("batch", tasks=[{"task": "find", "timeout": 0.4}]))
    (r,) = results(await chat.agents("wait", timeout=5)).values()
    assert r["status"] == "partial" and "time limit" in r["why"]
    assert r["claimed"]["summary"] == "Found the bug in parser.py line 40."
    assert r["recorded"]["commands"] == [{"cmd": "grep x", "exit": 0}]
    # it was told to wrap up before that, in its own inbox
    note = await _rows("SELECT body FROM agent_messages WHERE to_conversation_id = ?", cid)
    assert len(note) == 1 and note[0]["body"].startswith("[limit]")
    last = await _rows("SELECT content FROM messages WHERE conversation_id = ? "
                       "ORDER BY id DESC LIMIT 1", cid)
    assert last[0]["content"].startswith("[Request interrupted: its time limit")


async def test_children_draw_on_the_parents_budget_and_a_share_caps_one(chat, monkeypatch):
    async def eat(g):
        g.say("ate some")
        while not g.spend(1000):
            await asyncio.sleep(0)
            if "modest" in g.task:
                return "enough"
        return "(stopped: token budget)"
    Guest(monkeypatch, lambda g: eat)
    greedy, modest = _ids(await chat.agents("batch", tasks=[
        {"task": "greedy", "max_tokens": 5000}, "modest"]))
    got = results(await chat.agents("wait"))
    assert got[greedy]["status"] == "partial" and "share" in got[greedy]["why"]
    assert got[greedy]["recorded"]["tokens"] == 5000
    assert got[modest]["status"] == "done"
    assert chat.budget.input_tokens == 6000 and not chat.budget.over()


async def test_a_spent_parent_budget_ends_the_children(chat, monkeypatch):
    chat.budget.max_input = 3000

    async def eat(g):
        while not g.spend(1000):
            await asyncio.sleep(0)
        return "what I had"
    Guest(monkeypatch, lambda g: eat)
    (r,) = results(await chat.agents("batch", tasks=["a"], wait=True)).values()
    assert r["status"] == "partial" and "budget it shares" in r["why"]
    assert r["claimed"]["summary"] == "what I had"


async def test_siblings_share_the_start_of_their_prompt(chat, monkeypatch):
    guest = Guest(monkeypatch, lambda g: _ok)
    await chat.agents("batch", context="The repo uses tabs.", wait=True, tasks=[
        {"task": "a", "prompt": "You are the first."}, {"task": "b", "prompt": "You are the second."}])
    a, b = (t.system for t in sorted(guest.turns, key=lambda t: t.cid))
    same = next(i for i, (x, y) in enumerate(zip(a, b)) if x != y)
    assert "The repo uses tabs." in a[:same] and "Working unattended" in a[:same]
    assert "first" in a[same:same + 40] and same > 0.8 * len(a)
    assert "memory note" not in a[same:] and "memory_write" not in a[same:]
    # the single spawn keeps its role first and its note
    await chat.call("spawn_temp_agent", task="c", prompt="You are alone.")
    assert guest.turns[-1].system.startswith("You are alone.")
    assert "record it FIRST with memory_write" in guest.turns[-1].system


# --- stopping -------------------------------------------------------------------------------

async def _tree(chat, monkeypatch) -> tuple[Guest, list[int]]:
    """Two leads at work, each with two children at work."""
    async def lead(g):
        await g.agents("batch", tasks=["leaf", "leaf"])
        g.say("I have two agents on it.")
        await g.agents("wait")
        return "led"
    guest = Guest(monkeypatch, lambda g: lead if g.task.startswith("lead") else _hang)
    ids = _ids(await chat.agents("batch", tasks=["lead", "lead"]))
    await _until(lambda: guest.now == 6)
    return guest, ids


async def test_cancel_ends_a_child_and_everything_under_it(chat, monkeypatch):
    guest, (one, two) = await _tree(chat, monkeypatch)
    out = await chat.agents("cancel", ids=[one])
    (r,) = results(out).values()
    assert r["id"] == one and r["status"] == "stopped" and r["why"] == "you cancelled it"
    await _until(lambda: guest.now == 3)
    rows = await _rows("SELECT status, why FROM agent_runs WHERE parent_id = ?", one)
    assert [r["status"] for r in rows] == ["stopped"] * 2
    assert all("agent that started it" in r["why"] for r in rows)
    assert f"{two} \"agent 2\" · working" in await chat.agents("status")
    out = await chat.agents("cancel", ids=["all"])
    assert list(results(out)) == [two]
    await _until(lambda: guest.now == 0)


async def test_the_operators_stop_ends_the_whole_tree(chat, monkeypatch):
    guest, ids = await _tree(chat, monkeypatch)
    assert broker.cancel_conversations({chat.cid}) >= 6
    await _until(lambda: guest.now == 0)
    await _settle()
    rows = await _rows("SELECT status FROM agent_runs")
    assert len(rows) == 6 and {r["status"] for r in rows} == {"stopped"}
    # every one of them says so in its own transcript, none looks alive
    marks = await _rows("SELECT content FROM messages WHERE role = 'assistant'")
    assert len(marks) == 6 and all(m["content"].startswith("[Request interrupted") for m in marks)
    assert not vm_turn.live_nodes()


async def test_stopping_one_child_from_outside_leaves_the_others(chat, monkeypatch):
    guest, (one, two) = await _tree(chat, monkeypatch)
    waiting = asyncio.create_task(chat.agents("wait", any=True))
    await asyncio.sleep(0.05)
    broker.cancel_conversations({one})
    (r,) = results(await asyncio.wait_for(waiting, 5)).values()
    assert r["id"] == one and r["why"] == "it was stopped by the operator"
    assert guest.now == 3


async def test_stopping_a_single_spawn_tells_its_parent(chat, monkeypatch):
    guest = Guest(monkeypatch, lambda g: _hang)
    call = asyncio.create_task(chat.call("spawn_temp_agent", task="t", prompt="p", label="solo"))
    await _until(lambda: guest.now == 1)
    broker.cancel_conversations({guest.turns[0].cid})
    out = await asyncio.wait_for(call, 5)
    assert out.startswith("[solo] was stopped by the operator before it finished")


async def test_every_stop_reaches_the_agents_of_a_chat_that_has_answered(chat, monkeypatch):
    """The chat's turn is over, so nothing of it is left to stop but them: the stop of
    the chat, of one agent, of what a device started (revoking its token too)."""
    from backend import chat as chat_mod
    guest = Guest(monkeypatch, lambda g: _hang)

    async def start(who):
        chat_mod._turn_actors[chat.cid] = who
        ids = _ids(await chat.agents("batch", tasks=["a", "b"]))
        chat_mod._turn_actors.pop(chat.cid)
        await _until(lambda: guest.now == 2)
        chat.end()
        return ids

    async def stopped(ids):
        await _until(lambda: guest.now == 0)
        await _settle()
        rows = await _rows("SELECT status FROM agent_runs WHERE conversation_id IN (?, ?)", *ids)
        assert [r["status"] for r in rows] == ["stopped"] * 2

    ids = await start("device:7")
    assert chat_mod._stoppable({"is_device": True, "device_id": 8}) == ([], [], [])
    assert chat_mod._stoppable({"is_device": True, "device_id": 7}) == ([], ids, [])
    assert chat_mod._stoppable({}) == ([], ids, [])
    assert chat_mod.stop_actor_turns("device:8") == 0
    assert chat_mod.stop_actor_turns("device:7") == 2
    await stopped(ids)
    chat.start()

    ids = await start("session")
    operator = {"username": "op"}
    out = await chat_mod.stop_run(ids[0], None, operator)
    assert out == {"stopped": True, "still_running": []}
    await _until(lambda: guest.now == 1)
    assert (await chat_mod.stop_run(chat.cid, None, operator))["stopped"]
    await stopped(ids)
    assert not (await chat_mod.stop_run(chat.cid, None, operator))["stopped"]
    chat.start()


# --- a parent that ends first ------------------------------------------------------------------

async def test_a_chat_that_has_answered_gets_the_results_at_its_next_message(chat, monkeypatch):
    gate = asyncio.Event()

    async def work(g):
        await gate.wait()
        return await _ok(g)
    guest = Guest(monkeypatch, lambda g: work)
    ids = _ids(await chat.agents("batch", tasks=["a", "b"]))
    await _until(lambda: guest.now == 2)
    chat.end()
    await asyncio.sleep(0.05)
    assert guest.now == 2                                   # a normal end stops nobody
    told = bus.subscribe(agents_run.NOTICE_CHAN)
    gate.set()
    ev = await asyncio.wait_for(told.get(), 5)
    assert ev["type"] == "agent_run_done" and ev["conversation_id"] == chat.cid and ev["ok"]
    bus.unsubscribe(agents_run.NOTICE_CHAN, told)
    chat.start()                                            # the operator's next message
    assert sorted(results(await chat.inbox())) == ids
    assert not subagents._crews
    assert (await chat.agents("wait")).startswith("Nothing to wait for")


async def test_a_run_nobody_prompts_again_waits_for_its_children(chat, monkeypatch):
    gate = asyncio.Event()

    async def lead(g):
        await g.agents("batch", tasks=["leaf"])
        return "I have started one."

    async def leaf(g):
        await gate.wait()
        return "the finding"
    guest = Guest(monkeypatch, lambda g: lead if g.task.startswith("lead") else leaf)
    call = asyncio.create_task(chat.call("spawn_temp_agent", task="lead", prompt="p"))
    await _until(lambda: len(guest.turns) == 2 and guest.now == 1)
    await asyncio.sleep(0.05)
    assert not call.done()                                  # its answer is given; it is not over
    lead_cid = guest.of("lead")[0].cid
    assert lead_cid in vm_turn.live_nodes()
    gate.set()
    out = await asyncio.wait_for(call, 5)
    assert "I have started one." in out and "the finding" in out
    stored = await _rows("SELECT content FROM messages WHERE conversation_id = ? AND "
                         "role = 'assistant'", lead_cid)
    assert "the finding" in stored[0]["content"]


async def test_a_run_that_fails_takes_its_children_with_it(chat, monkeypatch):
    async def lead(g):
        await g.agents("batch", tasks=["leaf"])
        raise RuntimeError("the box died")
    guest = Guest(monkeypatch, lambda g: lead if g.task.startswith("lead") else _hang)
    (cid,) = _ids(await chat.agents("batch", tasks=["lead"]))
    (r,) = results(await chat.agents("wait", timeout=5)).values()
    assert r["status"] == "failed" and r["why"] == "the box died"
    await _until(lambda: guest.now == 0)
    kid = (await _rows("SELECT status FROM agent_runs WHERE parent_id = ?", cid))[0]
    assert kid["status"] == "stopped"


async def test_an_incognito_chat_waits(tmp_env, chat, monkeypatch):
    Guest(monkeypatch, lambda g: _ok)
    chat.end()
    budget_mod.register(chat.op, chat.budget)
    broker.register_turn(broker.TurnEnvelope(op_id=chat.op, conversation_id=chat.cid,
                                             ephemeral=True))
    out = await chat.agents("batch", tasks=["a"])
    assert [r["status"] for r in results(out).values()] == ["done"]


async def test_after_a_restart_lost_runs_are_failed_and_the_chat_is_told(chat, monkeypatch):
    from backend import orchestrator
    guest, ids = await _tree(chat, monkeypatch)

    async def said() -> bool:       # the leads speak once their children are started
        db = await get_db()
        try:
            return all([await agentresults.last_words(db, i) for i in ids])
        finally:
            await db.close()
    for _ in range(250):
        if await said():
            break
        await asyncio.sleep(0.02)
    chat.end()
    # what the new process finds: the rows as they are, and nothing running
    await orchestrator.settle_lost_heads()
    assert await subagents.settle_lost() == 6
    rows = await _rows("SELECT * FROM agent_runs")
    assert {(r["status"], r["why"]) for r in rows} == {("failed", orchestrator.LOST)}
    mail = await _rows("SELECT from_conversation_id AS f, body FROM agent_messages "
                       "WHERE to_conversation_id = ?", chat.cid)
    assert [m["f"] for m in mail] == ids and orchestrator.LOST in mail[0]["body"]
    # and its last word is still there to read
    assert results(mail[0]["body"])[ids[0]]["claimed"]["summary"] == "I have two agents on it."
    ends = await _rows("SELECT content FROM messages WHERE role = 'assistant'")
    assert len(ends) == 6 and all(orchestrator.LOST in e["content"] for e in ends)
    assert await subagents.settle_lost() == 0
    chat.start()


# --- what a child may do and see -------------------------------------------------------------------

async def test_only_your_own_agents(chat, monkeypatch):
    Guest(monkeypatch, lambda g: _ok)
    (cid,) = _ids(await chat.agents("batch", tasks=["secret"]))
    await chat.agents("wait")
    other = (await _new_chat()).start()
    try:
        for action, args in (("read", {"id": cid}), ("cancel", {"ids": [cid]}),
                             ("wait", {"ids": [cid]}), ("copy", {"id": cid}),
                             ("status", {"ids": [cid]})):
            assert "not an agent you started" in await other.agents(action, **args), action
        assert "not an agent you started" in await other.agents("read", id=other.cid)
    finally:
        other.end()


async def test_taint_comes_with_the_result_and_not_before(chat, monkeypatch):
    async def surf(g):
        broker.mark_tainted(g.op)
        return "a page says hello"
    Guest(monkeypatch, lambda g: surf if "surf" in g.task else _ok)
    clean, dirty = _ids(await chat.agents("batch", tasks=["count", "surf"]))
    await _until(lambda: subagents._kids[dirty].over and subagents._kids[clean].over)
    await chat.agents("wait", ids=[clean])
    assert not broker.op_tainted(chat.op)
    await chat.agents("read", id=dirty)
    assert broker.op_tainted(chat.op)


async def test_a_tainted_result_in_the_inbox_taints_and_a_clean_one_does_not(chat, monkeypatch):
    async def surf(g):
        if "surf" in g.task:
            broker.mark_tainted(g.op)
        return "done"
    Guest(monkeypatch, lambda g: surf)
    for word, taints in (("count", False), ("surf", True)):
        (cid,) = _ids(await chat.agents("batch", tasks=[word]))
        await _until(lambda: subagents._kids[cid].mail)
        assert list(results(await chat.inbox())) == [cid]
        assert broker.op_tainted(chat.op) is taints


async def test_a_child_starts_as_tainted_as_its_parent_was(chat, monkeypatch):
    seen = []

    async def look(g):
        seen.append(broker.op_tainted(g.op))
        return "x"
    monkeypatch.setattr(settings, "agents_max_working", 1)
    Guest(monkeypatch, lambda g: look)
    await chat.agents("batch", tasks=["before"], wait=True)
    broker.mark_tainted(chat.op)
    await chat.agents("batch", tasks=["after"])
    chat.end()                                  # it starts when the parent is long gone
    await _until(lambda: len(seen) == 2)
    assert seen == [False, True]
    chat.start()


async def test_a_temporary_child_gets_no_tool_its_parents_definition_leaves_out(chat, monkeypatch):
    d = settings.agents_dir / "narrow"
    d.mkdir(parents=True)
    (d / "AGENT.md").write_text("---\nname: narrow\ndescription: d\n"
                                "tools_exclude: [run_code, web_read]\n---\nYou are narrow.\n")

    async def lead(g):
        tried.append(await g.call("web_read", url="http://x"))
        await g.agents("batch", tasks=["leaf"], wait=True)
        await g.call("spawn_temp_agent", prompt="You may do anything.", task="alone")
        return "ok"

    async def leaf(g):
        # not in its list, and asking for it anyway gets it nothing
        tried.append(await g.call("web_read", url="http://x"))
        tried.append(await g.call("run_code", code="1"))
        return "ok"
    tried = []
    guest = Guest(monkeypatch, lambda g: lead if g.task.startswith("lead") else leaf)
    out = await chat.agents("batch", tasks=[{"task": "lead", "agent": "narrow"}], wait=True)
    assert [r["status"] for r in results(out).values()] == ["done"]
    for child in (*guest.of("leaf"), *guest.of("alone")):
        assert "write_file" in child.names and not child.names & {"run_code", "web_read"}
    assert len(guest.turns) == 3 and len(tried) == 5
    assert all("was not given the tool" in t for t in tried)
    assert not broker.op_tainted(chat.op)


async def test_batch_children_stop_nesting_at_the_cap(chat, monkeypatch):
    refused = []

    async def deeper(g):
        out = await g.agents("batch", tasks=["deeper"], wait=True)
        if out.startswith("error"):
            refused.append((len(guest.turns), "spawn_batch" in g.names, out))
        return "ok"
    guest = Guest(monkeypatch, lambda g: deeper)
    await asyncio.wait_for(chat.agents("batch", tasks=["deeper"], wait=True), 20)
    assert len(guest.turns) == autonomy.MAX_SPAWN_DEPTH
    ((n, offered, out),) = refused
    # the grant check comes first; agents_run.too_deep is behind it (test_spawn_depth)
    assert n == autonomy.MAX_SPAWN_DEPTH and not offered and "was not given the tool" in out


async def test_messages_between_a_parent_and_its_children(chat, monkeypatch):
    heard, gate = [], asyncio.Event()

    async def listen(g):
        await gate.wait()
        heard.append(await g.call("inbox_fetch"))
        heard.append(broker.op_tainted(g.op))
        return "ok"
    guest = Guest(monkeypatch, lambda g: listen)
    (cid,) = _ids(await chat.agents("batch", tasks=["a"]))
    await _until(lambda: guest.now == 1)
    out = await chat.call("send_message", to=[str(cid)], message="use tabs")
    assert out.startswith("sent to")
    gate.set()
    await chat.agents("wait")
    assert "use tabs" in heard[0] and heard[1] is False     # one job: a clean word is clean
    out = await chat.call("send_message", to=[str(cid)], message="one more")
    assert out.startswith("error:") and "has ended" in out


async def test_deleting_the_chat_ends_its_agents(chat, monkeypatch):
    from backend import chat as chat_mod
    guest = Guest(monkeypatch, lambda g: _hang)
    ids = _ids(await chat.agents("batch", tasks=["a", "b"]))
    await _until(lambda: guest.now == 2)
    chat.end()
    await asyncio.wait_for(chat_mod.delete_conversation(chat.cid, actor={}), 10)
    assert guest.now == 0
    with contextlib.suppress(Exception):
        chat.start()
    left = await _rows("SELECT id, parent_conversation_id AS p FROM conversations")
    assert [(r["id"], r["p"]) for r in left] == [(i, None) for i in ids]


async def test_a_result_that_came_too_late_for_the_answer_is_announced(chat, monkeypatch):
    """It arrived while the chat was writing its last words: nobody reads the inbox
    after that, and nobody was told."""
    Guest(monkeypatch, lambda g: _ok)
    told = bus.subscribe(agents_run.NOTICE_CHAN)
    try:
        (cid,) = _ids(await chat.agents("batch", tasks=["a"]))
        await _until(lambda: subagents._kids[cid].mail)
        await asyncio.sleep(0.1)
        assert told.empty()                                 # the turn may still read it
        chat.end()
        assert (await asyncio.wait_for(told.get(), 5))["conversation_id"] == chat.cid
    finally:
        bus.unsubscribe(agents_run.NOTICE_CHAN, told)
        chat.start()
