"""The deploy_agents funnel (backend/orchestrator.py): what a worker is told, what
the lead hears back, and how the job behaves when a part of it fails.

Each test here failed before the fix it names:

* a stray line of the planner's answer ("Here is the breakdown:") became a worker;
* a worker's brief was its one-line title;
* a rollup read only the first 6,000 characters, so late findings were lost;
* a failed worker was an anonymous "error: ..." line in the lead's source, was
  never tried again, and a job where every worker failed still wrote a summary;
* every worker of a job ran at once;
* workers got tools the project's autonomy setting withholds.
"""
import asyncio
import contextlib
import json

import pytest

from backend import agents_run, bus, orchestrator, schedules
from backend.agent.budget import BudgetExceeded
from backend.agent.model import ModelError
from backend.config import settings
from backend.db import get_db, init_db
from backend.vm.guest_turn import GuestLoopError, GuestStreamError, WorkspaceError

PLAN = [{"kind": "subagent", "title": "audit the api", "goal": "List every route without auth",
         "context": "FastAPI, routers live in backend/", "files": ["backend/main.py"],
         "return": "one line per route", "check": "grep require_user"},
        {"kind": "subagent", "title": "audit the cli", "goal": "List every command"}]


async def _sql(sql, args=()):
    db = await get_db()
    try:
        async with db.execute(sql, args) as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        await db.commit()
        return rows
    finally:
        await db.close()


async def _project(slug="demo", autonomy=None):
    root = settings.projects_dir / slug
    root.mkdir(parents=True, exist_ok=True)
    await _sql("INSERT INTO projects (slug, name, path, autonomy) VALUES (?, ?, ?, ?)",
               (slug, slug, str(root), autonomy))
    return root


@pytest.fixture
async def env(tmp_env, monkeypatch):
    await init_db()

    @contextlib.asynccontextmanager
    async def no_workspace(project, *, top_level):
        yield
    monkeypatch.setattr(orchestrator, "job_workspace", no_workspace)
    monkeypatch.setattr(orchestrator, "RETRY_WAIT_S", 0)
    return monkeypatch


def _model(monkeypatch, *answers):
    """Script orchestrator.complete_text; returns the (system, user) calls."""
    calls, left = [], list(answers)

    async def fake(system, user, *a, **kw):
        calls.append((system, user))
        out = left.pop(0) if left else "a summary"
        if isinstance(out, BaseException):
            raise out
        return out
    monkeypatch.setattr(orchestrator, "complete_text", fake)
    return calls


def _turns(monkeypatch, behave):
    """Fake worker loops: `behave(title, n)` answers the nth turn of the worker
    whose brief starts with `title`, with text or an exception to raise."""
    seen: list[dict] = []

    async def turn(cid, sysp, history, *, tools=None, **kw):
        text = history[0]["content"]
        title = text.splitlines()[0]
        seen.append({"cid": cid, "title": title, "text": text, "system": sysp,
                     "tools": {t["function"]["name"] for t in tools or []}, "kw": kw})
        n = sum(1 for s in seen if s["title"] == title)
        out = behave(title, n)
        if asyncio.iscoroutine(out):
            out = await out
        if isinstance(out, BaseException):
            raise out
        yield {"type": "final", "content": out}
    monkeypatch.setattr(orchestrator, "run_agent_turn", turn)
    return seen


def _split(monkeypatch, *titles):
    """The head splits into these workers, whatever the planner would say."""
    async def plan(brief, kind, **kw):
        return [{"kind": "subagent", "title": t} for t in titles]
    monkeypatch.setattr(orchestrator, "_decompose", plan)


# --- splitting the work ------------------------------------------------------------

async def test_stray_lines_never_become_workers(monkeypatch):
    calls = _model(monkeypatch,
                   "Here is the breakdown:\nSome first thoughts\nMore of them",
                   json.dumps(PLAN))
    got = await orchestrator._decompose("audit it", "head")
    assert [p["title"] for p in got] == ["audit the api", "audit the cli"]
    assert len(calls) == 2                               # asked once to correct it
    assert "Here is the breakdown:" in calls[1][1]       # and shown what was wrong
    assert "audit it" in calls[1][1]


async def test_prose_or_a_fence_around_a_good_answer_is_read_the_first_time(monkeypatch):
    calls = _model(monkeypatch, "Here is the breakdown [as asked]:\n```json\n"
                   + json.dumps(PLAN) + "\n```\nGood luck!")
    got = await orchestrator._decompose("audit it", "head")
    assert [p["title"] for p in got] == ["audit the api", "audit the cli"]
    assert len(calls) == 1


async def test_direct_means_no_workers_even_with_a_reason_after_it(monkeypatch):
    for text in ("DIRECT", "direct.", "**DIRECT**", "DIRECT\nThis is one small edit.", "[]"):
        calls = _model(monkeypatch, text)
        assert await orchestrator._decompose("fix a typo", "head") == []
        assert len(calls) == 1


async def test_an_answer_malformed_twice_falls_back(monkeypatch):
    calls = _model(monkeypatch, "I would split this in two.", "Sure, two parts then.")
    assert await orchestrator._decompose("audit it", "head") == []      # the node does it itself
    assert len(calls) == 2
    # marked lines are still understood, and only those
    _model(monkeypatch, "hm", "Here you go:\n1. SUBAGENT: audit the api\n- LEADER: audit the cli\nBye")
    got = await orchestrator._decompose("audit it", "head")
    assert [(p["kind"], p["title"]) for p in got] == [
        ("subagent", "audit the api"), ("leader", "audit the cli")]


async def test_a_leader_never_gets_leaders_under_it(monkeypatch):
    _model(monkeypatch, json.dumps([{"kind": "leader", "title": "a"},
                                    {"kind": "subagent", "title": "b"}]))
    got = await orchestrator._decompose("x", "leader")
    assert [p["kind"] for p in got] == ["subagent", "subagent"]


# --- the brief ----------------------------------------------------------------------

async def test_a_workers_brief_has_goal_context_files_return_and_check(env):
    _model(env, json.dumps(PLAN))
    seen = _turns(env, lambda t, n: f"did {t}")
    await orchestrator.run_job("job-1", "audit the whole thing", "")
    api = next(s for s in seen if s["title"] == "audit the api")
    for part in ("List every route without auth", "FastAPI, routers live in backend/",
                 "backend/main.py", "one line per route", "grep require_user"):
        assert part in api["text"], part
    assert "audit the whole thing" in api["system"]       # and what the job as a whole is


async def test_a_brief_stays_within_its_size_limit(env):
    big = {"kind": "subagent", "title": "t" * 400, "goal": "g" * 9000, "context": "c" * 90_000,
           "files": [f"src/{i}/" + "f" * 90 for i in range(900)], "return": "r" * 9000,
           "check": "k" * 9000 + "THE-END"}
    _model(env, json.dumps([big, PLAN[1]]))
    seen = _turns(env, lambda t, n: "ok")
    await orchestrator.run_job("job-2", "x" * 200_000, "")
    text = next(s["text"] for s in seen if s["text"].startswith("t"))
    assert len(text) <= orchestrator.BRIEF_CHARS
    for head in ("# Goal", "# Context", "# Files", "# What to return", "# How to check it"):
        assert head in text                               # no part pushed out by another
    assert "THE-END" in text                              # head and tail, not only the head
    sysp = next(s["system"] for s in seen if s["text"].startswith("t"))
    assert len(sysp) < orchestrator.LEAD_CONTEXT_CHARS + 2_000


async def test_the_planner_sees_the_projects_files(env):
    root = await _project()
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.py").write_text("x")
    (root / "runs" / "old").mkdir(parents=True)
    (root / "runs" / "old" / "1-head.md").write_text("x")
    calls = _model(env, "DIRECT")
    _turns(env, lambda t, n: "ok")

    async def ctx(*a, **kw):
        return "ctx"
    env.setattr(orchestrator, "assemble_system_prompt", ctx)
    await orchestrator.run_job("job-3", "tidy up", "demo")
    assert "src/main.py" in calls[0][1] and "runs/old" not in calls[0][1]


# --- the rollup ---------------------------------------------------------------------

async def test_a_late_finding_reaches_the_summary(monkeypatch):
    calls = _model(monkeypatch, "sum")
    out = "start\n" + "filler line\n" * 4000 + "THE BUG IS IN auth.py:41"
    assert await orchestrator._rollup("find the bug", out) == "sum"
    src = calls[0][1]
    assert "THE BUG IS IN auth.py:41" in src and "start" in src
    assert "characters cut" in src and len(src) < orchestrator.ROLLUP_SOURCE_CHARS + 1000


async def test_a_small_output_is_its_own_rollup_and_costs_no_call(monkeypatch):
    calls = _model(monkeypatch)
    assert await orchestrator._rollup("x", "Fixed it in a.py:3.\n") == "Fixed it in a.py:3."
    assert calls == []


async def test_a_summary_that_fails_does_not_lose_the_work(monkeypatch):
    _model(monkeypatch, BudgetExceeded("token budget spent"))
    out = "RESULT FIRST\n" + "x " * 5000 + "LAST LINE"
    got = await orchestrator._rollup("x", out)
    assert "RESULT FIRST" in got and "LAST LINE" in got and len(got) < 6_000


async def test_every_childs_findings_reach_the_lead_not_only_the_first_ones(env):
    six = [{"kind": "subagent", "title": f"part {i}"} for i in range(6)]
    calls = _model(env, json.dumps(six), *["S" * 4000 + f" finding {i}" for i in range(6)])
    _turns(env, lambda t, n: f"{t}: " + "words " * 2000)
    await orchestrator.run_job("job-4", "do it", "")
    head = calls[-1][1]
    for i in range(6):
        assert f"part {i}" in head and f"finding {i}" in head


async def test_the_full_report_is_kept_beside_the_summary(env):
    await _project()
    _model(env, json.dumps(PLAN), "sum a", "sum b", "sum head")
    _turns(env, lambda t, n: t + "\n" + "detail " * 1000 + f"end of {t}")
    await orchestrator.run_job("job-5", "do it", "demo")
    texts = [p.read_text() for p in (settings.projects_dir / "demo/runs/job-5").glob("*-subagent.md")]
    assert len(texts) == 2
    assert any("sum" in t.splitlines()[0] and "end of audit the api" in t for t in texts)


# --- failure ------------------------------------------------------------------------

async def test_a_transient_failure_is_tried_once_more(env):
    _model(env)
    _split(env, "audit the api", "audit the cli")
    seen = _turns(env, lambda t, n: GuestLoopError("ModelError: ModelError: model API 429: slow down")
                  if t == "audit the api" and n == 1 else f"did {t}")
    out = await orchestrator.run_job("job-6", "audit it", "")
    assert [s["title"] for s in seen].count("audit the api") == 2
    again = [s for s in seen if s["title"] == "audit the api"][1]
    assert "already done" in again["text"] and "429" in again["text"]
    assert out["status"] == "done" and out["failed"] == []


async def test_a_second_transient_failure_and_a_real_one_are_not_retried_again(env):
    _model(env)
    _split(env, "audit the api", "audit the cli")
    seen = _turns(env, lambda t, n: GuestLoopError("ModelError: model API 503: down")
                  if t == "audit the api" else ValueError("bad thing"))
    out = await orchestrator.run_job("job-7", "audit it", "")
    titles = [s["title"] for s in seen]
    assert titles.count("audit the api") == 2 and titles.count("audit the cli") == 1
    assert out["status"] == "failed"


def test_what_counts_as_transient():
    yes = (ModelError("x", status=429), ModelError("x", status=529), ModelError("x", retryable=True),
           GuestLoopError("ModelError: ModelError: anthropic API 529: overloaded"),
           GuestLoopError("ModelError: model stream ended before the reply was complete"),
           GuestLoopError("ModelError: ReadError: "),
           GuestLoopError("ModelError: the model gateway closed the connection before the reply"),
           # the box that comes back gets the project's files again before anyone
           # works in it (test_lost_guest_retry)
           GuestStreamError("guest closed the connection mid-turn"))
    no = (ModelError("x", status=400), ModelError("no key"), BudgetExceeded("spent"),
          GuestLoopError("ModelError: model API 400: 429 tokens over the limit"),
          GuestLoopError("KeyError: 'x'"), ValueError("rate limit"),
          # files that do not fit in the box will not fit the second time
          WorkspaceError("could not be put in its box: the guest closed the connection"))
    assert [e for e in yes if not orchestrator.transient(e)] == []
    assert [e for e in no if orchestrator.transient(e)] == []


async def test_the_rollup_names_what_failed_and_why(env):
    calls = _model(env, "worker summary " * 100, "all good, everything was audited")
    _split(env, "audit the api", "audit the cli")
    _turns(env, lambda t, n: RuntimeError("no such module") if t == "audit the cli"
           else "words " * 1000)
    q = bus.subscribe("job-8")
    out = await orchestrator.run_job("job-8", "audit it", "")
    bus.unsubscribe("job-8", q)
    assert out["status"] == "done"
    assert out["failed"] == [{"title": "audit the cli", "reason": "no such module"}]
    assert "audit the cli: no such module" in out["rollup"]       # said by us, not left to the model
    head_source = calls[-1][1]
    assert "audit the cli" in head_source and "FAILED" in head_source
    head = await _sql("SELECT rollup FROM conversations WHERE job_id = 'job-8' AND kind = 'head'")
    assert head[0]["rollup"] == out["rollup"]
    child = await _sql("SELECT rollup FROM conversations WHERE job_id = 'job-8' "
                       "AND kind = 'subagent' AND summary LIKE '%cli%'")
    assert child[0]["rollup"] == "error: no such module"
    evs = []
    while not q.empty():
        evs.append(q.get_nowait())
    assert next(e for e in evs if e["type"] == "job_final")["status"] == "done"


async def test_a_job_whose_every_worker_failed_is_failed_and_asks_no_model(env):
    calls = _model(env)
    _split(env, "audit the api", "audit the cli")
    _turns(env, lambda t, n: RuntimeError(f"broke on {t}"))
    out = await orchestrator.run_job("job-9", "audit it", "")
    assert out["status"] == "failed" and out["rollup"].startswith("error: ")
    assert "audit the api: broke on audit the api" in out["rollup"]
    assert "audit the cli: broke on audit the cli" in out["rollup"]
    assert calls == []                                    # no summary of nothing


async def test_a_worker_with_an_empty_answer_failed(env):
    _model(env)
    _split(env, "audit the api", "audit the cli")
    _turns(env, lambda t, n: "  " if t == "audit the cli" else "found 3")
    out = await orchestrator.run_job("job-10", "audit it", "")
    assert [f["title"] for f in out["failed"]] == ["audit the cli"]
    assert "without an answer" in out["rollup"]


async def test_parts_over_the_limit_are_named_not_dropped(env):
    many = json.dumps([{"kind": "subagent", "title": f"part {i}"} for i in range(8)])
    calls = _model(env, many, many)
    seen = _turns(env, lambda t, n: "ok")
    out = await orchestrator.run_job("job-11", "do it", "")
    assert len(calls) >= 2 and str(orchestrator.MAX_FANOUT) in calls[1][1]    # asked to merge them
    assert len(seen) == orchestrator.MAX_FANOUT
    assert "part 6: not started" in out["rollup"] and "part 7: not started" in out["rollup"]


async def test_the_node_budget_running_out_never_leaves_an_empty_node(env):
    """Two leaders planned at once can both pass the budget check and find it
    spent when they spawn: the one left with no worker does the work itself."""
    _model(env, json.dumps(PLAN))
    seen = _turns(env, lambda t, n: "did it myself")

    async def ctx(*a, **kw):
        return "ctx"
    env.setattr(orchestrator, "assemble_system_prompt", ctx)

    class Spent(orchestrator._Budget):
        def remaining(self):
            return 1
    cid = (await _sql("INSERT INTO conversations (summary, kind, job_id) "
                      "VALUES ('l', 'leader', 'j') RETURNING id"))[0]["id"]
    r = await orchestrator.run_node(job_id="j", cid=cid, kind="leader", brief="lead it",
                                    project="", depth=1, budget=Spent(0), leaf_tools=[])
    assert r["output"] == "did it myself" and len(seen) == 1


# --- the server-wide limit ------------------------------------------------------------

async def test_no_more_agents_work_at_once_than_the_limit_across_jobs(env):
    env.setattr(settings, "agents_max_working", 2)
    now = {"n": 0, "max": 0}

    async def work():
        now["n"] += 1
        now["max"] = max(now["max"], now["n"])
        await asyncio.sleep(0.02)
        now["n"] -= 1
        return "ok"
    _model(env)
    _split(env, *[f"p{i}" for i in range(5)])
    seen = _turns(env, lambda t, n: work())
    await asyncio.wait_for(asyncio.gather(
        orchestrator.run_job("job-a", "x", ""), orchestrator.run_job("job-b", "y", "")), 20)
    assert len(seen) == 10 and now["max"] == 2


async def test_leaders_do_not_hold_a_place_while_their_workers_wait(env):
    env.setattr(settings, "agents_max_working", 1)

    async def fake(system, user, *a, **kw):
        if "head planner" in system:
            return json.dumps([{"kind": "leader", "title": f"lead {i}"} for i in range(3)])
        if "leader planner" in system:
            return json.dumps([{"kind": "subagent", "title": "a"}, {"kind": "subagent", "title": "b"}])
        return "s"
    env.setattr(orchestrator, "complete_text", fake)
    seen = _turns(env, lambda t, n: "ok")
    out = await asyncio.wait_for(orchestrator.run_job("job-c", "x", ""), 20)
    assert len(seen) == 6 and out["status"] == "done"


# --- the autonomy setting --------------------------------------------------------------

RESTRICTED = {"stage": {"run_code", "research", "git_commit_request", "git_push_request"},
              "read_only": {"write_file", "edit_file", "run_code", "git_commit_request"},
              "gated": {"git_commit_request", "git_push_request", "git_remote_request", "publish"}}


@pytest.mark.parametrize("level", sorted(RESTRICTED))
async def test_workers_get_only_what_the_projects_autonomy_allows(env, level):
    await _project(autonomy=level)
    from backend.agent.tools.registry import openai_tool_specs
    # whatever a caller hands in: nothing, or the whole registry
    for i, given in enumerate((None, openai_tool_specs())):
        _model(env)
        _split(env, "audit the api", "audit the cli")
        seen = _turns(env, lambda t, n: "ok")
        await orchestrator.run_job(f"job-{level}-{i}", "do it", "demo", leaf_tools=given)
        assert len(seen) == 2
        for s in seen:
            assert "read_file" in s["tools"]
            assert not s["tools"] & RESTRICTED[level]
            assert not s["tools"] & orchestrator.NON_DELEGABLE


async def test_a_scheduled_run_gets_only_what_the_projects_autonomy_allows(env):
    await _project(autonomy="read_only")
    got = {}

    async def turn(cid, sysp, history, *, tools=None, **kw):
        got["tools"] = None if tools is None else {t["function"]["name"] for t in tools}
        yield {"type": "final", "content": "ok"}
    env.setattr(schedules, "run_agent_turn", turn)

    async def ctx(*a, **kw):
        return "ctx"
    env.setattr(schedules, "assemble_system_prompt", ctx)
    await schedules._run_jarvis_headless("tidy", "demo")
    assert got["tools"] is not None                     # None is the whole registry
    assert "read_file" in got["tools"]
    assert not got["tools"] & {"write_file", "run_code", "spawn_agent", "git_commit_request"}
    # with no project there is no setting to apply
    await schedules._run_jarvis_headless("tidy", None)
    assert got["tools"] is None or "write_file" in got["tools"]


async def test_spawned_and_interactive_agents_keep_applying_it(env):
    await _project(autonomy="read_only")
    got = []

    async def turn(cid, sysp, history, *, tools=None, **kw):
        got.append({t["function"]["name"] for t in tools})
        yield {"type": "final", "content": "ok"}
    env.setattr(agents_run, "run_agent_turn", turn)
    await agents_run.run_temp_agent_headless("You are x.", "do y", active="demo")
    cid = (await _sql("INSERT INTO conversations (summary, kind) VALUES ('a', 'agent') "
                      "RETURNING id"))[0]["id"]
    await agents_run._run_interactive(cid, {"name": "x", "prompt": "p"}, "do y", "demo")
    assert len(got) == 2
    for tools in got:
        assert "read_file" in tools and not tools & {"write_file", "spawn_agent", "run_code"}
