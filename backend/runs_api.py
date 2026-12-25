"""Agent-run (job) API: launch a research job and stream its tree live, plus
read past run trees. The live stream is the "watch the bots" view.

POST /api/runs/research starts the job as a background task and streams the
in-process bus events for that job_id; GET endpoints walk the retained tree
(cascading fidelity: shallow by default, ?depth=full to expand a branch).
"""
import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from . import agenttree, bus, orchestrator, research
from .auth import require_user
from .db import get_db, owning_agent
from .memory import get_active_project

router = APIRouter(prefix="/api/runs", tags=["runs"], dependencies=[Depends(require_user)])

# Background work of every flavour in one list (the Jobs tab): agent runs,
# scheduled runs, and research heads. Separate router because the runs router
# is prefixed /api/runs and this is /api/jobs.
jobs_router = APIRouter(prefix="/api", tags=["jobs"], dependencies=[Depends(require_user)])

JOB_KINDS = ("agent", "scheduled", "head")

# What agenttree reads to say how a run ended. `ended`: a job's node sets a
# rollup when it finishes; an agent or scheduled run never does, its mark is the
# last message (its answer, or the row a failure or a stop leaves).
_ENDING = (
    "c.mode, c.agent_slug, c.rollup, "
    "(c.rollup IS NOT NULL OR EXISTS (SELECT 1 FROM messages m "
    "  WHERE m.conversation_id = c.id AND m.role = 'assistant')) AS ended, "
    "(SELECT m.role FROM messages m WHERE m.conversation_id = c.id "
    "  ORDER BY m.id DESC LIMIT 1) AS last_role, "
    "(SELECT substr(m.content, 1, 600) FROM messages m WHERE m.conversation_id = c.id "
    "  ORDER BY m.id DESC LIMIT 1) AS last_head ")


async def _with_status(db, rows) -> list[dict]:
    """The rows with `status` (running, needs_you, done, failed or stopped, as the
    agents tree has it) and `error`, why a failed one failed. Nothing that raised
    or was lost in a restart is left without an end, so a run with none is running."""
    from .chat import _running_loops
    plans = await agenttree.Plans.load(db)
    needs = await agenttree.collect_needs(db, plans)
    live = _running_loops()
    out = []
    for row in rows:
        r = dict(row)
        status = ("needs_you" if r["id"] in needs
                  else "running" if not r["ended"] or r["id"] in live
                  else agenttree._ended_status(r, plans))
        error = agenttree.error_of(r, plans) if status == "failed" else None
        for k in ("mode", "ended", "last_role", "last_head"):
            r.pop(k)
        out.append({**r, "status": status, "error": error})
    return out


@jobs_router.get("/jobs")
async def list_jobs(kind: str | None = None):
    if kind is not None and kind not in JOB_KINDS:
        raise HTTPException(status_code=400,
                            detail=f"kind must be one of {', '.join(JOB_KINDS)}")
    q = ("SELECT c.id, c.kind, c.summary, c.started_at, c.job_id, p.slug AS project, "
         + _ENDING +
         "FROM conversations c LEFT JOIN projects p ON p.id = c.project_id "
         "WHERE c.kind IN ('agent', 'scheduled', 'head') ")
    params: tuple = ()
    if kind:
        q += "AND c.kind = ? "
        params = (kind,)
    q += "ORDER BY c.started_at DESC, c.id DESC LIMIT 100"
    db = await get_db()
    try:
        async with db.execute(q, params) as cur:
            rows = await cur.fetchall()
        ended = {r["id"]: bool(r["ended"]) for r in rows}
        jobs = await _with_status(db, rows)
    finally:
        await db.close()
    # `done` is only "it is over", whichever way; `status` says which
    for j in jobs:
        j.pop("rollup")
        j["done"] = ended[j["id"]]
    return {"jobs": jobs}


def sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


class ResearchRun(BaseModel):
    topic: str
    angles: int = 4
    confirm_peak: bool = False   # ignored; accepted so old clients don't 422
    # run against THIS project (workspace research panels pass their slug)
    # instead of whatever project happens to be globally active
    project: str | None = None


async def _resolve_project(requested: str | None) -> str:
    db = await get_db()
    try:
        if requested:
            async with db.execute(
                "SELECT 1 FROM projects WHERE slug = ? AND deleted_at IS NULL",
                (requested,)) as cur:
                if not await cur.fetchone():
                    raise HTTPException(status_code=404,
                                        detail=f"no such project: {requested}")
            return requested
        return await get_active_project(db)
    finally:
        await db.close()


@router.post("/research")
async def research_run(body: ResearchRun):
    if not body.topic.strip():
        raise HTTPException(status_code=400, detail="topic is required")
    project = await _resolve_project(body.project)
    if not project:
        raise HTTPException(status_code=400, detail="load a project first — research writes its document into it")

    import uuid
    job_id = uuid.uuid4().hex  # minted here so we subscribe before the task runs

    queue = bus.subscribe(job_id)
    task = asyncio.create_task(
        research.run_research(body.topic, project, n_angles=body.angles, job_id=job_id))

    async def event_stream():
        try:
            yield sse({"type": "job_opened", "job_id": job_id})
            while True:
                event = await queue.get()
                if event is bus.JOB_END or event.get("type") == "job_end":
                    break
                yield sse(event)
        except asyncio.CancelledError:  # client disconnected
            pass
        finally:
            bus.unsubscribe(job_id, queue)
            # the job keeps running to completion regardless of the socket
            if not task.done():
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


class FunnelRun(BaseModel):
    brief: str
    # as on ResearchRun: THIS project, not whatever is globally active
    project: str | None = None
    confirm_peak: bool = False   # ignored; accepted so old clients don't 422


@router.post("/funnel")
async def funnel_run(body: FunnelRun):
    """Deploy the generic M7 funnel (head -> leaders -> subagents) on a brief.
    Same live-stream contract as /research: subscribe first, stream the tree,
    the job survives a dropped socket. The head lands in the Jobs view and can
    be re-followed via /api/runs/{cid}/stream."""
    if not body.brief.strip():
        raise HTTPException(status_code=400, detail="brief is required")
    project = await _resolve_project(body.project)
    if not project:
        raise HTTPException(status_code=400,
                            detail="load a project first — the funnel writes its rollups into it")

    import uuid
    job_id = uuid.uuid4().hex

    queue = bus.subscribe(job_id)
    # no leaf_tools: orchestrator.worker_tools decides what a worker may use
    task = asyncio.create_task(orchestrator.run_job(job_id, body.brief, project))

    async def event_stream():
        try:
            yield sse({"type": "job_opened", "job_id": job_id})
            while True:
                event = await queue.get()
                if event is bus.JOB_END or event.get("type") == "job_end":
                    break
                yield sse(event)
        except asyncio.CancelledError:  # client disconnected
            pass
        finally:
            bus.unsubscribe(job_id, queue)
            if not task.done():
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.get("")
async def list_runs():
    db = await get_db()
    try:
        async with db.execute(
            "SELECT c.id, c.summary, c.job_id, c.started_at, p.slug AS project_slug, "
            + _ENDING +
            "FROM conversations c LEFT JOIN projects p ON p.id = c.project_id "
            "WHERE c.kind = 'head' ORDER BY c.started_at DESC LIMIT 100") as cur:
            rows = await _with_status(db, await cur.fetchall())
    finally:
        await db.close()
    # a head with no rollup yet is still running (watchable live)
    return {"runs": [{**r, "running": r["rollup"] is None} for r in rows]}


def _depths(nodes) -> dict:
    parent = {n["id"]: n["parent_conversation_id"] for n in nodes}
    out = {}
    for nid in parent:
        d, p = 0, parent[nid]
        while p is not None and p in parent:
            d += 1
            p = parent[p]
        out[nid] = d
    return out


@router.get("/{cid}/stream")
async def run_stream(cid: int):
    """Follow a job live by its head id — including one CNTRL deployed from a
    chat. Emits the tree-so-far as a snapshot, then streams live bus events
    until the job ends (or, if it already finished, closes right after)."""
    db = await get_db()
    try:
        async with db.execute(
            "SELECT job_id, rollup FROM conversations WHERE id = ? AND kind = 'head'",
            (cid,)) as cur:
            head = await cur.fetchone()
        if head is None:
            raise HTTPException(status_code=404, detail="no such run")
        job_id = head["job_id"]
        async with db.execute(
            f"SELECT c.id, c.kind, c.summary, c.parent_conversation_id, {_ENDING}"
            "FROM conversations c WHERE c.job_id = ? ORDER BY c.id", (job_id,)) as cur:
            nodes = await _with_status(db, await cur.fetchall())
        # the agent this job works for (the head's launcher lineage), so a
        # client can filter job streams by agent the same way live events allow
        owner = await owning_agent(db, cid)
    finally:
        await db.close()

    done_at_start = head["rollup"] is not None
    depths = _depths(nodes)
    in_job = {n["id"] for n in nodes}
    queue = bus.subscribe(job_id)  # subscribe before emitting snapshot: no gap

    async def event_stream():
        try:
            for n in nodes:  # snapshot of what already happened
                title = (n["summary"] or "").split("] ", 1)[-1]
                # the head's parent is the chat that launched the job — outside
                # this tree, so the tree sees it as a root (live events agree)
                parent = n["parent_conversation_id"]
                yield sse({"type": "node_spawned", "node_id": n["id"],
                           "parent_id": parent if parent in in_job else None,
                           "kind": n["kind"], "title": title,
                           "depth": depths.get(n["id"], 0), "agent_slug": owner})
                if n["status"] == "failed":     # as it was said live
                    yield sse({"type": "error", "node_id": n["id"], "message": n["error"]})
                elif n["rollup"] is not None:
                    yield sse({"type": "node_done", "node_id": n["id"], "rollup": n["rollup"]})
            if done_at_start:
                yield sse({"type": "job_final", "job_id": job_id, "root_id": cid,
                           "status": next(n["status"] for n in nodes if n["id"] == cid)})
                return
            while True:  # follow live
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=30)
                except asyncio.TimeoutError:
                    d2 = await get_db()  # did it finish while we waited?
                    try:
                        async with d2.execute(
                            "SELECT rollup FROM conversations WHERE id = ?", (cid,)) as cur:
                            r = await cur.fetchone()
                    finally:
                        await d2.close()
                    if r and r["rollup"] is not None:
                        yield sse({"type": "job_final", "job_id": job_id, "root_id": cid})
                        break
                    continue
                if event is bus.JOB_END or event.get("type") == "job_end":
                    break
                yield sse(event)
        except asyncio.CancelledError:
            pass
        finally:
            bus.unsubscribe(job_id, queue)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.get("/{cid}/tree")
async def run_tree(cid: int, depth: str = "shallow"):
    q = ("SELECT c.id, c.kind, c.summary, c.parent_conversation_id, c.job_id, " + _ENDING
         + "FROM conversations c WHERE ")
    db = await get_db()
    try:
        async with db.execute(q + "c.id = ?", (cid,)) as cur:
            node = await cur.fetchone()
        if node is None:
            raise HTTPException(status_code=404, detail="no such run node")
        if depth == "full":
            async with db.execute(q + "c.job_id = ? ORDER BY c.id", (node["job_id"],)) as cur:
                rows = await cur.fetchall()
        else:
            async with db.execute(q + "c.parent_conversation_id = ? ORDER BY c.id", (cid,)) as cur:
                rows = [node, *await cur.fetchall()]
        return {"nodes": await _with_status(db, rows)}
    finally:
        await db.close()
