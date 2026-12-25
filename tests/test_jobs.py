"""Jobs view: /api/jobs lists agent/scheduled/head conversations, never chats,
and says how each one ended."""
import asyncio

import httpx
import pytest

from backend.auth import hash_password
from backend.db import get_db, init_db
from backend.main import app
from backend.memory import ensure_memory_seeds


@pytest.fixture
async def client(tmp_env):
    await init_db()
    ensure_memory_seeds()
    db = await get_db()
    try:
        await db.execute("INSERT INTO users (username, password_hash) VALUES (?, ?)",
                         ("operator", hash_password("pw")))
        await db.commit()
    finally:
        await db.close()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        await c.post("/api/auth/login", json={"username": "operator", "password": "pw"})
        yield c


async def test_jobs_listing_filter_and_chat_split(client):
    db = await get_db()
    try:
        # explicit started_at offsets so newest-first ordering is deterministic
        rows = [("a chat", "chat", "-10 minutes", None),
                ("an agent run", "agent", "-9 minutes", None),
                ("a scheduled run", "scheduled", "-8 minutes", None),
                ("a research head", "head", "-7 minutes", "j1")]
        for summary, kind, offset, job_id in rows:
            await db.execute(
                "INSERT INTO conversations (summary, kind, started_at, job_id) "
                "VALUES (?, ?, datetime('now', ?), ?)",
                (summary, kind, offset, job_id))
        await db.commit()
    finally:
        await db.close()

    jobs = (await client.get("/api/jobs")).json()["jobs"]
    assert [j["summary"] for j in jobs] == [
        "a research head", "a scheduled run", "an agent run"]  # no chat, newest first
    for j in jobs:
        assert set(j) >= {"id", "kind", "summary", "project", "started_at",
                          "done", "job_id"}
        assert j["done"] is False  # none finished yet
    assert jobs[0]["job_id"] == "j1"

    # ?kind= filters; unknown kinds are rejected
    jobs = (await client.get("/api/jobs", params={"kind": "agent"})).json()["jobs"]
    assert [j["summary"] for j in jobs] == ["an agent run"]
    assert (await client.get("/api/jobs", params={"kind": "chat"})).status_code == 400

    # the chat sidebar shows only real chats
    convos = (await client.get("/api/conversations")).json()["conversations"]
    assert [c["summary"] for c in convos] == ["a chat"]


async def test_jobs_done_markers(client):
    db = await get_db()
    try:
        await db.execute(
            "INSERT INTO conversations (summary, kind, job_id, rollup) "
            "VALUES ('done head', 'head', 'jd', 'rolled up')")
        cur = await db.execute(
            "INSERT INTO conversations (summary, kind) VALUES ('done agent', 'agent')")
        await db.execute(
            "INSERT INTO messages (conversation_id, role, content) "
            "VALUES (?, 'assistant', 'final answer')", (cur.lastrowid,))
        await db.execute(
            "INSERT INTO conversations (summary, kind) VALUES ('running agent', 'agent')")
        await db.commit()
    finally:
        await db.close()
    jobs = (await client.get("/api/jobs")).json()["jobs"]
    done = {j["summary"]: j["done"] for j in jobs}
    assert done == {"done head": True, "done agent": True, "running agent": False}


# --- how a run ended -----------------------------------------------------------------
# A headless run that raised wrote neither an answer nor a rollup, so it was
# listed as running for good, and its reason was lost.

async def _job(client, summary):
    jobs = (await client.get("/api/jobs")).json()["jobs"]
    return next(j for j in jobs if summary in j["summary"])


@pytest.fixture
def failing(monkeypatch):
    """Every agent loop raises what `failing["e"]` holds."""
    from backend import agents_run, schedules
    box = {"e": RuntimeError("model API 401: bad key"), "gate": None}

    async def turn(cid, *a, **kw):
        if box["gate"] is not None:
            await box["gate"].wait()
        raise box["e"]
        yield
    monkeypatch.setattr(agents_run, "run_agent_turn", turn)
    monkeypatch.setattr(schedules, "run_agent_turn", turn)
    return box


async def test_a_failed_headless_agent_shows_as_failed_with_the_reason(client, failing):
    from backend import agents_run
    with pytest.raises(RuntimeError):
        await agents_run.run_temp_agent_headless("You are x.", "map the api", active=None)
    j = await _job(client, "map the api")
    assert j["done"] is True                    # it used to look like it was still running
    assert (j["status"], j["error"]) == ("failed", "model API 401: bad key")


async def test_a_failed_scheduled_run_shows_as_failed_with_the_reason(client, failing):
    from backend import schedules
    with pytest.raises(RuntimeError):
        await schedules._run_jarvis_headless("morning news", None)
    j = await _job(client, "morning news")
    assert (j["status"], j["done"], j["error"]) == ("failed", True, "model API 401: bad key")


async def test_a_failed_interactive_agent_run_shows_as_failed_with_the_reason(client, failing):
    from backend import agents_run
    from backend.db import open_conversation
    db = await get_db()
    try:
        cid = await open_conversation(db, project=None, title="[x] look around", kind="agent")
    finally:
        await db.close()
    await agents_run._run_interactive(cid, {"name": "x", "prompt": "p"}, "look around", None)
    j = await _job(client, "look around")
    assert (j["status"], j["error"]) == ("failed", "model API 401: bad key")


async def test_a_stopped_headless_agent_shows_as_stopped(client, failing):
    from backend import agents_run
    failing["gate"] = asyncio.Event()
    t = asyncio.create_task(
        agents_run.run_temp_agent_headless("You are x.", "map the api", active=None))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if (await client.get("/api/jobs")).json()["jobs"]:
            break
    await asyncio.sleep(0.05)
    assert (await _job(client, "map the api"))["status"] == "running"
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    j = await _job(client, "map the api")
    assert (j["status"], j["done"], j["error"]) == ("stopped", True, None)


async def test_every_status_has_the_agents_trees_words(client):
    from backend.chat import INTERRUPTED_MARKER
    db = await get_db()
    try:
        for name, kind, rollup, said in (
                ("ok head", "head", "all good", None), ("bad head", "head", "error: no planner", None),
                ("cut head", "head", "stopped", None), ("live head", "head", None, None),
                ("ok agent", "agent", None, "here it is"),
                ("cut agent", "agent", None, INTERRUPTED_MARKER), ("live agent", "agent", None, None)):
            cur = await db.execute(
                "INSERT INTO conversations (summary, kind, rollup) VALUES (?, ?, ?)",
                (name, kind, rollup))
            await db.execute("INSERT INTO messages (conversation_id, role, content) "
                             "VALUES (?, 'user', 'do it')", (cur.lastrowid,))
            if said:
                await db.execute("INSERT INTO messages (conversation_id, role, content) "
                                 "VALUES (?, 'assistant', ?)", (cur.lastrowid, said))
        await db.commit()
    finally:
        await db.close()
    jobs = {j["summary"]: j for j in (await client.get("/api/jobs")).json()["jobs"]}
    assert {k: j["status"] for k, j in jobs.items()} == {
        "ok head": "done", "bad head": "failed", "cut head": "stopped", "live head": "running",
        "ok agent": "done", "cut agent": "stopped", "live agent": "running"}
    assert {k: j["error"] for k, j in jobs.items() if j["error"]} == {"bad head": "no planner"}
    assert {k for k, j in jobs.items() if not j["done"]} == {"live head", "live agent"}
    runs = {r["summary"]: r for r in (await client.get("/api/runs")).json()["runs"]}
    assert (runs["bad head"]["status"], runs["bad head"]["error"]) == ("failed", "no planner")


async def test_runs_lost_in_a_restart_are_settled_at_boot_and_keep_their_place(client):
    from backend import orchestrator
    db = await get_db()
    try:
        for name, kind in (("lost agent", "agent"), ("lost schedule", "scheduled"),
                           ("lost worker", "subagent"), ("a chat", "chat")):
            cur = await db.execute("INSERT INTO conversations (summary, kind, started_at) "
                                   "VALUES (?, ?, '2026-01-01 10:00:00')", (name, kind))
            await db.execute("INSERT INTO messages (conversation_id, role, content, created_at) "
                             "VALUES (?, 'user', 'do it', '2026-01-01 10:00:01')", (cur.lastrowid,))
        await db.commit()
    finally:
        await db.close()
    assert await orchestrator.settle_lost_heads() == 3          # never a chat: it has its own resume
    assert await orchestrator.settle_lost_heads() == 0
    for name in ("lost agent", "lost schedule"):
        j = await _job(client, name)
        assert j["status"] == "failed" and "interrupted by a restart" in j["error"]
    db = await get_db()
    try:
        async with db.execute("SELECT MAX(created_at) AS at FROM messages") as cur:
            assert (await cur.fetchone())["at"] == "2026-01-01 10:00:01"   # not dated today
    finally:
        await db.close()


async def test_a_failed_node_is_failed_in_the_tree_and_the_replayed_stream(client):
    db = await get_db()
    try:
        cur = await db.execute("INSERT INTO conversations (summary, kind, job_id, rollup) "
                               "VALUES ('[head] x', 'head', 'jf', 'half of it')")
        head = cur.lastrowid
        cur = await db.execute(
            "INSERT INTO conversations (summary, kind, job_id, parent_conversation_id, rollup) "
            "VALUES ('[subagent] y', 'subagent', 'jf', ?, 'error: no such module')", (head,))
        kid = cur.lastrowid
        await db.commit()
    finally:
        await db.close()
    nodes = {n["id"]: n for n in
             (await client.get(f"/api/runs/{head}/tree?depth=full")).json()["nodes"]}
    assert (nodes[head]["status"], nodes[head]["error"]) == ("done", None)
    assert (nodes[kid]["status"], nodes[kid]["error"]) == ("failed", "no such module")
    body = (await client.get(f"/api/runs/{head}/stream")).text
    assert '"type": "error", "node_id": %d, "message": "no such module"' % kid in body
    assert '"type": "node_done", "node_id": %d' % kid not in body


async def test_a_funnel_runs_in_the_project_it_names_with_the_workers_own_tools(client, monkeypatch):
    # it took whichever project was loaded, and handed its workers every tool
    from backend import bus, runs_api
    for name in ("Demo", "Other"):
        await client.post("/api/projects", json={"name": name})
    await client.post("/api/projects/demo/load")
    seen = {}

    async def run_job(job_id, brief, project, **kw):
        seen.update(project=project, kw=kw)
        bus.publish(job_id, {"type": "job_final", "job_id": job_id})
        bus.close_job(job_id)
    monkeypatch.setattr(runs_api.orchestrator, "run_job", run_job)
    r = await client.post("/api/runs/funnel", json={"brief": "map it", "project": "other"})
    assert r.status_code == 200 and seen["project"] == "other"
    assert not seen["kw"].get("leaf_tools")          # orchestrator.worker_tools decides
    r = await client.post("/api/runs/funnel", json={"brief": "map it", "project": "nope"})
    assert r.status_code == 404
