import contextvars
import uuid

from backend.agent.tools.toolctx import require_project
from backend.config import settings
from backend.orchestrator import run_job, worker_tools
from backend.vm import guest_turn

# belt for the NON_DELEGABLE suspenders: even if a spec leaks back in, a worker
# can't deploy another team under itself — contextvars propagate into the
# job's task tree, making this a cheap whole-subtree recursion fence
_in_funnel = contextvars.ContextVar("jav3_in_funnel", default=False)


async def _put_rollups(slug: str, job_id: str) -> str:
    """The node rollups are written on the host; a guest turn's copy of the
    project was built at turn start, so put them in it (read_file would say
    "no such file"). "" when they are there or the turn runs on the host."""
    d = settings.projects_dir / slug / "runs" / job_id
    files = {f"runs/{job_id}/{p.name}": p.read_bytes()
             for p in sorted(d.glob("*.md"))[:40]} if d.is_dir() else {}
    if await guest_turn.push_files(slug, files) is False:
        return " (not in this turn's workspace yet: read_file will find them next turn)"
    return ""


async def run(brief: str, title: str = "", max_rounds: int | None = None) -> str:
    if not (brief or "").strip():
        return "error: empty brief — describe what the team should accomplish."
    if _in_funnel.get():
        return ("error: you are already part of a deployed team — do your own "
                "task directly instead of deploying another team.")
    slug = await require_project()
    token = _in_funnel.set(True)
    try:
        job_id = uuid.uuid4().hex
        r = await run_job(job_id, brief, slug, leaf_tools=await worker_tools(slug),
                          title=(title or brief)[:60],
                          **({"max_rounds": max_rounds} if max_rounds else {}))
        n = len(r.get("failed") or ())
        how = ("Agent team FAILED" if r.get("status") == "failed"
               else f"Agent team finished, but {n} part(s) FAILED" if n
               else "Agent team finished")
        return (f"{how} (job {job_id}); each worker's full report is in "
                f"runs/{job_id}/{await _put_rollups(slug, job_id)}."
                f"\n\nRollup:\n{r['rollup']}")
    finally:
        _in_funnel.reset(token)
