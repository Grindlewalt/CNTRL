"""An orchestrator in charge of a plan: its own item list, stopping and changing items,
seeing what runs, waiting for the right thing, many items at once, and a plan that a
restart of the server cut off."""
import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

from backend import agents_run, agentslots, orchestrator
from backend import plan as plan_mod
from backend.config import settings
from backend.db import get_db, open_conversation
from tests.test_plan import (SLUG, _by_id, _const, _put, _report, _scripted,  # noqa: F401
                             _wait_run, client)
from tests.test_plan_bugs import _run


async def _until(cond, seconds=5.0):
    for _ in range(int(seconds / 0.01)):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("it did not happen in time")


def _status(iid):
    return _by_id(plan_mod.load(SLUG))[iid]["status"]


@pytest.fixture
def no_planner(monkeypatch):
    async def refuse(*a, **k):
        raise AssertionError("the planner was called")
    monkeypatch.setattr(plan_mod, "complete_text", refuse)


# --- an own list of items -------------------------------------------------------

async def test_an_own_list_needs_no_planner_and_keeps_its_links(client, no_planner, tmp_env):
    (tmp_env / "agents" / "smith").mkdir(parents=True)
    (tmp_env / "agents" / "smith" / "AGENT.md").write_text("---\nname: smith\n---\nx\n")
    p = await plan_mod.plan_from_items(SLUG, [
        {"id": "base", "title": "Base", "brief": "Write base.py", "check": "python3 base.py"},
        {"id": "ui", "title": "UI", "brief": "Write ui.py", "depends_on": ["base"],
         "assignee": "smith", "files": ["ui.py"]},
        {"title": "Verify", "brief": "Run it", "soft_deps": ["ui", "Base"]},
        {"title": "Look", "brief": "Judge", "reviews": ["ui"]}],
        title="mine", isolation="branches", check="", concurrency=7)
    i1, i2, i3, i4 = p["items"]
    assert i1["check"] == "python3 base.py" and i2["depends_on"] == ["i1"]
    assert i2["assignee"] == "smith" and i2["files"] == ["ui.py"]
    assert i3["depends_on"] == ["i2", "i1"] == i3["soft_deps"]
    assert i4["reviews"] == ["i2"] == i4["soft_deps"]
    assert (p["title"], p["isolation"], p["check"], p["max_concurrent"]) == \
        ("mine", "branches", "", 7)
    assert plan_mod.load(SLUG)["items"] == p["items"]


@pytest.mark.parametrize("items,why", [
    ([{"title": "a", "brief": "a", "depends_on": ["zz"]}], "zz"),
    ([{"title": "a", "brief": "a", "assignee": "ghost"}], "ghost"),
    ([{"title": "a", "brief": "a", "dependson": []}], "dependson"),
    ([{"id": "a", "title": "a", "brief": "a", "depends_on": ["b"]},
      {"id": "b", "title": "b", "brief": "b", "depends_on": ["a"]}], "circle"),
    ([{"id": "a", "title": "a", "brief": "a"}, {"id": "a", "title": "b", "brief": "b"}], "two items"),
    ([{"brief": ""}], "title"), ([], "list"),
])
async def test_an_own_list_is_refused_by_name_not_repaired(client, no_planner, items, why):
    with pytest.raises(ValueError, match=why):
        await plan_mod.plan_from_items(SLUG, items)
    assert plan_mod.load(SLUG) is None


async def test_a_plan_that_is_too_big_is_refused_not_cut(client, monkeypatch):
    monkeypatch.setattr(settings, "plan_max_items", 30)
    many = [{"title": f"t{i}", "brief": "b"} for i in range(31)]
    with pytest.raises(ValueError, match="at most 30"):
        await plan_mod.plan_from_items(SLUG, many)
    r = await client.put(f"/api/projects/{SLUG}/plan", json={"items": many})
    assert r.status_code == 400 and "at most 30" in r.text
    r = await client.put(f"/api/projects/{SLUG}/plan", json={"items": many[:30]})
    assert len(r.json()["plan"]["items"]) == 30
    r = await client.post(f"/api/projects/{SLUG}/plan/items", json={"title": "one more"})
    assert r.status_code == 400
    assert (await plan_mod.fix(SLUG, action="add", title="x", brief="y", run=False)).startswith(
        "error: a plan holds at most 30")


# --- many at once ------------------------------------------------------------------

def test_the_default_concurrency_follows_the_host(monkeypatch):
    """One number for how many agents this server runs: agentslots.limit()."""
    f = plan_mod.default_concurrency
    monkeypatch.setattr(agentslots, "auto_limit", lambda: 7)
    assert f() == 7 and plan_mod.empty_plan()["max_concurrent"] == 7
    monkeypatch.setattr(settings, "agents_max_working", 12)
    assert f() == 12
    monkeypatch.setattr(settings, "plan_max_concurrent", 5)
    assert f() == 5


async def test_fifty_items_finish_many_at_once(client, monkeypatch):
    n, live, most, together = 50, 0, 0, asyncio.Event()
    await _put(client, [{"title": f"t{i}", "brief": "b",
                         "depends_on": [f"i{i}"] if i % 5 == 4 else []} for i in range(n)],
               max_concurrent=20)

    async def item(cid, attempt, text):
        nonlocal live, most
        live += 1
        most = max(most, live)
        if live >= 12:                      # nobody leaves before twelve are in at once
            together.set()
        await asyncio.wait_for(together.wait(), 10)
        live -= 1
        await _report(cid, "done", "ok")
        return "ok"

    p = await _run(client, monkeypatch, {f"i{i + 1}": item for i in range(n)})
    assert p["status"] == "done" and all(it["status"] == "done" for it in p["items"])
    assert 12 <= most <= 20
    text = await plan_mod.status(SLUG)
    assert "Done (50)" in text and len(text) < 6_000


async def test_the_runaway_guard_pauses_and_fails_nothing(client, monkeypatch):
    monkeypatch.setattr(settings, "plan_max_spawns", 3)
    await _put(client, [{"title": f"t{i}", "brief": "b"} for i in range(5)], max_concurrent=2)

    async def ok(cid, attempt, text):
        await _report(cid, "done", "ok")
        return "ok"

    script = {f"i{i + 1}": ok for i in range(5)}
    p = await _run(client, monkeypatch, script)
    assert p["status"] == "paused" and "started 3 agents" in p["paused_reason"]
    assert sorted(it["status"] for it in p["items"]) == ["done"] * 3 + ["todo"] * 2
    p = await _run(client, monkeypatch, script)
    assert p["status"] == "done"


# --- steering ------------------------------------------------------------------------

def _hanging(log, then=None):
    """i1 hangs on its first attempt until it is stopped; every other call is `then`."""
    async def turn(cid, system_prompt, history, **kw):
        text = history[0]["content"]
        log.append(text)
        try:
            if "[item i1]" in text and sum("[item i1]" in t for t in log) == 1:
                yield {"type": "tool", "id": "c1", "name": "run_code",
                       "args": {"command": "make world"}}
                await asyncio.Event().wait()
            await _report(cid, "done", "ok")
            yield {"type": "final", "content": "ok"}
        except asyncio.CancelledError:
            log.append("stopped")
            raise
    return turn


async def _start(client, monkeypatch, log):
    monkeypatch.setattr(agents_run, "run_agent_turn", _hanging(log))
    monkeypatch.setattr(plan_mod, "complete_text", lambda *a, **k: _const("R"))
    r = await client.post(f"/api/projects/{SLUG}/plan/run", json={})
    assert r.status_code == 200
    await _until(lambda: log and (plan_mod._live_record(
        _by_id(plan_mod.load(SLUG))["i1"]) or {}).get("in_flight"))


async def test_what_a_running_item_does_now_is_shown_and_it_can_be_cancelled(client, monkeypatch):
    await _put(client, [{"title": "a", "brief": "a"},
                        {"title": "b", "brief": "b", "depends_on": ["i1"]}])
    log: list[str] = []
    await _start(client, monkeypatch, log)
    assert "now: run_code make world (for 0 s)" in await plan_mod.status(SLUG)
    detail = await plan_mod.status(SLUG, item="i1")
    assert "now: run_code make world" in detail and "last calls: run_code make world" in detail
    assert "stop it with cancel" in await plan_mod.fix(SLUG, action="skip", item="i1")
    out = await plan_mod.fix(SLUG, action="cancel", item="i1", guidance="not needed after all")
    assert "i1 cancelled" in out and "i2 will run without its work" in out
    await _wait_run()
    p = plan_mod.load(SLUG)
    assert [it["status"] for it in p["items"]] == ["skipped", "done"]
    assert "stopped" in log and p["items"][0]["last_error"] == "not needed after all"


async def test_a_running_item_can_be_started_again_with_another_agent(
        client, monkeypatch, tmp_env):
    (tmp_env / "agents" / "smith").mkdir(parents=True)
    (tmp_env / "agents" / "smith" / "AGENT.md").write_text("---\nname: smith\n---\nx\n")
    await _put(client, [{"title": "a", "brief": "a"}])
    log: list[str] = []
    await _start(client, monkeypatch, log)
    bad = await plan_mod.fix(SLUG, action="retry", item="i1", guidance="g", assignee="ghost")
    assert "ghost" in bad and _status("i1") == "running"
    bad = await plan_mod.fix(SLUG, action="edit", item="i1", model="nobody/none")
    assert bad.startswith("error") and "stopped" not in log
    out = await plan_mod.fix(SLUG, action="retry", item="i1", guidance="use the cache",
                             assignee="smith", check="")
    assert "running agent is stopped first" in out
    await _wait_run()
    it = _by_id(plan_mod.load(SLUG))["i1"]
    assert it["status"] == "done" and it["assignee"] == "smith"
    assert log[1] == "stopped" and "use the cache" in log[2]


async def test_an_agent_the_operator_stopped_is_not_started_again(client, monkeypatch):
    await _put(client, [{"title": "a", "brief": "a"}], attempts_max=3)
    log: list[str] = []

    async def turn(cid, system_prompt, history, **kw):
        log.append("start")
        raise asyncio.CancelledError
        yield
    p = await _run(client, monkeypatch, {}, turn=turn)
    assert log == ["start"] and p["status"] == "failed"
    assert _by_id(p)["i1"]["last_error"] == "its agent was stopped"


async def test_waiting_for_a_problem_or_for_the_end(client, monkeypatch):
    monkeypatch.setattr(plan_mod, "STATUS_POLL_SECONDS", 0.01)
    await _put(client, [{"title": f"t{i}", "brief": "b"} for i in range(4)],
               attempts_max=1, max_concurrent=1)
    gate = asyncio.Event()

    async def ok(cid, attempt, text):
        await _report(cid, "done", "ok")
        return "ok"

    async def bad(cid, attempt, text):
        await _report(cid, "failed", "broke")
        return "ok"

    async def last(cid, attempt, text):
        await gate.wait()
        await _report(cid, "done", "ok")
        return "ok"

    monkeypatch.setattr(agents_run, "run_agent_turn",
                        _scripted({"i1": ok, "i2": ok, "i3": bad, "i4": last}, {}))
    monkeypatch.setattr(plan_mod, "complete_text", lambda *a, **k: _const("R"))
    await client.post(f"/api/projects/{SLUG}/plan/run", json={})
    text = await plan_mod.status(SLUG, wait_seconds=20, until="problem")
    assert "New trouble: i3." in text
    settled = asyncio.create_task(plan_mod.status(SLUG, wait_seconds=20, until="settled"))
    one = asyncio.create_task(plan_mod.status(SLUG, wait_seconds=20, item="i4"))
    await asyncio.sleep(0.1)
    assert not settled.done() and not one.done()
    gate.set()
    assert "The run finished." in await settled
    assert "i4 [done]" in await one
    assert (await plan_mod.status(SLUG, until="never")).startswith("error")


# --- the server went away ---------------------------------------------------------------

async def _head(parent=None) -> int:
    db = await get_db()
    try:
        return await open_conversation(db, project=SLUG, title="[head] p", kind="head",
                                       job_id="j", parent=parent)
    finally:
        await db.close()


async def test_a_plan_cut_off_by_a_restart_waits_and_one_step_resumes_it(client, monkeypatch):
    await _put(client, [{"title": "a", "brief": "a"}, {"title": "b", "brief": "b"}],
               attempts_max=1)
    root = await _head()
    async with plan_mod.edit(SLUG) as p:
        p["status"], p["root_id"] = "running", root
        p["items"][0].update(status="running", attempts=1, report={
            "status": "done", "summary": "all of it", "at": "x"})
        p["items"][1]["status"] = "done"
    started = []
    monkeypatch.setattr(plan_mod, "run_plan", lambda *a, **k: started.append(1))
    await orchestrator.settle_lost_heads()
    assert await plan_mod.mark_interrupted() == [SLUG]
    assert await plan_mod.mark_interrupted() == [], "once"
    p = plan_mod.load(SLUG)
    assert started == [] and not plan_mod.is_running(SLUG)
    assert p["status"] == "failed" and p["interrupted"] == orchestrator.LOST
    assert (p["items"][0]["status"], p["items"][0]["attempts"]) == ("todo", 0)
    db = await get_db()
    try:
        async with db.execute("SELECT rollup FROM conversations WHERE id = ?", (root,)) as cur:
            rollup = (await cur.fetchone())["rollup"]
        async with db.execute("SELECT kind, summary FROM security_events") as cur:
            [bell] = [dict(r) for r in await cur.fetchall()]
        from backend import agenttree
        needs = await agenttree.collect_needs(db, await agenttree.Plans.load(db))
    finally:
        await db.close()
    assert rollup.startswith(f"error: {orchestrator.LOST}") and "Resume" in rollup
    assert bell["kind"] == "plan_interrupted" and "Resume" in bell["summary"]
    assert orchestrator.LOST in needs[root] and "Resume" in needs[root]
    run = (await client.get(f"/api/chat/{root}/result")).json()
    assert run["status"] == "failed" and run["error"].startswith(orchestrator.LOST)
    assert "Resume" in run["needs"]
    from backend import sidebar_api
    assert sidebar_api._blocked_items(SLUG) == 1
    assert "plan_fix resume" in await plan_mod.status(SLUG)


async def test_resume_goes_on_with_an_interrupted_plan(client, monkeypatch):
    await _put(client, [{"title": "a", "brief": "a"}], attempts_max=1)
    async with plan_mod.edit(SLUG) as p:
        p["status"] = "running"
        p["items"][0].update(status="running", attempts=1)
    await plan_mod.mark_interrupted()
    seen: dict = {}

    async def a(cid, attempt, text):
        assert "interrupted by a restart" in text
        await _report(cid, "done", "ok")
        return "ok"
    monkeypatch.setattr(agents_run, "run_agent_turn", _scripted({"i1": a}, seen))
    monkeypatch.setattr(plan_mod, "complete_text", lambda *a, **k: _const("R"))
    out = await plan_mod.fix(SLUG, action="resume")
    assert out.startswith("resuming") and "Relaunched" in out
    await _wait_run()
    p = plan_mod.load(SLUG)
    assert p["status"] == "done" and p["interrupted"] is None
    assert p["items"][0]["attempts"] == 1


async def test_only_the_operator_resumes_a_paused_plan(client):
    await _put(client, [{"title": "a", "brief": "a"}])
    async with plan_mod.edit(SLUG) as p:
        p["status"], p["paused_reason"] = "paused", "token checkpoint"
    out = await plan_mod.fix(SLUG, action="resume")
    assert "only the operator can resume it" in out and not plan_mod.is_running(SLUG)


async def test_a_stop_keeps_what_was_done_and_costs_no_attempt(client, monkeypatch):
    await _put(client, [{"title": "a", "brief": "a"}, {"title": "b", "brief": "b"}],
               attempts_max=1)
    said = asyncio.Event()

    async def reported(cid, attempt, text):
        await _report(cid, "done", "finished it")
        said.set()
        await asyncio.Event().wait()

    async def midway(cid, attempt, text):
        await asyncio.Event().wait()
    monkeypatch.setattr(agents_run, "run_agent_turn",
                        _scripted({"i1": reported, "i2": midway}, {}))
    await client.post(f"/api/projects/{SLUG}/plan/run", json={})
    await said.wait()
    await _until(lambda: _by_id(plan_mod.load(SLUG))["i2"]["conversation_id"])
    await client.post(f"/api/projects/{SLUG}/plan/stop")
    await _wait_run()
    i1, i2 = plan_mod.load(SLUG)["items"]
    assert i1["status"] == "done" and i1["result_summary"] == "finished it"
    assert (i2["status"], i2["attempts"]) == ("todo", 0)


@pytest.mark.parametrize("tree", [False, True])
async def test_stopping_the_chat_says_its_plan_runs_on(client, monkeypatch, tree):
    from backend import chat
    from tests.test_background_chat import _start_blocked_turn
    await _put(client, [{"title": "a", "brief": "a"}])
    log: list[str] = []
    await _start(client, monkeypatch, log)
    head = plan_mod.load(SLUG)["root_id"]
    post, cid, _ = await _start_blocked_turn(client, monkeypatch, "never")
    db = await get_db()
    try:
        await db.execute("UPDATE conversations SET parent_conversation_id = ? WHERE id = ?",
                         (cid, head))
        await db.commit()
    finally:
        await db.close()
    out = (await client.post(f"/api/chat/{cid}/stop", json={"tree": tree})).json()
    assert out == {"stopped": True, "still_running": [] if tree else [head]}
    said = (await asyncio.wait_for(post, 5)).text
    assert ("is still running" in said and "press Stop on the Plan panel" in said) != tree
    # it is said to who watches; the transcript keeps the bare marker
    kept = (await client.get(f"/api/conversations/{cid}/messages")).json()["messages"][-1]
    assert kept["content"] == chat.INTERRUPTED_MARKER
    if not tree:
        assert plan_mod.is_running(SLUG) and plan_mod.stop_run(SLUG)
    await _until(lambda: not plan_mod.is_running(SLUG))


# --- the tools --------------------------------------------------------------------------

def _tool(name):
    spec = importlib.util.spec_from_file_location(
        f"t_{name}", Path(__file__).resolve().parents[1] / "tools" / name / "handler.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.run


async def test_the_tools_take_the_new_arguments(client, monkeypatch, no_planner):
    from backend import runtime
    token = runtime.active_project.set(SLUG)
    try:
        run = _tool("orchestrate")
        out = await run(items=[{"title": "a", "brief": "Write a.py", "check": "true"}],
                        review=True, run=False, isolation="shared", title="t", concurrency=2)
        assert "2 items, up to 2 at once" in out and "Not started" in out
        assert "itself" in await run(items=[{"title": "a", "brief": "b"}],
                                     models=[{"task": "a", "model": "x/y"}])
        fix = _tool("plan_fix")
        assert "edited" in await fix(action="edit", item="i1", check="make test", run=False)
        assert _by_id(plan_mod.load(SLUG))["i1"]["check"] == "make test"
        status = _tool("plan_status")
        assert "make test" in await status(item="i1", until="settled")
    finally:
        runtime.active_project.reset(token)
    assert json.dumps(plan_mod.public(plan_mod.load(SLUG), SLUG))
