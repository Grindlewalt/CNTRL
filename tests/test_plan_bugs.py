"""Bugs that stopped a plan with many items from finishing or lost work on the way:
a rate limit burned attempts, a message reached another project's item, a retry
missed new groundwork, accepted work never reached the pull request, retries used up
the spawn cap, and an attempt's replacement started before it had let go.

Same offline harness as test_plan.py: an item's turn is a scripted stand-in for
`agents_run.run_agent_turn`. Branch tests write straight into the item's copy on the
host, where a real item's files land when its box hands them home."""
import asyncio
import base64
import contextlib
import io
import json
import tarfile

import pytest

from backend import agents_run, orchestrator, runtime, worktrees
from backend import plan as plan_mod
from backend.config import settings
from backend.db import get_db
from tests.test_plan import (SLUG, _by_id, _const, _put, _report, _scripted,  # noqa: F401
                             _wait_run, client)

# taken before any fixture replaces it (test_plan's `client` stubs it)
REAL_JOB_WORKSPACE = orchestrator.job_workspace


async def _run(client, monkeypatch, script, seen=None, turn=None):
    monkeypatch.setattr(agents_run, "run_agent_turn",
                        turn or _scripted(script, {} if seen is None else seen))
    monkeypatch.setattr(plan_mod, "complete_text", lambda *a, **k: _const("R"))
    r = await client.post(f"/api/projects/{SLUG}/plan/run", json={})
    assert r.status_code == 200, r.text
    await _wait_run()
    return plan_mod.load(SLUG)


async def _branches():
    async with plan_mod.edit(SLUG) as p:
        p["isolation"] = "branches"


def _copy() -> "worktrees.Path":
    """The running item's own copy on the host."""
    return worktrees.resolve(runtime.work_key.get()).dir


async def _git(*args) -> str:
    from backend import gitsafe
    _, out, _ = await gitsafe.git(settings.projects_dir / SLUG / ".git", *args, check=True)
    return out


async def _requests() -> list[dict]:
    db = await get_db()
    try:
        async with db.execute("SELECT * FROM git_requests ORDER BY id") as cur:
            return [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()


# --- 1: a rate limit is not a failed attempt ------------------------------------

@pytest.mark.parametrize("words", [
    "ModelError: model API 429: {\"error\": \"Too Many Requests\"}",
    "ModelError: anthropic API 529: overloaded",
])
async def test_a_rate_limit_spends_no_attempt_and_blocks_nothing(client, monkeypatch, words):
    from backend.vm.guest_turn import GuestLoopError
    monkeypatch.setattr(settings, "plan_rate_limit_wait_seconds", 0.05, raising=False)
    await _put(client, [{"title": "a", "brief": "a"},
                        {"title": "b", "brief": "b", "depends_on": ["i1"]}], attempts_max=1)
    seen: dict = {}

    async def limited(cid, attempt, text):
        if attempt < 3:
            raise GuestLoopError(words)
        await _report(cid, "done", "through")
        return "ok"

    async def ok(cid, attempt, text):
        await _report(cid, "done", "fine")
        return "ok"

    p = await _run(client, monkeypatch, {"i1": limited, "i2": ok}, seen)
    i1, i2 = _by_id(p)["i1"], _by_id(p)["i2"]
    assert i1["status"] == "done" and i1["attempts"] == 1, i1["last_error"]
    assert i2["status"] == "done" and p["status"] == "done"
    assert len(seen["i1"]) == 3


async def test_a_provider_that_never_answers_pauses_the_run_and_blames_no_item(
        client, monkeypatch):
    from backend.vm.guest_turn import GuestLoopError
    monkeypatch.setattr(settings, "plan_rate_limit_wait_seconds", 0.01)
    monkeypatch.setattr(settings, "plan_rate_limit_tries", 3)
    await _put(client, [{"title": "a", "brief": "a"}, {"title": "b", "brief": "b"},
                        {"title": "c", "brief": "c", "depends_on": ["i1"]}], attempts_max=1)

    async def limited(cid, attempt, text):
        raise GuestLoopError("ModelError: model API 429: slow down")

    p = await _run(client, monkeypatch, {"i1": limited, "i2": limited})
    assert p["status"] == "paused" and "did not answer 3 times" in p["paused_reason"]
    assert [(it["status"], it["attempts"]) for it in p["items"]] == [("todo", 0)] * 3


async def test_a_429_for_an_empty_account_pauses_at_once(client, monkeypatch):
    from backend.vm.guest_turn import GuestLoopError
    await _put(client, [{"title": "a", "brief": "a"}], attempts_max=1)
    seen: dict = {}

    async def broke(cid, attempt, text):
        raise GuestLoopError('ModelError: model API 429: {"code": "insufficient_quota"}')

    p = await _run(client, monkeypatch, {"i1": broke}, seen)
    assert p["status"] == "paused" and "out of credit" in p["paused_reason"]
    assert len(seen["i1"]) == 1 and _by_id(p)["i1"]["attempts"] == 0


@pytest.mark.parametrize("beat", [
    {"type": "retry", "kind": "busy", "attempt": 2, "wait_s": 20, "reason": "429 busy"},
    {"type": "queued", "reason": "queued: 24 agents working now"}])
async def test_waiting_for_the_provider_or_a_place_is_not_a_stall(client, monkeypatch, beat):
    monkeypatch.setattr(settings, "plan_stall_seconds", 0.2)
    monkeypatch.setattr(settings, "plan_tick_seconds", 0.02)
    await _put(client, [{"title": "a", "brief": "a"}], attempts_max=1)
    now = []

    async def turn(cid, system_prompt, history, **kw):
        for _ in range(12):                 # three windows long, never silent for one
            yield beat
            await asyncio.sleep(0.05)
        now.append(await plan_mod.status(SLUG))
        await _report(cid, "done", "ok")
        yield {"type": "final", "content": "ok"}

    p = await _run(client, monkeypatch, {}, turn=turn)
    it = _by_id(p)["i1"]
    assert it["status"] == "done" and it["stalls"] == 0
    assert "now: waiting" in now[0] and beat["reason"] in now[0]


# --- 2: item:<id> stays inside the sender's project ------------------------------

async def test_an_item_address_never_reaches_another_projects_item(client):
    plan_mod._live_items[901] = {"project": "beta", "item_id": "i2", "title": "theirs"}
    try:
        assert plan_mod.resolve_item(SLUG, "i2") is None
        assert plan_mod.resolve_item(None, "i2") is None
        assert plan_mod.resolve_item("beta", "i2") == 901
    finally:
        plan_mod._live_items.pop(901, None)


# --- 3: a retry gets the new groundwork and keeps its own work --------------------

async def test_a_retry_sees_groundwork_its_dependency_redid(client, monkeypatch):
    await _put(client, [{"title": "ground", "brief": "g"},
                        {"title": "house", "brief": "h", "depends_on": ["i1"]}], attempts_max=1)
    await _branches()
    saw: list[set] = []

    async def ground(cid, attempt, text):
        (_copy() / "ground.txt").write_text(f"v{attempt}\n")
        if attempt == 2:
            (_copy() / "pump.txt").write_text("new groundwork\n")
        await _report(cid, "done", f"ground v{attempt}")
        return "ok"

    async def house(cid, attempt, text):
        saw.append({f.name for f in _copy().iterdir() if f.is_file()})
        if attempt == 1:
            (_copy() / "wall.txt").write_text("half a wall\n")
            await _report(cid, "failed", "no pump")
            return "failed"
        assert (_copy() / "ground.txt").read_text() == "v2\n"
        assert (_copy() / "wall.txt").read_text() == "half a wall\n"
        await _report(cid, "done", "house")
        return "ok"

    script = {"i1": ground, "i2": house}
    seen: dict = {}
    p = await _run(client, monkeypatch, script, seen)
    assert _by_id(p)["i2"]["status"] == "failed"
    async with plan_mod.edit(SLUG) as p:
        it = plan_mod.index(p)["i1"]
        plan_mod.apply_item_edit(p, it, {"status": "todo"})
    out = await plan_mod.fix(SLUG, action="retry", item="i2", guidance="the pump comes")
    assert "error" not in out, out
    await _wait_run()
    p = plan_mod.load(SLUG)
    assert _by_id(p)["i2"]["status"] == "done", _by_id(p)["i2"]["last_error"]
    assert "pump.txt" in saw[-1] and "wall.txt" in saw[-1]


# --- 4: work accepted after the pull request was filed reaches it ----------------

async def test_accepted_work_reaches_the_pull_request_filed_before_it(client, monkeypatch):
    await _put(client, [{"title": "one", "brief": "o"}, {"title": "two", "brief": "t"}],
               attempts_max=1)
    await _branches()

    async def one(cid, attempt, text):
        (_copy() / "one.txt").write_text("1\n")
        await _report(cid, "done", "one")
        return "ok"

    async def two(cid, attempt, text):
        (_copy() / "two.txt").write_text("2\n")
        return "wrote it and forgot to report"

    p = await _run(client, monkeypatch, {"i1": one, "i2": two})
    assert _by_id(p)["i2"]["status"] == "failed"
    first = await _requests()
    assert [r["status"] for r in first] == ["pending"]

    out = await plan_mod.fix(SLUG, action="accept", item="i2", summary="two.txt is right")
    assert "accepted" in out, out
    if plan_mod.is_running(SLUG):
        await _wait_run()
    reqs = await _requests()
    live = [r for r in reqs if r["status"] == "pending"]
    assert len(live) == 1, "one request waits, the one that holds everything"
    names = await _git("ls-tree", "-r", "--name-only", live[0]["commit_sha"])
    assert "one.txt" in names and "two.txt" in names
    assert live[0]["id"] != first[0]["id"], "an approval must be of what the operator read"
    assert "replaced" in (reqs[0]["error"] or "")
    assert _by_id(plan_mod.load(SLUG))["i2"]["work"]["state"] == "merged"


# --- 5: the brief about a failed soft dependency is true --------------------------

async def test_the_brief_says_a_failed_dependencys_files_are_not_in_the_copy(client, monkeypatch):
    await _put(client, [{"title": "part", "brief": "p"},
                        {"title": "join", "brief": "j", "depends_on": ["i1"],
                         "soft_deps": ["i1"]}], attempts_max=1)
    await _branches()
    seen: dict = {}

    async def part(cid, attempt, text):
        (_copy() / "part.txt").write_text("half\n")
        await _report(cid, "failed", "half done")
        return "failed"

    async def join(cid, attempt, text):
        assert not (_copy() / "part.txt").exists()
        await _report(cid, "done", "joined")
        return "ok"

    p = await _run(client, monkeypatch, {"i1": part, "i2": join}, seen)
    assert _by_id(p)["i2"]["status"] == "done"
    brief = seen["i2"][0]
    assert "check the files it wrote" not in brief
    assert "not in your copy" in brief


# --- 6: retries do not use up the room of items that never ran --------------------

async def test_retries_do_not_cost_ready_items_their_run(client, monkeypatch):
    n = 14                                          # 28 agents for 14 items
    await _put(client, [{"title": f"t{i}", "brief": "b"} for i in range(n)],
               attempts_max=2, max_concurrent=6)

    async def second_time(cid, attempt, text):
        await _report(cid, "failed" if attempt == 1 else "done", "x")
        return "ok"

    p = await _run(client, monkeypatch, {f"i{i + 1}": second_time for i in range(n)})
    left = {it["id"]: it["last_error"] for it in p["items"] if it["status"] != "done"}
    assert not left, left


# --- 7: a replacement waits until the stalled attempt has let go ------------------

async def test_a_stalled_attempts_replacement_waits_for_it_to_let_go(client, monkeypatch):
    monkeypatch.setattr(settings, "plan_stall_seconds", 0.05)
    await _put(client, [{"title": "slow", "brief": "s"}])
    log: list[str] = []

    async def turn(cid, system_prompt, history, **kw):
        n = sum(1 for x in log if x.startswith("start")) + 1
        log.append(f"start {n}")
        try:
            if n == 1:
                await asyncio.Event().wait()
            await _report(cid, "done", "second")
            yield {"type": "final", "content": "ok"}
        finally:
            if n == 1:                   # its box hands the last writes home
                await asyncio.sleep(0.3)
            log.append(f"end {n}")

    p = await _run(client, monkeypatch, {}, turn=turn)
    assert _by_id(p)["i1"]["status"] == "done"
    assert log == ["start 1", "end 1", "start 2", "end 2"]


# --- 8: the workspace is really there --------------------------------------------

@pytest.fixture
def box(monkeypatch, tmp_path):
    """A stand-in for the guest's run-turn server, under the REAL job_workspace: it
    unpacks what the host sends into a directory of its own and hands `.staging` back,
    as guest/backend/server.py does."""
    from backend.vm import guest_turn, lifecycle
    root = tmp_path / "box"

    async def rpc(spec, box=None):
        d = root / spec["active_slug"]
        if spec["mode"] == "prime":
            if d.exists():
                import shutil
                shutil.rmtree(d)
            d.mkdir(parents=True)
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(spec["workspace_tar_b64"])),
                              mode="r:gz") as t:
                t.extractall(d, filter="data")
            return {"type": "primed"}
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            for p in sorted((d / ".staging").rglob("*")) if (d / ".staging").is_dir() else []:
                if p.is_file():
                    t.add(p, arcname=str(p.relative_to(d / ".staging")))
        return {"type": "staged", "slug": spec["active_slug"],
                "tar_b64": base64.b64encode(buf.getvalue()).decode()}

    async def acquire():
        return None
    monkeypatch.setattr(guest_turn, "_guest_rpc", rpc)
    monkeypatch.setattr(lifecycle.vm, "acquire", acquire)
    monkeypatch.setattr(lifecycle.vm, "release", lambda: None)
    monkeypatch.setattr(orchestrator, "job_workspace", REAL_JOB_WORKSPACE)
    return root


@pytest.mark.parametrize("isolation", ["shared", "branches"])
async def test_an_item_works_on_the_projects_files_not_an_empty_folder(
        client, tmp_env, monkeypatch, box, isolation):
    """Every other plan test replaces orchestrator.job_workspace, so a plan whose items
    all ran in an empty folder passed them all."""
    (tmp_env / "projects" / SLUG / "app.py").write_text("print('hi')\n")
    await _put(client, [{"title": "one", "brief": "o"},
                        {"title": "two", "brief": "t", "depends_on": ["i1"]}])
    async with plan_mod.edit(SLUG) as p:
        p["isolation"] = isolation
    saw: dict[str, str] = {}

    def here():
        return box / (runtime.work_key.get() or SLUG)

    def staged(rel, text):
        for d in (here() / ".staging", here()):
            d.mkdir(parents=True, exist_ok=True)
            (d / rel).write_text(text)

    async def one(cid, attempt, text):
        saw["i1"] = (here() / "app.py").read_text()
        staged("one.txt", "from one\n")
        await _report(cid, "done", "one")
        return "ok"

    async def two(cid, attempt, text):
        saw["i2"] = (here() / "app.py").read_text() + (here() / "one.txt").read_text()
        await _report(cid, "done", "two")
        return "ok"

    p = await _run(client, monkeypatch, {"i1": one, "i2": two})
    assert [it["status"] for it in p["items"]] == ["done", "done"], p["items"]
    assert saw == {"i1": "print('hi')\n", "i2": "print('hi')\nfrom one\n"}
    if isolation == "shared":
        assert (tmp_env / "projects" / SLUG / "one.txt").read_text() == "from one\n"
    else:
        assert "one.txt" in await _git("ls-tree", "-r", "--name-only", p["merge"]["sha"])


# --- 9: "done" with nothing done is questioned ------------------------------------

def _loop(rounds, log):
    """A turn that emits its tool events as the real loop does. `rounds` is a list of
    (tool name, args, what plan_report answers or None)."""
    async def turn(cid, system_prompt, history, **kw):
        for n, (name, args) in enumerate(rounds):
            yield {"type": "tool", "id": f"c{n}", "name": name, "args": args}
            res = "ok"
            if name == "plan_report":
                res = await plan_mod.report(SLUG, cid=cid, item_id=None, **args)
                log.append(res)
            yield {"type": "tool_result", "id": f"c{n}", "name": name, "result": res}
        yield {"type": "final", "content": "done"}
    return turn


async def test_done_without_a_change_or_a_run_is_questioned_not_believed(client, monkeypatch):
    await _put(client, [{"title": "fix", "brief": "Fix the crash in app.py and add a test."}],
               attempts_max=1)
    log: list[str] = []
    done = {"status": "done", "summary": "all fixed"}
    p = await _run(client, monkeypatch, {}, turn=_loop(
        [("read_file", {"path": "app.py"}), ("plan_report", done), ("plan_report", done)], log))
    assert log[0].startswith("not accepted"), log
    assert "changed no file" in log[0]
    it = _by_id(p)["i1"]
    assert it["status"] == "failed", "said twice with nothing done is not done"
    assert "changed no file" in it["last_error"]


@pytest.mark.parametrize("brief,calls", [
    ("Fix the crash in app.py.", [("edit_file", {"path": "app.py"})]),
    ("Fix the crash in app.py.", [("run_code", {"command": "pytest -q"})]),
    ("Read the three specs and say which one fits best. Do not change any file.", []),
])
async def test_done_with_work_behind_it_is_taken(client, monkeypatch, brief, calls):
    await _put(client, [{"title": "x", "brief": brief}], attempts_max=1)
    log: list[str] = []
    p = await _run(client, monkeypatch, {}, turn=_loop(
        [*calls, ("plan_report", {"status": "done", "summary": "s"})], log))
    assert log[0].startswith("recorded"), log
    assert _by_id(p)["i1"]["status"] == "done"
