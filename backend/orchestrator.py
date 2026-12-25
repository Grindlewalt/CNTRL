"""The Agentic Context Funnel (M7): a recursive agent hierarchy.

central -> head -> (task leader) -> subagent. Context narrows going down (each
layer gets less than the one above); tight roll-up summaries flow back up into
a walkable tree (each node is a `conversations` row with a `rollup`, linked by
`parent_conversation_id`). The same `run_turn` primitive runs every node.

A node either DECOMPOSES (a head/leader splitting work into child nodes it runs
in parallel and then assembles) or runs DIRECT (does the work itself via
run_turn). Subagents are always terminal. Hard caps on depth, total nodes, and
fan-out keep cost bounded; over-budget decomposition degrades to DIRECT rather
than erroring, so a job always finishes with a rollup.

What fails is said, never smoothed over: a node that dies ends with an
"error: <why>" rollup, its lead is told which part is missing, and the job's
rollup names it in our words, not the summarizing model's.

Live progress streams through the in-process bus (backend/bus.py): every node
lifecycle + tool/token event is published under the job id for the SSE view.
"""
import asyncio
import contextlib
import json
import re

import httpx

from . import agenttree, autonomy, bus
from .agent import budget as budget_mod
from .agent.adapters import ModelError
from .agent.agent import Agent
from .agent.loop import db_tool_sink
from .autonomy import NON_DELEGABLE
from .compaction import FAILED_TURN_PREFIX
from .vm.guest_turn import BoxRestarted, GuestLoopError, GuestStreamError, WorkspaceError
from .vm.turn import run_agent_turn
from .agent.model import billed_to, complete_text
from .config import settings
from .db import get_db, launcher, open_conversation
from .fsutil import list_tree
from .memory import assemble_system_prompt
from .writes import apply_write

MAX_DEPTH = 2      # head=0 -> leader=1 -> subagent=2 (terminal)
MAX_NODES = 24     # total nodes per job
MAX_FANOUT = 6     # children per decomposing node
MAX_WORKING = 8    # nodes doing work at once, over every job (agent_slot)
RETRY_WAIT_S = 15.0         # before the one retry of a transient failure

# Sizes in characters. A worker's brief and what it is told about the whole job
# ride its context every round; what a summary is made from is read once.
BRIEF_CHARS = 6_000
LEAD_CONTEXT_CHARS = 4_000
ROLLUP_INLINE_CHARS = 1_200      # an output this short is its own rollup
ROLLUP_SOURCE_CHARS = 16_000     # the most one summary call reads
ROLLUP_FALLBACK_CHARS = 4_000    # kept as is when the summary call fails
REASON_CHARS = 300
PLANNER_FILES = 150              # project paths the planner is shown

SUBAGENT_PROMPT = """You are a subagent with one narrow job: do exactly the task
you are given, using only the tools provided, and report a concise result. Stay
strictly on task; do not attempt anything outside it. Within it, push through:
fix what fails and re-check, build the small missing piece you need, make and
state an assumption rather than stall. If the task says how to check the result,
run that check and report what it said.

Start your report with a summary of at most five lines: the result first, then
anything that failed or is left. Details, with exact paths, come after it. Your
lead may read little more than the summary."""

STOPPED = "stopped"         # the rollup of a node that was stopped
LOST = "interrupted by a restart before it finished"


def clip(text: str, limit: int) -> str:
    """`text` cut to `limit` characters by taking out its middle: a report opens
    with its result and ends with its conclusions, and what is lost is said."""
    if len(text) <= limit:
        return text
    room = max(limit - 60, 2)
    head = room * 2 // 3
    tail = room - head
    return (f"{text[:head]}\n[... {len(text) - room:,} characters cut here ...]\n"
            f"{text[-tail:]}")


def reason_of(e: BaseException) -> str:
    """Why something failed, as one short line."""
    return clip(" ".join((str(e) or type(e).__name__).split()), REASON_CHARS)


@contextlib.contextmanager
def billed(cid: int | None):
    """Model calls made inside this block are the cost of node `cid`. Without it
    a planner or summary call was a model_calls row with no conversation."""
    tok = billed_to.set(cid)
    try:
        yield
    finally:
        billed_to.reset(tok)


# --- failures that a second try may fix --------------------------------------

_API_STATUS = re.compile(r"\bAPI (\d{3})\b")
_TRANSIENT = re.compile(
    r"rate.?limit|too many requests|overloaded|temporarily unavailable|"
    r"stream (ended|error|dropped|sent)|closed the connection|"
    r"\b(ReadError|ReadTimeout|ConnectError|ConnectTimeout|RemoteProtocolError)\b", re.I)


def transient(e: BaseException) -> bool:
    """Is this worth one more try: a rate limit, an overloaded provider or a
    dropped model stream. A worker's loop runs in the guest, so its model error
    arrives as text (GuestLoopError) and is judged by that.

    So is a lost guest (GuestStreamError: it ran out of memory, its box died). The
    box that comes back gets the project's files again before any turn works in it
    (guest_turn._claim_push), so a second try never writes over real files from an
    empty project. Files that did not go in or come back (WorkspaceError) are not: a
    project too big for its box still is."""
    if isinstance(e, WorkspaceError):
        return False
    if isinstance(e, (httpx.TransportError, GuestStreamError)):
        return True
    if not isinstance(e, (ModelError, GuestLoopError)):
        return False
    status = getattr(e, "status", None)
    if status is None:
        m = _API_STATUS.search(str(e))
        status = int(m.group(1)) if m else None
    if status is not None:
        return status == 429 or status >= 500
    return bool(getattr(e, "retryable", False) or _TRANSIENT.search(str(e)))


async def once_more(call, on_retry=None):
    """`await call()`, and once more after a pause when it failed for a transient
    reason. `on_retry(e)` hears about the first failure."""
    try:
        return await call()
    except Exception as e:  # noqa: BLE001 — judged right here
        if not transient(e):
            raise
        if on_retry is not None:
            on_retry(e)
    await asyncio.sleep(RETRY_WAIT_S)
    return await call()


# --- the server-wide limit ---------------------------------------------------

_gate: tuple | None = None      # (event loop, limit, Semaphore)


@contextlib.asynccontextmanager
async def agent_slot(cid: int):
    """Hold one of the server's places for a working agent while node `cid` runs
    its loop. The one function that decides how many run at once: point it at a
    shared queue and every job follows.

    Only a node that does work takes a place, never a lead that waits for its
    workers. A shared queue must keep that: if the turn that called
    deploy_agents holds a place while it waits here, enough of those at once
    leave no place for any worker."""
    global _gate
    loop = asyncio.get_running_loop()
    if _gate is None or _gate[0] is not loop or _gate[1] != MAX_WORKING:
        _gate = (loop, MAX_WORKING, asyncio.Semaphore(MAX_WORKING))
    async with _gate[2]:
        yield


# --- what a worker may use ---------------------------------------------------

async def worker_tools(project: str | None, given: list[dict] | None = None) -> list[dict]:
    """The tools a node of this project gets: never the ones that launch teams or
    make agents and schedules (NON_DELEGABLE), and only what the project's
    autonomy setting allows. `given` narrows further; it never widens."""
    from . import agents_run
    from .agent.tools.registry import load_registry, openai_tool_specs
    db = await get_db()
    try:
        level = await agents_run._project_autonomy(db, project)
    finally:
        await db.close()
    if given is None:
        return openai_tool_specs(autonomy.filter_entries(
            [e for e in load_registry() if e["name"] not in NON_DELEGABLE], level))
    return [t for t in given if t["function"]["name"] not in NON_DELEGABLE
            and autonomy.allows(level, t["function"]["name"])]


class _Budget:
    """Shared across a whole job; bounds total node count."""
    def __init__(self, n: int):
        self.n = n

    def take(self) -> bool:
        if self.n > 0:
            self.n -= 1
            return True
        return False

    def remaining(self) -> int:
        return self.n


# --- splitting the work ------------------------------------------------------

PLANNER_SYSTEM = """You are a {kind} planner for a team of AI agents. Decide if the work below
should be broken into pieces that run at the same time. If it is genuinely
simple, reply with only the word DIRECT. Otherwise reply with ONLY a JSON array
of at most {most} pieces, no prose:
[{{"kind": "subagent", "title": "<= 80 chars", "goal": "what must be true when it is done", "context": "every fact, name, decision and limit from the work below that this piece needs", "files": ["paths it reads or changes"], "return": "what its report must contain", "check": "how it proves the result: a command, a test, a source"}}]

{kinds}
Each worker sees its own piece and a short extract of the work below, nothing
else, so write every piece for someone who has not read it. Keep pieces distinct
and non-overlapping: no two may change the same file, and none may need
another's result. Name only files you were shown or were told about."""

_KIND_LEADER = ('"kind" is "subagent" for one narrow task, or "leader" for a piece that needs '
                "a further breakdown of its own.")
_KIND_SUB = '"kind" is always "subagent".'

# the parts of a brief after its title: heading, field, most characters
_BRIEF_PARTS = (("Goal", "goal", 1_200), ("Context", "context", 2_000),
                ("Files", "files", 900), ("What to return", "return", 700),
                ("How to check it", "check", 700))
_TITLE_CHARS = 200


def _piece(raw, allow_leader: bool) -> dict | None:
    """One planned piece, or None when it is not one."""
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "subagent").strip().lower()
    title = " ".join(str(raw.get("title") or "").split())
    if not title or kind not in ("leader", "subagent"):
        return None
    out = {"kind": kind if allow_leader else "subagent", "title": title}
    for _, key, _ in _BRIEF_PARTS:
        v = raw.get(key)
        if isinstance(v, list):
            v = "\n".join(f"- {x}" for x in v if str(x).strip())
        v = str(v or "").strip()
        if v:
            out[key] = v
    return out


def _parse_pieces(text: str, allow_leader: bool) -> list[dict] | None:
    """The planner's answer: its pieces, [] for DIRECT, None when it is neither.
    Prose or a fence around a well-formed array is fine; prose alone is never
    read as work."""
    dec = json.JSONDecoder()
    for m in re.finditer(r"\[", text):
        try:
            data, _ = dec.raw_decode(text, m.start())
        except ValueError:
            continue
        if data == [] and text.strip("` \n") != "[]":
            continue                            # a stray "[]" in some prose
        pieces = [_piece(raw, allow_leader) for raw in data]
        if all(pieces):
            return pieces
    return [] if re.match(r"\W*DIRECT\b", text, re.I) else None


def _marked_lines(text: str, allow_leader: bool) -> list[dict]:
    """The last resort for an answer that is still not JSON: lines that say
    outright they are a piece ("SUBAGENT: <task>"), and nothing else."""
    out = []
    for ln in text.splitlines():
        m = re.match(r"[-*\d.)\s]*(LEADER|SUBAGENT)\s*:\s*(\S.*)", ln, re.I)
        if m:
            kind = m.group(1).lower() if allow_leader else "subagent"
            out.append({"kind": kind, "title": m.group(2).strip()})
    return out


async def _decompose(brief: str, kind: str, files: str = "") -> list[dict]:
    """Ask whether this node's work should be split. Returns the pieces ({kind,
    title} plus the brief's parts), or [] to run DIRECT. Head children may be
    leaders (complex) or subagents (simple); leader children are always
    subagents. A malformed answer is sent back once; after that only lines
    marked as pieces count, and without any the node does the work itself."""
    allow_leader = kind == "head"
    system = PLANNER_SYSTEM.format(kind=kind, most=MAX_FANOUT,
                                   kinds=_KIND_LEADER if allow_leader else _KIND_SUB)
    user = brief + (f"\n\n# Files in the project\n{files}" if files else "")
    text = await once_more(lambda: complete_text(system, user))
    pieces = _parse_pieces(text, allow_leader)
    if pieces is not None and len(pieces) <= MAX_FANOUT:
        return pieces
    why = ("It is neither the word DIRECT nor a JSON array of pieces that each have a title."
           if pieces is None else
           f"It has {len(pieces)} pieces and at most {MAX_FANOUT} can run: merge some, drop none.")
    again = await once_more(lambda: complete_text(
        system, f"{user}\n\n# Your last answer\n{clip(text, 6_000)}\n\n"
                f"That answer cannot be used. {why} Answer again with only the word DIRECT or "
                "only the JSON array."))
    second = _parse_pieces(again, allow_leader)
    if second is not None:
        return second
    return pieces or _marked_lines(again, allow_leader) or _marked_lines(text, allow_leader)


def _brief_of(piece: dict) -> str:
    """What a worker is given: its title, then the goal, context, files, what to
    return and how to check it. Each part has its own limit, so a long context
    never pushes out the check; BRIEF_CHARS bounds the whole."""
    out = [clip(piece["title"], _TITLE_CHARS)]
    for head, key, limit in _BRIEF_PARTS:
        if piece.get(key):
            out.append(f"# {head}\n{clip(piece[key], limit)}")
    return clip("\n\n".join(out), BRIEF_CHARS)


def _project_files(project: str) -> str:
    """The project's paths for the planner, nearest the root first, so the files
    it names in a brief are real ones. The rollups of earlier jobs are left out."""
    paths = [e["path"] for e in list_tree(settings.projects_dir / project)
             if not e["path"].startswith("runs/")]
    paths.sort(key=lambda p: (p.count("/"), p))
    more = len(paths) - PLANNER_FILES
    return "\n".join(paths[:PLANNER_FILES]) + (f"\n(and {more:,} more)" if more > 0 else "")


# --- summaries up ------------------------------------------------------------

async def _rollup(brief: str, output: str) -> str:
    """A tight process.md: what this node did and the result the next node needs.
    A short output is used as it is, with no model call. When the summary itself
    fails the work is still there, so its head and tail stand in."""
    output = output.strip()
    if len(output) <= ROLLUP_INLINE_CHARS:
        return output
    try:
        text = await once_more(lambda: complete_text(
            "Summarize this agent's work into a few tight lines (a process.md): what "
            "it did, the key result/answer, and any sources or pointers the next "
            "agent needs. Keep exact paths, names and numbers. Say plainly what "
            "failed or is missing. No preamble.",
            f"Task: {clip(brief, 2_000)}\n\nOutput:\n{clip(output, ROLLUP_SOURCE_CHARS)}"))
    except Exception:  # noqa: BLE001 — a spent budget, a refused call: keep the work
        text = ""
    return text.strip() or clip(output, ROLLUP_FALLBACK_CHARS)


def _lines_of(failed: list) -> str:
    return "\n".join(f"- {f['title']}: {f['reason']}" for f in failed)


def _failed_note(failed: list) -> str:
    """The end of a rollup when parts of the work are missing: which, and why. Ours,
    because a summary of the parts that did arrive reads like the whole."""
    return (f"\n\nFailed: {len(failed)} part(s) of this work are missing from the result:\n"
            f"{_lines_of(failed)}\nDo these again (a new team with only these parts, or "
            "yourself) before you rely on the whole.")


class _AllFailed(RuntimeError):
    """No child of a node returned anything, so there is nothing to summarize."""


async def _open_child(db, parent_cid: int, job_id: str, project: str,
                      kind: str, title: str) -> int:
    cid = await open_conversation(db, project=project, title=f"[{kind}] {title[:60]}",
                                  kind=kind, parent=parent_cid, job_id=job_id)
    # the head's plan line, cut at 60, is all the tree would otherwise show
    agenttree.name_later(cid, title)
    return cid


async def _node_context(kind: str, project: str, parent_summary: str) -> str:
    """The funnel narrowing. Subagents get a minimal fixed context; head/leader
    nodes that run DIRECT get the full central context."""
    if kind == "subagent":
        ctx = SUBAGENT_PROMPT
        if parent_summary:
            ctx += ("\n\n# Context from your lead\nThe whole job your task is one part of. "
                    f"Do only your part.\n\n{clip(parent_summary, LEAD_CONTEXT_CHARS)}")
        return ctx
    db = await get_db()
    try:
        return await assemble_system_prompt(db, active=project or None)
    finally:
        await db.close()


async def _work(*, job_id: str, cid: int, kind: str, brief: str, project: str,
                leaf_tools, parent_summary: str, max_rounds: int | None):
    """Do a node's work itself, through the shared loop: narrowed context plus
    this node's brief. Returns (final text, rounds, why it ended, round cap). A
    transient failure gets one more try, which is told to look at what the first
    one left behind."""
    from . import agents_run
    # _node_context is what narrows a child's context. The brief is the user turn
    # and nothing else: repeated in the system prompt it was paid for twice, and
    # siblings had no common prefix for the provider to cache.
    node = Agent(context=await _node_context(kind, project, parent_summary),
                 tools=await worker_tools(project, leaf_tools))
    # subagents are narrow but are given a whole sub-task: a cap stops the "read
    # 80 pages" runaway, and it is the one a spawn_temp_agent gets (the 12-round
    # fence of the old subagent cap ended workers mid-job with nobody told).
    # Head/leader nodes that fall through to DIRECT keep the normal cap unless
    # the caller asked for one.
    if kind == "subagent":
        cap = agents_run.clamp_rounds(max_rounds, settings.temp_agent_default_rounds)
    else:
        cap = agents_run.clamp_rounds(max_rounds, 0) if max_rounds else None
    task = brief

    def cut_off(e: BaseException) -> None:
        nonlocal task
        why = reason_of(e)
        bus.publish(job_id, {"type": "node_status", "node_id": cid, "status": "running",
                             "retry": why})
        kept = ("What it wrote is still in the workspace" if not isinstance(e, GuestStreamError)
                else "What it wrote is in the workspace, but the last minute of it may be missing")
        task = (f"{brief}\n\n[An earlier attempt at this was cut off ({why}). {kept}: "
                "look at what is already done, then finish the rest.]")

    async def attempt():
        # the place is given back between the tries: a rate limit is no reason
        # to keep another worker waiting
        async with agent_slot(cid):
            bus.publish(job_id, {"type": "node_status", "node_id": cid, "status": "running"})
            db = await get_db()
            try:
                final, stop = "", None
                # leaves run the loop in the guest too (run_agent_turn). They are
                # nested (the job's Budget is in scope), so they reuse the single
                # workspace copy run_job primed up front — see run_job below.
                async for ev in run_agent_turn(cid, node.system_prompt(),
                                               [{"role": "user", "content": task}],
                                               tools=node.tools, self_check=False,
                                               max_iterations=cap,
                                               active_project=project,
                                               on_tool_call=db_tool_sink(db, cid)):
                    if ev["type"] in ("token", "tool"):
                        bus.publish(job_id, {**ev, "node_id": cid})
                    elif ev["type"] == "final":
                        final, stop = ev["content"], ev.get("stop")
                rounds, ended = await agents_run.turn_outcome(db, cid, stop, final)
            finally:
                await db.close()
        # a part is done when its files are in the project: until then they exist only
        # in the box, and a sibling's command can take that down
        from . import runtime
        await flush_workspace(runtime.work_key.get() or project, cid, lost_raises=True)
        return final or "", rounds, ended, cap

    bus.publish(job_id, {"type": "node_status", "node_id": cid, "status": "queued"})
    out = await once_more(attempt, cut_off)
    if not out[0].strip():
        raise RuntimeError("it ended without an answer")
    return out


async def _spawn(pieces: list[dict], *, job_id: str, cid: int, project: str, depth: int,
                 budget: _Budget) -> tuple[list, list]:
    """Open a child node per piece, as many as the fan-out and the job's node
    budget allow. Returns ([(child id, piece)], [pieces with no place])."""
    children = []
    db = await get_db()
    try:
        for piece in pieces[:MAX_FANOUT]:
            if not budget.take():
                break
            child = await _open_child(db, cid, job_id, project, piece["kind"], piece["title"])
            bus.publish(job_id, {
                "type": "node_spawned", "node_id": child, "parent_id": cid,
                "kind": piece["kind"], "title": piece["title"], "depth": depth + 1})
            children.append((child, piece))
    finally:
        await db.close()
    return children, pieces[len(children):]


async def run_node(*, job_id: str, cid: int, kind: str, brief: str, project: str,
                   depth: int, budget: _Budget, leaf_tools,
                   parent_summary: str = "", max_rounds: int | None = None,
                   spent: list | None = None, title: str = "",
                   failed: list | None = None) -> dict:
    """Run one node. Returns {"cid","kind","status","output","rollup"}, status
    done or failed. `max_rounds` is the round cap of a worker (default
    settings.temp_agent_default_rounds); `spent` collects (title, why) for every
    worker whose loop did not end on its own answer and `failed` {"title",
    "reason"} for every part that returned nothing, so run_job can say both in
    the job's rollup."""
    title = title or brief[:60]
    stopped = None      # why this node's loop ended without an answer, if it did
    missing: list = []  # the parts under this node that returned nothing
    try:
        bus.publish(job_id, {"type": "node_status", "node_id": cid, "status": "planning"})
        children: list = []
        if kind in ("head", "leader") and depth < MAX_DEPTH and budget.remaining() > 0:
            files = await asyncio.to_thread(_project_files, project) if project else ""
            with billed(cid):
                pieces = await _decompose(brief, kind, **({"files": files} if files else {}))
            if pieces:
                # none left when a sibling took the last node while this one was
                # planning: it then does the work itself
                children, unplaced = await _spawn(pieces, job_id=job_id, cid=cid, project=project,
                                                  depth=depth, budget=budget)
                if children:
                    missing += [{"title": p["title"], "reason":
                                 "not started, the team was at its size limit"} for p in unplaced]

        if children:
            # run them in parallel — this is the tree lighting up live
            bus.publish(job_id, {"type": "node_status", "node_id": cid, "status": "delegating"})
            results = await asyncio.gather(*[
                run_node(job_id=job_id, cid=ccid, kind=p["kind"], brief=_brief_of(p),
                         project=project, depth=depth + 1, budget=budget,
                         leaf_tools=leaf_tools, parent_summary=brief,
                         max_rounds=max_rounds, spent=spent, title=p["title"], failed=missing)
                for ccid, p in children], return_exceptions=True)
            output, rollup_source = _assemble(children, results, missing)
        else:
            output, rounds, ended, cap = await _work(
                job_id=job_id, cid=cid, kind=kind, brief=brief, project=project,
                leaf_tools=leaf_tools, parent_summary=parent_summary, max_rounds=max_rounds)
            from . import agents_run
            note = agents_run.stop_note({"ended": ended, "rounds": rounds, "cap": cap})
            if note:
                stopped = note[0].rstrip(":")
                if spent is not None:
                    spent.append((title[:60], stopped, ended == "cap"))
            rollup_source = output

        bus.publish(job_id, {"type": "node_status", "node_id": cid, "status": "summarizing"})
        with billed(cid):
            rollup = await _rollup(brief, rollup_source)
        if stopped:
            rollup = f"({stopped})\n{rollup}"       # a summary must not read as a finished job
        if missing:
            rollup += _failed_note(missing)
        db = await get_db()
        try:
            await db.execute("UPDATE conversations SET rollup = ? WHERE id = ?", (rollup, cid))
            await db.commit()
        finally:
            await db.close()
        await _keep(project, job_id, cid, kind, rollup, "" if children else output)
        bus.publish(job_id, {"type": "node_done", "node_id": cid, "rollup": rollup})
        return {"cid": cid, "kind": kind, "status": "done", "output": output, "rollup": rollup}
    except asyncio.CancelledError:
        await settle_rollup(cid, STOPPED)        # a stop must not leave it "running"
        raise
    except Exception as e:  # noqa: BLE001 — a node failure must not kill siblings
        # the parts of a node that has only failures are the failure
        why = str(e) if isinstance(e, _AllFailed) else reason_of(e)
        if not isinstance(e, _AllFailed):
            missing.append({"title": title, "reason": why})
        bus.publish(job_id, {"type": "error", "node_id": cid, "message": why})
        await settle_rollup(cid, f"error: {why}")
        return {"cid": cid, "kind": kind, "status": "failed", "output": "",
                "rollup": f"error: {why}"}
    finally:
        if failed is not None:
            failed += missing


def _assemble(children: list, results: list, missing: list) -> tuple[str, str]:
    """(the children's work joined, what this node's rollup is made from). Every
    child gets an equal share of the summary's source, under its own name, and a
    child that failed is there as a failure. Children that were stopped one by
    one are added to `missing`; failed ones put themselves there."""
    share = ROLLUP_SOURCE_CHARS // len(children)
    outputs, parts, ok = [], [], 0
    for (_, piece), r in zip(children, results):
        name = clip(piece["title"], 120)
        if isinstance(r, BaseException):
            why = "it was stopped" if isinstance(r, asyncio.CancelledError) else reason_of(r)
            missing.append({"title": piece["title"], "reason": why})
            parts.append(f"## {name}: FAILED\n{why}")
        elif r.get("status") == "failed":
            parts.append(f"## {name}: FAILED\n{clip(r['rollup'], share - 150)}")
        else:
            ok += 1
            outputs.append(r["output"])
            parts.append(f"## {name}\n{clip(r['rollup'], share - 150)}")
    if not ok:
        raise _AllFailed(f"every part of this work failed:\n{_lines_of(missing)}")
    return "\n\n".join(outputs), "\n\n".join(parts)


async def _keep(project: str, job_id: str, cid: int, kind: str, rollup: str,
                report: str) -> None:
    """The node's file under runs/<job>/: its rollup and, when that is shorter
    than the work, the whole report (nothing else keeps it). Best-effort: a file
    that cannot be written, say because the secret check refused it, does not
    undo finished work."""
    if not project:
        return
    text = rollup
    if report.strip() and report.strip() not in rollup:
        text += f"\n\n---\n\n# Full report\n\n{report.strip()}\n"
    try:
        await apply_write(project, f"runs/{job_id}/{cid}-{kind}.md", text.encode())
    except Exception as e:  # noqa: BLE001
        bus.publish(job_id, {"type": "node_status", "node_id": cid, "status": "summarizing",
                             "note": f"its report file was not written: {reason_of(e)}"})


async def settle_lost_heads() -> int:
    """At boot: no job can be live yet, so a node still without a result lost its
    run to the restart (ROBUST-22). Say so, instead of leaving a Runs row and a
    chat JobTree "running" for good. A job's nodes are finished by a rollup; an
    agent or scheduled run by its last message, so a lost one gets the row a
    failed turn leaves, dated to when it was last heard of. Returns how many it
    settled."""
    db = await get_db()
    try:
        cur = await db.execute(
            "UPDATE conversations SET rollup = ? WHERE rollup IS NULL "
            "AND kind IN ('head', 'leader', 'subagent', 'scout', 'reader')", (LOST,))
        runs = await db.execute(
            "INSERT INTO messages (conversation_id, role, content, created_at) "
            "SELECT c.id, 'assistant', ?, COALESCE((SELECT MAX(m.created_at) FROM messages m "
            "  WHERE m.conversation_id = c.id), c.started_at) FROM conversations c "
            "WHERE c.kind IN ('agent', 'scheduled') AND c.rollup IS NULL AND NOT EXISTS ("
            "  SELECT 1 FROM messages m WHERE m.conversation_id = c.id AND m.role = 'assistant')",
            (f"{FAILED_TURN_PREFIX} {LOST})",))
        await db.commit()
        return cur.rowcount + runs.rowcount
    finally:
        await db.close()


async def settle_rollup(cid: int, rollup: str) -> None:
    """A node that did not finish still ends with a rollup (ROBUST-22): the chat
    reload marks a head `running` while its rollup is NULL. Best-effort, and
    never over a rollup the node already wrote."""
    try:
        db = await get_db()
        try:
            await db.execute("UPDATE conversations SET rollup = ? WHERE id = ? "
                             "AND rollup IS NULL", (rollup, cid))
            await db.commit()
        finally:
            await db.close()
    except Exception:  # noqa: BLE001 — teardown persistence is best-effort
        pass


async def _write_rollup(cid: int, rollup: str) -> None:
    db = await get_db()
    try:
        await db.execute("UPDATE conversations SET rollup = ? WHERE id = ?", (rollup, cid))
        await db.commit()
    finally:
        await db.close()


@contextlib.asynccontextmanager
async def job_workspace(project: str | None, *, top_level: bool):
    """Hold the project's guest workspace for a whole job.

    The leaves of a job are NESTED turns (the job's Budget is in scope), so
    run_agent_turn never pushes a workspace for them — somebody has to. A
    top-level job pins the project's box, primes one copy every concurrent leaf
    reuses, and reconciles the shared write buffer at the end; a nested job (under
    a guest chat that already pushed and will pack) does neither. A box that will
    not start, files that do not arrive and edits that cannot come back all fail
    the job with the reason: a worker without its files reports "done" with
    nothing done. Shared by the funnel and the explicit plan runner (plan.py)."""
    if not (top_level and project):
        yield
        return
    from .vm.guest_turn import hold_workspace

    def waiting(why: str) -> None:
        # the operation's id is the job's (run_job, plan.run_plan)
        if job_id := budget_mod.active_op_id.get():
            bus.publish(job_id, {"type": "waiting", "node_id": None, "reason": why})
    async with hold_workspace(project, on_wait=waiting):
        yield


async def flush_workspace(project: str | None, cid: int | None = None, *,
                          timeout: float = 60, lost_raises: bool = False) -> bool:
    """Pull the shared guest write buffer home NOW (PLANS-02). A plan's items
    write into the one guest copy, and the buffer only came home when the last
    holder of the workspace let go, i.e. when the orchestrator's own turn ended:
    until then git_status, the Workspace and Plan panels and the review flags saw
    an empty project, and a guest crash or scrub lost every file. Idempotent (the
    guest's pull does not clear the buffer, applying it again is a no-op), and a
    no-op unless a guest workspace is held for the project. `cid` is the turn
    the write flags should name (the item that just finished). Best-effort: a pull
    that failed is tried again later. One that never can be, because the box has
    restarted, raises BoxRestarted with `lost_raises`."""
    if not project:
        return False
    from . import runtime
    from .vm import guest_turn
    if not guest_turn._ws_holds.get(project):
        return False
    token = runtime.conversation_id.set(cid) if cid else None
    try:
        await asyncio.wait_for(guest_turn.pull_writes(project), timeout=timeout)
        return True
    except BoxRestarted:
        if lost_raises:
            raise
        return False
    except Exception:  # noqa: BLE001 — the next flush, or the turn-end pack, retries
        return False
    finally:
        if token is not None:
            runtime.conversation_id.reset(token)


def _spent_note(spent: list) -> str:
    """What the job's rollup says when workers stopped short: the summaries
    above come from partial work, and the head's own summary cannot be trusted
    to have kept that."""
    lines = [f"- {title}: {why}" for title, why, _ in spent]
    hint = (" Re-deploy with a higher max_rounds (up to "
            f"{settings.plan_item_max_iterations}) or a narrower brief."
            if any(cap for _, _, cap in spent) else "")
    return (f"\n\nNote: {len(spent)} worker(s) did not finish, so their part of "
            "this rollup is partial:\n" + "\n".join(lines) + hint)


async def run_job(job_id: str, brief: str, project: str, *,
                  leaf_tools=None, title: str = "", max_rounds: int | None = None) -> dict:
    """Open the head node, run the tree, publish job lifecycle events. Returns
    {"root_id","status","rollup","failed","usage"}: status is done or failed, and
    `failed` lists the parts that returned nothing as {"title","reason"}. A job
    with some of its work done is done, with the rest named in its rollup.
    `max_rounds` is each worker's tool-round cap (default
    settings.temp_agent_default_rounds, at most plan_item_max_iterations).
    `leaf_tools` narrows what workers get; worker_tools applies the project's
    autonomy setting whatever is passed."""
    try:
        db = await get_db()
        try:
            # parent = the turn that deployed us (durable chat-to-job link, see
            # db.launcher); owner = the agent that turn works for, which labels
            # the events. Nodes are NOT stamped with it: they run the funnel's
            # own prompts, not that agent's definition.
            launched_by, owner = await launcher(db)
            root_id = await open_conversation(
                db, project=project, title=f"[head] {(title or brief)[:60]}",
                kind="head", job_id=job_id, parent=launched_by)
            agenttree.name_later(root_id, title or brief)
        finally:
            await db.close()
    except Exception as e:
        # runs_api subscribes before this task starts — without a terminal
        # event a failure here leaves that SSE tail waiting forever
        bus.publish(job_id, {"type": "error", "node_id": None, "message": str(e)})
        bus.publish(job_id, {"type": "job_final", "job_id": job_id, "root_id": None,
                             "status": "failed", "rollup": f"error: {e}"})
        bus.close_job(job_id)
        raise

    bus.publish(job_id, {"type": "job_start", "job_id": job_id, "root_id": root_id,
                         "agent_slug": owner})
    bus.publish(job_id, {
        "type": "node_spawned", "node_id": root_id, "parent_id": None,
        "kind": "head", "title": title or brief[:60], "depth": 0,
        "agent_slug": owner})
    bus.announce_job(job_id, root_id, title or brief[:60])

    # one token budget across every node of this job (contextvar propagates into
    # the gathered child tasks). Inherit a caller's budget if there is one, else
    # create the job's own; only reset what we created.
    optok = None
    tbudget = budget_mod.current()
    if tbudget is None:
        tbudget = budget_mod.Budget(settings.max_op_input_tokens,
                                    settings.max_op_output_tokens)
        budget_mod.register(job_id, tbudget)
        optok = budget_mod.active_op_id.set(job_id)

    ncap = _Budget(MAX_NODES)
    ncap.take()  # the head itself
    spent: list = []       # workers that stopped short, for the closing note
    failed: list = []      # parts that returned nothing
    # job-scoped fetch ledger (same scheme as research): every worker in this
    # tree dedups against its siblings, and the next job starts fresh
    from . import runtime
    wtoken = runtime.web_session.set(f"job:{job_id}")

    # guest workspace: a TOP-LEVEL job (we created the budget) owns the workspace
    # lifecycle; a NESTED job (under a guest chat that already pushed + will
    # pack) reuses its parent's copy.
    result = None
    try:
        async with job_workspace(project, top_level=optok is not None):
            result = await run_node(job_id=job_id, cid=root_id, kind="head", brief=brief,
                                    project=project, depth=0, budget=ncap,
                                    leaf_tools=leaf_tools, max_rounds=max_rounds,
                                    spent=spent, title=title or brief[:60], failed=failed)
    except Exception as e:  # noqa: BLE001 — the job must end with a rollup and an end event
        # the workspace did not go in or come back: what the workers reported (if they
        # ran) stays under it, the reason belongs at the top
        why = reason_of(e)
        failed.append({"title": title or brief[:60], "reason": why})
        bus.publish(job_id, {"type": "error", "node_id": root_id, "message": why})
        rollup = f"error: {why}" + (f"\n\n{result['rollup']}" if result is not None else "")
        result = {"rollup": rollup, "status": "failed"}
        await _write_rollup(root_id, rollup)
    finally:
        runtime.web_session.reset(wtoken)
        if optok is not None:
            budget_mod.active_op_id.reset(optok)
            budget_mod.release(job_id)

    rollup, status = result["rollup"], result.get("status", "done")
    if spent:
        rollup += _spent_note(spent)
        await _write_rollup(root_id, rollup)
    bus.publish(job_id, {"type": "job_final", "job_id": job_id, "root_id": root_id,
                         "status": status, "rollup": rollup, "usage": tbudget.summary()})
    bus.close_job(job_id)
    return {"root_id": root_id, "status": status, "rollup": rollup, "failed": failed,
            "usage": tbudget.summary()}
