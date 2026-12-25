"""The server half of the headless CLI (docs/simple-contract.md): the run object
(GET /api/chat/{id}/result), plain chats in the agents list, the asks list, the
conversation id in a header, one stop for every kind of run, and what an `agent`
token may and may not do.

Offline: runs are rows, plan state is a .plan.json, a live run is a sleeping task
in the table that holds the real one, and a chat turn is a scripted stand-in."""
import asyncio
import contextlib

import httpx
import pytest

from backend import (agents_run, agenttree, devicetokens, localexec, operator_ask,
                     orchestrator, runtime)
from backend import chat as chat_mod
from backend import plan as plan_mod
from backend.auth import hash_password
from backend.config import settings
from backend.db import get_db, init_db, open_conversation
from backend.main import app
from backend.memory import ensure_memory_seeds
from backend.vm import broker
from backend.vm import turn as vm_turn

SLUG = "alpha"
RUN_KEYS = {"id", "parent_id", "kind", "status", "title", "agent", "project", "model",
            "started_at", "ended_at", "final", "error", "needs", "cost_usd"}
ALLOW = [{"question": "Run rm -rf build?", "options": ["Yes", "No"],
          "multi_select": False}]
WHICH = [{"question": "Which database?", "options": ["SQLite", "Postgres"],
          "multi_select": False}]


@pytest.fixture
async def client(tmp_env, monkeypatch):
    # ids restart at 1 in every test DB: another test's live runs must not count
    monkeypatch.setattr(chat_mod, "_active_turns", {})
    monkeypatch.setattr(chat_mod, "_turn_actors", {})
    monkeypatch.setattr(chat_mod, "_posting", set())
    monkeypatch.setattr(chat_mod, "RESULT_RECHECK_S", 0)
    monkeypatch.setattr(agents_run, "_active_runs", {})
    monkeypatch.setattr(plan_mod, "_runs", {})
    monkeypatch.setattr(plan_mod, "_live_items", {})
    monkeypatch.setattr(broker, "_envelopes", {})
    monkeypatch.setattr(broker, "_op_tokens", {})
    monkeypatch.setattr(vm_turn, "_live", set())
    localexec.reset_for_tests()
    operator_ask.reset_for_tests()
    await init_db()
    ensure_memory_seeds()
    await _sql("INSERT INTO users (username, password_hash) VALUES (?, ?)",
               ("operator", hash_password("hunter2")))
    async with _http() as c:
        await c.post("/api/auth/login", json={"username": "operator", "password": "hunter2"})
        await c.post("/api/projects", json={"name": "Alpha", "summary": "a"})
        yield c
    localexec.reset_for_tests()
    operator_ask.reset_for_tests()


def _http(token: str | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": f"Bearer {token}"} if token else {})


@pytest.fixture
async def agent(client):
    """A client with an agent token; `agent.device` is the token's id."""
    raw, tid = await devicetokens.mint("bot", by="operator", scope="agent")
    async with _http(raw) as c:
        c.device = tid
        yield c


@pytest.fixture
async def cli(client):
    raw, tid = await devicetokens.mint("laptop", by="operator", scope="cli")
    async with _http(raw) as c:
        c.device = tid
        yield c


@pytest.fixture
async def sleeper():
    """sleeper() -> a task that runs until something stops it."""
    tasks = []

    def make():
        tasks.append(asyncio.get_running_loop().create_task(asyncio.sleep(3600)))
        return tasks[-1]
    yield make
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _sql(q, args=()):
    db = await get_db()
    try:
        cur = await db.execute(q, args)
        await db.commit()
        return cur.lastrowid
    finally:
        await db.close()


async def _conv(*messages, **kw) -> int:
    """A conversation with these messages: user, assistant, user, ..."""
    db = await get_db()
    try:
        cid = await open_conversation(db, project=kw.pop("project", None),
                                      title=kw.pop("title", "t"), **kw)
    finally:
        await db.close()
    for i, text in enumerate(messages):
        await _sql("INSERT INTO messages (conversation_id, role, content) VALUES (?, ?, ?)",
                   (cid, "assistant" if i % 2 else "user", text))
    return cid


async def _last(cid) -> str:
    db = await get_db()
    try:
        async with db.execute("SELECT content FROM messages WHERE conversation_id = ? "
                              "ORDER BY id DESC LIMIT 1", (cid,)) as cur:
            return (await cur.fetchone())["content"]
    finally:
        await db.close()


async def _run(c, cid) -> dict:
    r = await c.get(f"/api/chat/{cid}/result")
    assert r.status_code == 200, r.text
    d = r.json()
    assert set(d) == RUN_KEYS and d["id"] == cid
    return d


@contextlib.asynccontextmanager
async def _asking(cid, questions=WHICH, **extra):
    """An agent of conversation `cid` parked on an ask. Yields the ask's id."""
    async def turn():
        runtime.conversation_id.set(cid)
        runtime.event_chan.set(f"chat:{cid}")
        with contextlib.suppress(operator_ask.AskCancelled):
            return await operator_ask.ask(questions, extra=extra or None)
    before = set(operator_ask._pending)
    t = asyncio.create_task(turn())
    for _ in range(300):
        if new := set(operator_ask._pending) - before:
            break
        await asyncio.sleep(0.01)
    try:
        yield new.pop()
    finally:
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)


def _permission(cid):
    return _asking(cid, ALLOW, kind="permission", tool="run_code", detail="rm -rf build")


async def _plan(items, **fields):
    plan = plan_mod.empty_plan()
    for f in items:
        it = plan_mod.new_item(plan, title=f.pop("title", "step"))
        it.update(f)
        plan["items"].append(it)
    plan.update(fields)
    await plan_mod.save(SLUG, plan)


def _envelope(op_id, cid, parent=None):
    broker._envelopes[op_id] = broker.TurnEnvelope(op_id=op_id, conversation_id=cid,
                                                   parent_op=parent)
    broker.register_token(op_id, "secret-" + op_id)


# --- the run object: each status ----------------------------------------------------

async def test_result_of_an_unknown_or_temporary_chat_is_404(client):
    assert (await client.get("/api/chat/424242/result")).status_code == 404
    temp = await _conv("hi", "secret answer", ephemeral=True)
    assert (await client.get(f"/api/chat/{temp}/result")).status_code == 404


async def test_a_done_run_carries_its_last_answer_and_cost(client):
    cid = await _conv("first", "one", "second", "x" * 5000, project=SLUG, agent="news")
    await _sql("INSERT INTO model_calls (conversation_id, model, input_tokens, output_tokens, "
               "cache_hit, cache_miss) VALUES (?, 'deepseek-chat', 1000000, 1000000, 0, 1000000)",
               (cid,))
    d = await _run(client, cid)
    assert d["status"] == "done" and d["final"] == "x" * 5000      # whole, never cut
    assert d["error"] is None and d["needs"] is None and d["parent_id"] is None
    assert (d["kind"], d["agent"], d["project"]) == ("chat", "news", SLUG)
    assert d["model"] == "deepseek-chat"          # no pin: the model it really ran on
    assert d["started_at"] and d["ended_at"]
    info = (await client.get(f"/api/conversations/{cid}/info")).json()
    assert d["cost_usd"] == info["cost_usd"] > 0


async def test_a_failed_chat_says_why(client):
    cid = await _conv("go", "(turn failed: provider said 402 (no balance))")
    d = await _run(client, cid)
    assert d["status"] == "failed" and d["final"] is None
    assert d["error"] == "provider said 402 (no balance)"


async def test_an_agent_run_that_died_without_a_word_is_failed(client):
    d = await _run(client, await _conv("go", kind="agent"))
    assert d["status"] == "failed" and d["error"] == agenttree.NO_ANSWER


async def test_a_run_read_while_it_stores_its_answer_is_read_again(client, monkeypatch):
    cid = await _conv("go", kind="agent")
    real, reads = chat_mod._read_run, []

    async def read(c):
        out = await real(c)
        if not reads:
            await _sql("INSERT INTO messages (conversation_id, role, content) "
                       "VALUES (?, 'assistant', 'here it is')", (c,))
        reads.append(out["status"])
        return out
    monkeypatch.setattr(chat_mod, "_read_run", read)
    d = await _run(client, cid)
    assert reads == ["failed", "done"] and d["final"] == "here it is"


async def test_a_stopped_run_is_stopped(client):
    d = await _run(client, await _conv("go", chat_mod.INTERRUPTED_MARKER))
    assert d["status"] == "stopped"
    assert d["final"] is None and d["error"] is None


async def test_a_running_run_has_no_answer_yet(client, sleeper):
    cid = await _conv("one", "old answer", "two")
    chat_mod._active_turns[cid] = sleeper()
    d = await _run(client, cid)
    assert d["status"] == "running"
    assert d["final"] is None and d["ended_at"] is None and d["needs"] is None
    # the answer is stored a moment before the turn lets go of its flag
    await _sql("INSERT INTO messages (conversation_id, role, content) "
               "VALUES (?, 'assistant', 'new answer')", (cid,))
    d = await _run(client, cid)
    assert d["status"] == "done" and d["final"] == "new answer"


async def test_a_run_parked_on_an_ask_needs_you(client, sleeper):
    top = await _conv("go", mode="orchestrate", project=SLUG)
    sub = await _conv("part", kind="agent", parent=top)
    chat_mod._active_turns[top] = sleeper()
    agents_run._active_runs[sub] = sleeper()
    async with _asking(sub):
        d = await _run(client, sub)
        assert d["status"] == "needs_you" and d["parent_id"] == top
        assert d["needs"] == "waiting on your answer: Which database?"
        d = await _run(client, top)           # its agent holds it up as well
        assert d["status"] == "needs_you" and d["kind"] == "orchestrator"
        assert d["needs"] == f"waiting on your answer (run {sub} asks): Which database?"
    async with _permission(sub):
        assert (await _run(client, sub))["needs"] == \
            "waiting on your permission: Run rm -rf build?"
    assert (await _run(client, sub))["status"] == "running"


async def test_a_finished_run_with_an_approval_left_is_done(client):
    cid = await _conv("go", "committed, waiting for your approval", project=SLUG)
    await _sql("INSERT INTO git_requests (project_slug, kind, message, conversation_id) "
               "VALUES (?, 'commit', 'add login', ?)", (SLUG, cid))
    d = await _run(client, cid)
    assert d["status"] == "done" and d["final"].startswith("committed")
    assert d["needs"] == "approval pending: git commit: add login"


async def test_a_sub_agent_ends_with_its_rollup(client):
    async def node(rollup, *msgs):
        cid = await _conv(*msgs, kind="subagent")
        await _sql("UPDATE conversations SET rollup = ? WHERE id = ?", (rollup, cid))
        return await _run(client, cid)
    d = await node("all good", "go")
    assert (d["status"], d["final"]) == ("done", "all good")
    d = await node("error: the guest died", "go")
    assert (d["status"], d["error"]) == ("failed", "the guest died")
    d = await node(agenttree.STOPPED, "go")
    assert (d["status"], d["error"]) == ("stopped", None)


async def test_a_run_lost_in_a_restart_is_failed_and_says_so(client):
    """One rule for every kind of run, in the result and in the tree: `stopped` is
    only what somebody stopped."""
    chat = await _conv("go")
    agent = await _conv("go", kind="agent")
    worker = await _conv("go", kind="subagent")
    funnel = await _conv(kind="head", title="[head] x")
    plan = await _conv(kind="head", title="[head] Plan: x", project=SLUG)
    item = await _conv("brief", kind="agent", parent=plan, project=SLUG)
    await _plan([{"status": "running", "conversation_id": item}], root_id=plan, status="running")
    await _sql("UPDATE conversations SET started_at = '2026-01-01 10:00:00'")
    await _sql("UPDATE messages SET created_at = '2026-01-01 10:00:01'")
    await orchestrator.settle_lost_heads()                       # what the server does at boot
    every = (chat, agent, worker, funnel, plan, item)
    for cid in every:
        d = await _run(client, cid)
        assert (d["status"], d["error"]) == ("failed", agenttree.LOST), d
    tree = (await client.get("/api/chat/agents?scope=all&chats=1")).json()["nodes"]
    assert {n["id"]: (n["status"], n["error"]) for n in tree} == dict.fromkeys(
        every, ("failed", agenttree.LOST))


async def test_results_of_a_plan_and_its_items(client, sleeper):
    head = await _conv(kind="head", title="[head] Plan: ship it", project=SLUG)
    ids = [await _conv("brief", *said, kind="agent", parent=head, project=SLUG)
           for said in (["built"], [], [], [], ["half of it"])]
    done, failed, blocked, live, retried = ids
    await _plan([{"status": "done", "conversation_id": done},
                 {"status": "failed", "conversation_id": failed, "last_error": "tests are red"},
                 {"status": "blocked", "conversation_id": blocked, "last_error": "needs a key"},
                 {"status": "running", "conversation_id": live,
                  "history": [{"conversation_id": retried, "outcome": "failed",
                               "error": "no report"}]}],
                root_id=head, status="running")
    plan_mod._runs[SLUG] = sleeper()
    got = {c: await _run(client, c) for c in ids}
    assert got[done]["status"] == "done" and got[done]["final"] == "built"
    assert got[failed]["status"] == "failed" and got[failed]["error"] == "tests are red"
    assert got[blocked]["status"] == "needs_you"
    assert got[blocked]["needs"] == "plan item blocked: needs a key"
    assert got[live]["status"] == "running"
    assert got[retried]["status"] == "failed" and got[retried]["error"] == "no report"

    # the plan itself
    plan_mod._runs.clear()
    await _plan([], root_id=head, status="paused", paused_reason="three items failed")
    d = await _run(client, head)
    assert d["status"] == "needs_you" and "three items failed" in d["needs"]
    await _plan([], root_id=head, status="done")
    await _sql("UPDATE conversations SET rollup = 'shipped' WHERE id = ?", (head,))
    d = await _run(client, head)
    assert (d["status"], d["final"], d["kind"]) == ("done", "shipped", "head")


# --- GET /chat/agents?chats=1 --------------------------------------------------------

async def test_chats_adds_plain_chats_and_changes_nothing_else(client, sleeper):
    plain = await _conv("hi", "hello")
    died = await _conv("hi", "(turn failed: boom)")
    busy = await _conv("hi")
    job = await _conv("work", "done", kind="agent", agent="news")
    chat_mod._active_turns[busy] = sleeper()

    async def nodes(**params):
        r = await client.get("/api/chat/agents", params=params)
        return {n["id"]: n for n in r.json()["nodes"]}
    without = await nodes(scope="all")
    assert set(without) == {job}
    got = await nodes(scope="all", chats=1)
    assert set(got) == {plain, died, busy, job}
    assert RUN_KEYS <= set(got[plain])
    assert "cost_usd" not in without[job] and "final" not in without[job]
    assert {k: got[job][k] for k in without[job]} == without[job]
    assert {c: n["status"] for c, n in got.items()} == {
        plain: "done", died: "failed", busy: "running", job: "done"}
    assert got[died]["error"] == "boom"
    assert set(await nodes(chats=1)) == {busy}                       # scope=active
    r = (await client.get("/api/chat/agents",
                          params={"scope": "finished", "chats": 1, "limit": 2})).json()
    assert r["total"] == 3 and len(r["nodes"]) == 2


async def test_the_agents_list_costs_the_same_queries_at_any_size(client, monkeypatch):
    import aiosqlite
    real, seen = aiosqlite.Connection.execute, []

    def execute(self, sql, *a, **kw):
        seen.append(sql)
        return real(self, sql, *a, **kw)

    async def queries():
        monkeypatch.setattr(aiosqlite.Connection, "execute", execute)
        seen.clear()
        r = await client.get("/api/chat/agents", params={"scope": "all", "chats": 1})
        monkeypatch.setattr(aiosqlite.Connection, "execute", real)
        return len(r.json()["nodes"]), len(seen)
    await _conv("a", "b")
    few = await queries()
    for _ in range(15):
        await _conv("a", "b")
    many = await queries()
    assert (few[0], many[0]) == (1, 16) and few[1] == many[1]


# --- GET /chat/asks ------------------------------------------------------------------

async def test_asks_lists_questions_and_permission_asks(client, cli, agent):
    assert (await client.get("/api/chat/asks")).json() == {"items": []}
    a, b = await _conv("go"), await _conv("go", kind="agent", agent="news")
    async with _asking(a) as first, _permission(b) as second:
        for who in (client, cli, agent):
            items = (await who.get("/api/chat/asks")).json()["items"]
            assert [(i["id"], i["conversation_id"], i["kind"]) for i in items] == [
                (first, a, "question"), (second, b, "permission")]
            assert items[0]["questions"][0]["options"] == ["SQLite", "Postgres"]
            assert items[1]["detail"] == "rm -rf build" and all(i["label"] for i in items)
        r = await cli.post(f"/api/chat/{b}/answer",
                           json={"id": second, "answers": [{"selected": ["Yes"]}]})
        assert r.status_code == 200, r.text                # a person's token still answers
        assert [i["id"] for i in (await client.get("/api/chat/asks")).json()["items"]] == [first]
    async with _http() as nobody:
        assert (await nobody.get("/api/chat/asks")).status_code == 401
        assert (await nobody.get(f"/api/chat/{a}/result")).status_code == 401


# --- POST /chat ----------------------------------------------------------------------

@pytest.fixture
def replies(monkeypatch):
    async def turn(cid, system_prompt, history, **kw):
        yield {"type": "final", "content": "the reply"}
    real = chat_mod.start_turn

    def start_turn(*a, **kw):
        _started.append(real(*a, **kw))
        return _started[-1]
    _started.clear()
    monkeypatch.setattr(chat_mod, "start_turn", start_turn)
    monkeypatch.setattr(chat_mod, "guest_turn", turn)
    # naming the chat and its journal line are model calls made after the answer
    monkeypatch.setattr(chat_mod, "_spawn_background", lambda coro: coro.close())


_started: list = []


async def _settle():
    """Let the turns end for good: the answer goes out before a turn is done."""
    await asyncio.gather(*_started, return_exceptions=True)


async def _post(c, **body):
    r = await c.post("/api/chat", json={"message": "hi", **body})
    await _settle()
    return r


async def test_post_chat_names_the_conversation_in_a_header(client, replies):
    r = await _post(client)
    cid = int(r.headers["X-Conversation-Id"])
    assert f'"conversation_id": {cid}' in r.text
    assert (await _run(client, cid))["final"] == "the reply"
    r = await _post(client, conversation_id=cid)
    assert r.headers["X-Conversation-Id"] == str(cid)
    await _sql("INSERT INTO messages (conversation_id, role, content) "
               "VALUES (?, 'assistant', '(turn failed: boom)')", (cid,))
    r = await client.post(f"/api/chat/{cid}/resume")
    await _settle()
    assert r.status_code == 200 and r.headers["X-Conversation-Id"] == str(cid)


# --- stop: every kind of run ----------------------------------------------------------

async def _stop(c, cid, **body):
    r = await c.post(f"/api/chat/{cid}/stop", json=body or None)
    assert r.status_code == 200, r.text
    await asyncio.sleep(0)
    return r.json()


async def test_stop_reaches_a_chat_and_an_agent_run(client, sleeper):
    chat, run = await _conv("go"), await _conv("go", kind="agent")
    a = chat_mod._active_turns[chat] = sleeper()
    b = agents_run._active_runs[run] = sleeper()
    assert (await _stop(client, chat))["stopped"] and a.cancelled() and not b.done()
    assert (await _stop(client, run))["stopped"] and b.cancelled()


async def test_stop_of_nothing_says_so(client):
    assert await _stop(client, 424242) == {"stopped": False, "still_running": []}
    cid = await _conv("go", "done")
    assert not (await _stop(client, cid))["stopped"]
    assert (await _run(client, cid))["final"] == "done"        # and leaves no marker


async def test_stop_reaches_a_plan(client, sleeper):
    top = await _conv("go", "launched", mode="orchestrate", project=SLUG)
    head = await _conv(kind="head", title="[head] Plan: x", project=SLUG, parent=top)
    item = await _conv("brief", kind="agent", parent=head, project=SLUG)
    await _plan([{"status": "running", "conversation_id": item}], root_id=head, status="running")
    t = plan_mod._runs[SLUG] = sleeper()
    async with _asking(item):
        d = await _stop(client, top)       # the orchestrator's turn is over: its plan is not
        assert d == {"stopped": False, "still_running": [head]} and not t.done()
        assert (await _stop(client, head))["stopped"] and t.cancelled()
        assert operator_ask.open_asks() == []


async def test_stop_with_tree_takes_the_plan_along(client, sleeper):
    top = await _conv("go", mode="orchestrate", project=SLUG)
    head = await _conv(kind="head", title="[head] Plan: x", project=SLUG, parent=top)
    await _plan([], root_id=head, status="running")
    turn = chat_mod._active_turns[top] = sleeper()
    plan = plan_mod._runs[SLUG] = sleeper()
    assert await _stop(client, top, tree=True) == {"stopped": True, "still_running": []}
    assert turn.cancelled() and plan.cancelled()


async def test_stop_of_a_plan_item_keeps_it_stopped(client, sleeper):
    head = await _conv(kind="head", title="[head] Plan: x", project=SLUG)
    item = await _conv("brief", kind="agent", parent=head, project=SLUG)
    await _plan([{"status": "running", "conversation_id": item}, {"title": "other"}],
                root_id=head, status="running")
    plan_mod._live_items[item] = {"project": SLUG, "item_id": "i1", "title": "step"}
    runner = plan_mod._runs[SLUG] = sleeper()
    _envelope("guest:item", item)
    assert (await _stop(client, item))["stopped"]
    it = plan_mod.load(SLUG)["items"][0]
    assert it["status"] == "failed" and it["last_error"] == "stopped on request"
    assert not broker.verify_token("guest:item", "secret-guest:item")
    assert not runner.done()                                # the rest of the plan goes on
    assert (await _run(client, item))["status"] == "stopped"


@pytest.fixture
def runner(monkeypatch):
    """The real plan runner with scripted items: "hang" never answers by itself."""
    @contextlib.asynccontextmanager
    async def no_workspace(project, *, top_level):
        yield
    monkeypatch.setattr(orchestrator, "job_workspace", no_workspace)
    monkeypatch.setattr(settings, "plan_tick_seconds", 0.01)

    async def turn(cid, system_prompt, history, **kw):
        info = plan_mod.live_item(cid)
        if info["title"] == "hang":
            await asyncio.sleep(3600)
        await plan_mod.report(SLUG, cid=cid, item_id=None, status="done", summary="built")
        yield {"type": "final", "content": "built"}
    monkeypatch.setattr(agents_run, "run_agent_turn", turn)

    async def rollup(system, user, temperature=0.3):
        return "ROLLUP"
    monkeypatch.setattr(plan_mod, "complete_text", rollup)


async def _start_plan(client, *titles):
    """-> (the plan's head, the conversation of its first item, the runner's task)"""
    await client.put(f"/api/projects/{SLUG}/plan", json={"items": [{"title": t} for t in titles]})
    r = await client.post(f"/api/projects/{SLUG}/plan/run", json={"confirm_peak": True})
    assert r.status_code == 200, r.text
    task = plan_mod._runs[SLUG]
    for _ in range(500):
        if hung := [c for c, v in plan_mod._live_items.items() if v["title"] == "hang"]:
            return r.json()["root_id"], hung[0], task
        await asyncio.sleep(0.01)
    raise AssertionError("the item never started")


async def test_the_runner_leaves_a_stopped_item_stopped_and_goes_on(client, runner):
    head, item, task = await _start_plan(client, "hang", "quick")
    assert [(await _run(client, c))["status"] for c in (head, item)] == ["running", "running"]
    assert (await _stop(client, item))["stopped"]
    await asyncio.wait_for(task, 15)
    items = plan_mod.load(SLUG)["items"]
    assert [i["status"] for i in items] == ["failed", "done"]
    assert items[0]["last_error"] == "stopped on request" and items[0]["conversation_id"] == item
    assert (await _run(client, item))["status"] == "stopped"
    assert (await _run(client, items[1]["conversation_id"]))["final"] == "built"


async def test_stop_ends_a_real_plan_run_and_its_items(client, runner):
    head, item, task = await _start_plan(client, "hang")
    assert (await _stop(client, head))["stopped"]
    await asyncio.wait({task}, timeout=15)
    assert task.done()
    for cid in (head, item):
        d = await _run(client, cid)
        assert d["status"] == "stopped" and d["final"] is None and d["error"] is None
    assert not (await _stop(client, head))["stopped"]


async def test_stop_of_a_sub_agent_leaves_its_parent_running(client, sleeper):
    top = await _conv("go")
    sub = await _conv("part", kind="subagent", parent=top)
    turn = chat_mod._active_turns[top] = sleeper()
    _envelope("guest:top", top)
    _envelope("guest:sub", sub, parent="guest:top")
    call = sleeper()
    broker.track_inflight("guest:sub", call)
    assert (await _stop(client, sub))["stopped"]
    assert call.cancelled() and not turn.done()
    assert broker.verify_token("guest:top", "secret-guest:top")
    assert not broker.verify_token("guest:sub", "secret-guest:sub")
    # its loop then dies of the refused call: still a stop, whichever way it is kept
    db = await get_db()
    try:
        await agents_run.record_failure(db, sub, RuntimeError("unknown_op_id"))
    finally:
        await db.close()
    await orchestrator.settle_rollup(sub, "error: unknown_op_id")
    broker._envelopes.clear()
    assert (await _run(client, sub))["status"] == "stopped"
    assert await _last(sub) == chat_mod.INTERRUPTED_MARKER


# --- the agent scope: its own runs -----------------------------------------------------

async def _family(device):
    """(a run this token started, an agent beneath it, somebody else's run)"""
    mine = await _conv("go", "(turn failed: boom)", device_id=device)
    child = await _conv("part", kind="agent", parent=mine)
    return mine, child, await _conv("theirs", "(turn failed: boom)")


async def test_an_agent_token_starts_reads_and_continues_its_runs(agent, replies):
    r = await _post(agent)
    cid = int(r.headers["X-Conversation-Id"])
    assert (await _run(agent, cid))["final"] == "the reply"
    assert (await _post(agent, conversation_id=cid)).status_code == 200
    theirs = await _conv("private", "answer")
    assert (await _run(agent, theirs))["final"] == "answer"         # it reads what cli reads
    assert (await agent.get("/api/chat/agents?chats=1")).status_code == 200


async def test_an_agent_token_changes_only_its_own_runs(agent, cli, client, replies):
    """Every route that acts on one conversation. Whose run it is comes from its row,
    so nothing here depends on what this process remembers (_turn_actors is empty,
    as after a restart)."""
    mine, child, theirs = await _family(agent.device)
    assert chat_mod._turn_actors == {}

    async def each(c, cid):
        out = {}
        for name, method, path, body in (
                ("stop", "POST", f"/api/chat/{cid}/stop", None),
                ("message", "POST", f"/api/chat/{cid}/message", {"text": "hey"}),
                ("mode", "PUT", f"/api/chat/{cid}/permission_mode", {"mode": "ask"}),
                ("rename", "PATCH", f"/api/conversations/{cid}", {"title": "new"}),
                ("resume", "POST", f"/api/chat/{cid}/resume", None),
                ("post", "POST", "/api/chat", {"message": "x", "conversation_id": cid}),
                ("delete", "DELETE", f"/api/conversations/{cid}", None)):
            r = await c.request(method, path, json=body)
            out[name] = r
            await _settle()
        return out

    refused = await each(agent, theirs)
    assert {n: r.status_code for n, r in refused.items()} == dict.fromkeys(refused, 403)
    for r in refused.values():
        assert "only the runs it started" in r.json()["detail"]
        assert "POST /api/chat" in r.json()["detail"]             # what to do instead
    assert await _last(theirs) == "(turn failed: boom)"            # and nothing happened

    # 409: allowed, but nothing is running there to take a message / to resume
    ok = {"stop": 200, "message": 409, "mode": 200, "rename": 200, "resume": 200,
          "post": 200, "delete": 200}
    got = await each(agent, child)
    assert {n: r.status_code for n, r in got.items()} == {**ok, "resume": 409}
    assert {n: r.status_code for n, r in (await each(agent, mine)).items()} == ok
    # a person's own token is as it was
    assert {n: r.status_code for n, r in (await each(cli, theirs)).items()} == ok
    assert (await agent.post("/api/chat/424242/stop")).status_code == 404


async def test_another_agent_token_is_another_owner(agent):
    mine, child, _ = await _family(agent.device)
    raw, _tid = await devicetokens.mint("other", by="operator", scope="agent")
    async with _http(raw) as other:
        for cid in (mine, child):
            assert (await other.post(f"/api/chat/{cid}/stop")).status_code == 403


# --- the agent scope: asks --------------------------------------------------------------

async def test_an_agent_token_never_answers_a_permission_ask(agent, client):
    mine, child, _ = await _family(agent.device)
    async with _permission(child) as ask:
        for body in ({"answers": [{"selected": ["Yes"]}]}, {"answers": [{"selected": ["No"]}]},
                     {"skipped": True}):
            for cid in (child, mine):
                r = await agent.post(f"/api/chat/{cid}/answer", json={"id": ask, **body})
                assert r.status_code == 403 and "a person" in r.json()["detail"]
        assert [i["id"] for i in operator_ask.open_asks()] == [ask]        # still waiting
        r = await client.post(f"/api/chat/{child}/answer",
                              json={"id": ask, "answers": [{"selected": ["Yes"]}]})
        assert r.status_code == 200


async def test_an_agent_token_answers_questions_of_its_own_runs(agent):
    mine, child, theirs = await _family(agent.device)
    yes = {"answers": [{"selected": ["SQLite"]}]}
    async with _asking(child) as ask:
        assert (await agent.post(f"/api/chat/{mine}/answer",
                                 json={"id": ask, **yes})).status_code == 200
    async with _asking(theirs) as ask:
        # named through its own run too: the run that asks is what counts
        for cid in (theirs, mine):
            r = await agent.post(f"/api/chat/{cid}/answer", json={"id": ask, **yes})
            assert r.status_code == 403, cid
        assert len(operator_ask.open_asks()) == 1
    r = await agent.post(f"/api/chat/{mine}/answer", json={"id": "ask_gone", **yes})
    assert r.status_code == 404


# --- the agent scope: permission modes ----------------------------------------------------

async def test_an_agent_token_never_loosens_a_permission_mode(agent, cli, client, replies):
    async def put(c, cid, mode):
        return (await c.put(f"/api/chat/{cid}/permission_mode",
                            json={"mode": mode})).status_code
    for mode, code in (("yolo-full", 403), ("safe-yolo", 200), ("auto", 200), ("ask", 200)):
        r = await _post(agent, permission_mode=mode)
        assert r.status_code == code, mode
    assert "stricter" in (await _post(agent, permission_mode="yolo-full")).json()["detail"]

    cid = await _conv("go", "ok", device_id=agent.device)
    child = await _conv("part", "ok", kind="agent", parent=cid)
    assert await put(agent, cid, "auto") == 200
    assert await put(agent, cid, "safe-yolo") == 403
    assert await put(agent, child, "safe-yolo") == 403              # it inherits auto
    assert await put(client, cid, "ask") == 200                    # a person tightens it
    assert await put(agent, cid, "auto") == 403
    assert (await _post(agent, conversation_id=cid, permission_mode="auto")).status_code == 403
    assert (await _post(agent, conversation_id=cid)).status_code == 200
    assert await put(cli, cid, "safe-yolo") == 200                 # a person's token may
    assert await put(cli, cid, "yolo-full") == 403


# --- the agent scope: bulk stop and revoke -------------------------------------------------

async def _busy(device, sleeper):
    """A token's running chat, agent run and plan beside somebody else's chat."""
    mine, child, theirs = await _family(device)
    head = await _conv(kind="head", title="[head] Plan: x", project=SLUG, parent=mine)
    chat_mod._active_turns.update({mine: sleeper(), theirs: sleeper()})
    agents_run._active_runs[child] = sleeper()
    plan_mod._runs[SLUG] = sleeper()
    return mine, child, theirs, head


def _alive(mine, child, theirs):
    return [not t.done() for t in (chat_mod._active_turns[mine], agents_run._active_runs[child],
                                   plan_mod._runs[SLUG], chat_mod._active_turns[theirs])]


async def test_stop_all_of_an_agent_token_is_its_own_tree(agent, client, sleeper):
    mine, child, theirs, _ = await _busy(agent.device, sleeper)
    d = (await agent.post("/api/chat/stop-all", json={"dry_run": True})).json()
    assert d == {"count": 3, "dry_run": True, "conversations": [mine, child], "plans": [SLUG]}
    assert _alive(mine, child, theirs) == [True] * 4
    assert (await agent.post("/api/chat/stop-all")).json()["count"] == 3
    await asyncio.sleep(0)
    assert _alive(mine, child, theirs) == [False, False, False, True]


async def test_stop_project_of_an_agent_token_spares_others(agent, client, sleeper):
    theirs_head = await _conv(kind="head", title="[head] Plan: x", project=SLUG)
    plan_mod._runs[SLUG] = sleeper()
    mine = await _conv("go", project=SLUG, device_id=agent.device)
    chat_mod._active_turns[mine] = sleeper()
    d = (await agent.post("/api/chat/stop-project", json={"project": SLUG})).json()
    assert d["conversations"] == [mine] and d["plans"] == []
    assert (await agent.post(f"/api/chat/{theirs_head}/stop")).status_code == 403
    await asyncio.sleep(0)
    assert not plan_mod._runs[SLUG].done()


async def test_revoking_an_agent_token_stops_what_it_started(agent, client, sleeper):
    mine, child, theirs, _ = await _busy(agent.device, sleeper)
    r = await client.delete(f"/api/devices/{agent.device}")
    assert r.json() == {"ok": True, "stopped_turns": 3}
    await asyncio.sleep(0)
    assert _alive(mine, child, theirs) == [False, False, False, True]
    assert (await agent.get("/api/chat/agents")).status_code == 401


# --- the agent scope: no way around -----------------------------------------------------------

async def test_the_rest_of_the_server_stays_closed_to_an_agent_token(agent, client):
    """Schedules, plans, agent runs, approvals, tokens: a full login's, so 401."""
    for method, path, body in (
            ("POST", "/api/devices/login-code", {"scope": "cli"}),
            ("GET", "/api/devices", None),
            ("DELETE", "/api/devices/1", None),
            ("GET", "/api/schedules", None),
            ("POST", "/api/schedules", {"name": "x", "task": "x", "cron": "* * * * *"}),
            ("POST", f"/api/projects/{SLUG}/plan/run", {}),
            ("PUT", f"/api/projects/{SLUG}/plan", {"items": []}),
            ("POST", "/api/agents/news/run", {"task": "x"}),
            ("GET", "/api/secrets", None)):
        r = await agent.request(method, path, json=body)
        assert r.status_code == 401, f"{method} {path}: {r.status_code}"
