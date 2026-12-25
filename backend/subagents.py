"""Many agents at once: start a batch, follow it, collect what it found.

spawn_agent and spawn_temp_agent run one child and wait for it. This module runs
children beside their parent: `spawn` starts a list of them and returns their ids,
`wait` / `status` / `read` / `cancel` follow them, and a child's result has the
fixed shape of agentresults.py. The engine is the same one (agents_run._headless);
what is here is the life of a child around it.

A child's id is its conversation id, the id every other surface shows for a run.

How a child ends, and what becomes of its result:

- Its result is handed over exactly once: to the `wait` that was waiting for it,
  else to its parent's inbox, which the parent reads between two rounds.
- A chat may answer while its children work. They go on, and their results wait in
  the chat's inbox for its next message.
- A run nobody will talk to again (an agent, a plan item, a schedule) is not over
  until its children are: it waits for them after its last answer and hands their
  results back with it (`join`). So is an incognito chat's spawn: it always waits.
- Stopping a run stops everything under it (`stop`, through the stop endpoints'
  broker.cancel_conversations).
- A restart ends every run. settle_lost says so on each of them, and to the chats
  that were waiting.

Every child draws on its parent's budget through its own Share, starts as tainted
as its parent was at the spawn, and passes its own taint on when it is read.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from dataclasses import dataclass, field

from . import agentresults, agentslots, bus, runtime
from .agent import budget as budget_mod
from .config import settings
from .db import get_db
from .vm import boxes, broker
from .vm import turn as vm_turn

log = logging.getLogger("cntrl.subagents")

OVER = ("done", "partial", "failed", "stopped")
WITH_PARENT = "it was stopped with the agent that started it"
MAX_WAIT_S = 3600
MIN_SECONDS, MAX_SECONDS = 10, 6 * 3600
NUDGE_AT = 0.8            # of the time or the tokens: "wrap up"
KEEP_DONE = 500           # finished children remembered; the rest is in agent_runs
RESULT_ROOM = 10_500      # of the 12,000 characters a tool result may have
TICK_S, NEWS_S, BEAT_S = 1.0, 2.0, 15.0
SETTLE_S = 20             # how long a run waits for the agents it stopped to wind up
POSTING = 0               # Child.mail while its row is being written


class Share(budget_mod.Budget):
    """One child's part of its parent's budget: what it spends counts against both,
    and it is over when either is. `cap` 0 = no limit of its own."""

    def __init__(self, parent: budget_mod.Budget, cap: int = 0):
        super().__init__(parent.max_input, parent.max_output)
        self.parent, self.cap = parent, cap

    def add(self, usage: dict, cache_weight: float | None = None) -> None:
        super().add(usage, cache_weight)
        self.parent.add(usage, cache_weight)

    def used(self) -> int:
        return int(self.charged_input) + self.output_tokens

    def capped(self) -> bool:
        return bool(self.cap) and self.used() >= self.cap

    def over(self) -> bool:
        return self.capped() or self.parent.over()

    def summary(self) -> str:
        if self.capped():
            return f"its own share of {self.cap:,} tokens"
        return self.parent.summary()


@dataclass(eq=False)
class Child:
    cid: int
    parent: int
    above: frozenset              # every conversation over it, its parent included
    batch: str
    name: str
    agent: dict                   # the definition it runs as
    task: str
    shared: str                   # the text its siblings get too
    project: str | None
    schema: dict | None
    seconds: int                  # its time limit, from when it starts working
    budget: Share
    taint: broker.Detached
    copy_key: str | None = None   # its own copy of the project (agentcopies.py)
    copy_base: str | None = None
    actor: str | None = None      # who started the chat turn at the top (chat._turn_actors)
    state: str = "queued"
    why: str | None = None
    doing: str = ""
    calls: int = 0
    started: float | None = None
    ended: float | None = None
    result: dict | None = None
    runner: asyncio.Task | None = None
    placed: asyncio.Event = field(default_factory=asyncio.Event)   # has its box, or waits for it
    stopping: bool = False
    limit: str | None = None      # the limit of its own that ended it
    waiters: int = 0              # calls waiting for it now
    collected: bool = False       # its result has been handed over
    mail: int | None = None       # ...or is this row in its parent's inbox (or POSTING)
    done: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def op(self) -> str:
        return f"guest:{self.cid}"

    @property
    def over(self) -> bool:
        return self.done.is_set()

    def saw(self, ev: dict) -> None:
        """What it is doing now, from its own events. The arguments of a child that
        has read untrusted content are not shown: a status line is not worth
        tainting whoever asked for it."""
        kind = ev.get("type")
        if kind == "tool":
            self.calls += 1
            args = "" if broker.op_tainted(self.op) else _brief(ev.get("args"))
            self.doing = f"{ev.get('name')}{' ' + args if args else ''}"
        elif kind == "tool_result":
            self.doing = "thinking"
        elif kind == "waiting":
            self.doing = ev["reason"] if ev.get("reason") else (
                "waiting for its own agents" if "for" in ev else "thinking")

    def stop(self, why: str | None) -> bool:
        if self.over or self.stopping:
            return False
        self.stopping, self.why = True, why
        if self.runner is not None:
            self.runner.cancel()
        return True


_kids: dict[int, Child] = {}
# every headless run in flight, a batch child or not: conversation id -> its task
# (None for one whose own endpoint stops it)
_runs: dict[int, asyncio.Task | None] = {}
_stopped: dict[int, str | None] = {}          # why a run of _runs is being stopped
_crews: set[asyncio.Task] = set()
_later: set[asyncio.Task] = set()
_watchers: set[asyncio.Future] = set()


def reset_for_tests() -> None:
    for c in (_kids, _runs, _stopped, _crews, _later, _watchers):
        c.clear()


def _background(coro) -> None:
    t = asyncio.create_task(coro)
    _later.add(t)
    t.add_done_callback(_later.discard)


def _brief(args) -> str:
    if not isinstance(args, dict):
        return ""
    for k in ("command", "path", "query", "url", "task", "code"):
        if isinstance(args.get(k), str) and args[k].strip():
            return " ".join(args[k].split())[:60]
    return ""


def _took(seconds: float) -> str:
    s = int(seconds)
    return f"{s}s" if s < 60 else f"{s // 60}m{s % 60:02d}s"


# --- the row of a run (agent_runs), for every headless run ------------------------------

async def run_started(db, cid: int, task: asyncio.Task | None = None) -> None:
    _runs[cid] = task
    vm_turn.keep_live(cid)
    with _advisory("start", cid):
        await db.execute(
            "INSERT INTO agent_runs (conversation_id, parent_id, status) "
            "SELECT id, parent_conversation_id, 'running' FROM conversations WHERE id = ? "
            "ON CONFLICT(conversation_id) DO UPDATE SET status = 'running'", (cid,))
        await db.commit()


async def run_ended(db, cid: int, status: str, why: str | None = None, *,
                    tainted: bool = False) -> None:
    """How the run ended. Its transcript says so too (agents_run.settle): that is
    where the agents view and the run's own page look."""
    with _advisory("end", cid):
        await db.execute(
            "UPDATE agent_runs SET status = ?, why = ?, tainted = MAX(tainted, ?), "
            "ended_at = datetime('now') WHERE conversation_id = ?",
            (status, why, int(tainted), cid))
        await db.commit()


def run_gone(cid: int) -> None:
    """The run's task is at its end. (Idempotent: a run that never got to
    run_started has nothing to undo.)"""
    if cid in _runs:
        del _runs[cid]
        _stopped.pop(cid, None)
        vm_turn.let_go(cid)


@contextlib.contextmanager
def _advisory(what: str, cid: int):
    """The row is a record of the run, not a part of it: never worth failing one."""
    try:
        yield
    except Exception as e:  # noqa: BLE001
        log.warning("could not record the %s of run %s: %s: %s", what, cid,
                    type(e).__name__, e)


# --- stopping ---------------------------------------------------------------------------

def stop(ids, why: str | None = None) -> int:
    """End the runs of these conversations and every child under them; `ids` None =
    all of them. Returns how many it told to end. Each one settles its own
    transcript, and a parent that was waiting for it gets a result saying so."""
    n = 0
    for kid in list(_kids.values()):
        if ids is None or kid.cid in ids:
            n += kid.stop(why)
        elif kid.above & set(ids):
            n += kid.stop(why or WITH_PARENT)
    for cid, task in list(_runs.items()):
        if (ids is None or cid in ids) and cid not in _kids and task is not None \
                and not task.done() and cid not in _stopped:
            _stopped[cid] = why
            task.cancel()
            n += 1
    return n


def stop_children(cid: int) -> int:
    """The run `cid` is over before its time: nobody is left to read them."""
    return sum(k.stop(WITH_PARENT) for k in list(_kids.values()) if cid in k.above)


def left_at_work(ids=None, actor: str | None = None) -> list[int]:
    """The agents still at work for a chat that has answered: no turn or run above
    them is there to be stopped in their place. Optionally only those among `ids`,
    or under a turn that `actor` started."""
    from . import agents_run, chat
    busy = {*chat._active_turns, *agents_run._active_runs, *_runs,
            *(k.cid for k in _kids.values() if not k.over)}
    return sorted(k.cid for k in _kids.values()
                  if not k.over and not k.stopping and not k.above & busy
                  and (ids is None or k.cid in ids) and actor in (None, k.actor))


def _actor(above) -> str | None:
    from . import chat
    return next((a for c in above
                 if (a := _kids[c].actor if c in _kids else chat._turn_actors.get(c))), None)


def stop_reason(cid: int) -> str | None:
    """Why a run is being cancelled, for its transcript; None = the operator."""
    kid = _kids.get(cid)
    return (kid.limit or kid.why) if kid is not None else _stopped.get(cid)


# --- spawning ----------------------------------------------------------------------------

_FIELDS = ("task", "agent", "prompt", "label", "model", "max_rounds", "timeout",
           "isolation", "result", "max_tokens")
_PLAIN_ROLE = "You are a capable worker with one task. Do it, check it, report the outcome."
_ISOLATION = {"": False, "shared": False, "none": False,
              "copy": True, "own": True, "own copy": True, "isolated": True, "worktree": True}


def _whole(v, low: int, high: int) -> int | None:
    """A number in range, clamped; None when it is not a number."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return None if isinstance(v, bool) else max(low, min(n, high))


def _spec(raw) -> tuple[dict, list[str]]:
    """One task of a batch, checked: (spec, what is wrong with it). Everything is
    checked before anything starts, so a typo in task 7 does not leave six running."""
    from fastapi import HTTPException

    from . import agents_run, providers
    if isinstance(raw, str):
        raw = {"task": raw}
    if not isinstance(raw, dict):
        return {}, ["must be an object with a `task`"]
    raw = {k: v for k, v in raw.items() if v is not None}
    bad = []
    odd = [k for k in raw if k not in _FIELDS]
    if odd:
        bad.append(f"unknown field {', '.join(map(repr, odd))} (it takes {', '.join(_FIELDS)})")
    task = str(raw.get("task") or "").strip()
    if not task:
        bad.append("needs a `task`")
    model = raw.get("model")
    if model:
        try:
            model = providers.checked(str(model))
        except providers.ProviderError as e:
            bad.append(str(e))
    rounds = raw.get("max_rounds")
    if rounds is not None and _whole(rounds, 1, 10**6) is None:
        bad.append("max_rounds must be a number")
    label = str(raw.get("label") or "").strip()[:40]
    slug, agent = str(raw.get("agent") or "").strip(), None
    if slug and raw.get("prompt"):
        bad.append("give `agent` (a saved agent) or `prompt` (a role you write), not both")
    if slug:
        try:
            agent = agents_run._read(slug)
        except HTTPException:
            bad.append(f"no agent named {slug!r} (leave `agent` out for a disposable one)")
        else:
            if rounds:
                agent = {**agent, "max_iterations": agents_run.clamp_rounds(
                    rounds, settings.subagent_max_iterations)}
            label = label or agent["name"]
    else:
        agent = agents_run._temp_agent_def(str(raw.get("prompt") or _PLAIN_ROLE), False,
                                           label, rounds, batch=True)
    if model and agent is not None:
        agent = {**agent, "model": model, "base_url": ""}
    schema = None
    if raw.get("result") is not None:
        schema, err = agentresults.normalize_schema(raw["result"])
        if err:
            bad.append(err)
    iso = str(raw.get("isolation") or "").strip().lower()
    if iso not in _ISOLATION:
        bad.append("isolation is \"shared\" (the default) or \"copy\"")
    seconds = _whole(raw.get("timeout") or settings.agents_run_seconds, MIN_SECONDS, MAX_SECONDS)
    if seconds is None:
        bad.append("timeout is a number of seconds")
    tokens = _whole(raw.get("max_tokens") or 0, 0, 10**12)
    if tokens is None:
        bad.append("max_tokens is a number")
    return {"task": task, "agent": agent, "label": label, "schema": schema,
            "own_copy": _ISOLATION.get(iso, False), "seconds": seconds or 0,
            "tokens": tokens or 0}, bad


async def _above(db, cid: int) -> frozenset:
    """`cid` and every conversation over it."""
    async with db.execute(
            "WITH RECURSIVE up(id) AS (SELECT ? UNION SELECT c.parent_conversation_id "
            "FROM conversations c JOIN up ON c.id = up.id "
            "WHERE c.parent_conversation_id IS NOT NULL) SELECT id FROM up", (cid,)) as cur:
        return frozenset(r["id"] for r in await cur.fetchall())


async def spawn(tasks, context: str = "", wait_for_all: bool = False) -> str:
    from fastapi import HTTPException

    from . import agentcopies, agents_run, worktrees
    refused = agents_run.too_deep()
    if refused:
        return refused
    parent, op = runtime.conversation_id.get(), budget_mod.active_op_id.get()
    if parent is None:
        return "error: agents are started from inside a turn, and this call has none."
    if isinstance(tasks, (dict, str)):
        tasks = [tasks]
    if not isinstance(tasks, list) or not tasks:
        return "error: `tasks` is a list with one entry per agent, e.g. [{\"task\": \"...\"}]."
    if len(tasks) > settings.agents_max_batch:
        return (f"error: {len(tasks)} tasks is over the limit of {settings.agents_max_batch} "
                "agents a call. Nothing was started.")
    specs, bad = [], []
    for i, raw in enumerate(tasks, 1):
        spec, wrong = _spec(raw)
        specs.append(spec)
        bad += [f"task {i}: {w}" for w in wrong]
    db = await get_db()
    opened: list[int] = []
    try:
        above = await _above(db, parent)
        for i, spec in enumerate(specs, 1):
            if bad:
                break
            try:
                spec["project"] = await agents_run.resolve_run_project(db, spec["agent"])
            except HTTPException as e:
                bad.append(f"task {i}: {e.detail}")
                continue
            if spec["own_copy"] and not spec["project"]:
                bad.append(f"task {i}: isolation \"copy\" needs a project to copy, and none "
                           "is loaded")
        if bad:
            return "error: nothing was started:\n" + "\n".join(f"- {b}" for b in bad)
        root = min(above)              # a parent's row is always older than its child's
        open_ = sum(1 for k in _kids.values() if not k.over and root in k.above)
        if open_ + len(specs) > settings.agents_max_open:
            return (f"error: {open_} agents under this chat have not finished, and "
                    f"{len(specs)} more is over the limit of {settings.agents_max_open}. "
                    "Nothing was started: wait for some, or cancel some.")
        batch = uuid.uuid4().hex[:12]
        bases: dict[str, str] = {}
        for spec in specs:
            slug = spec["project"]
            if spec["own_copy"] and slug not in bases:
                try:
                    bases[slug] = await agentcopies.base(_workplace(slug), slug, batch)
                except Exception as e:  # noqa: BLE001 — told to the model, nothing has started
                    return f"error: could not copy {slug}: {e}. Nothing was started."
        # incognito leaves nothing behind, and a child that outlives the turn would
        wait_for_all = wait_for_all or bool(runtime.ephemeral.get())
        money = budget_mod.current() or budget_mod.Budget(
            settings.max_op_input_tokens, settings.max_op_output_tokens)
        dirty = broker.op_tainted(op) if op else False
        kids = []
        for i, spec in enumerate(specs, 1):
            agent, slug = spec["agent"], spec["project"]
            name = spec["label"] or f"agent {i}"
            key = worktrees.work_key(slug, batch, f"i{i}") if spec["own_copy"] else None
            task = f"{spec['task']}\n\n{agentresults.ask(spec['schema'])}"
            cid, _ = await agents_run._open_run(
                db, agent, task, active=slug,
                title=f"[{name}] " + " ".join(spec["task"].split())[:40])
            opened.append(cid)
            await db.execute(
                "INSERT INTO agent_runs (conversation_id, parent_id, batch, name, status, "
                "tainted, copy_key, copy_base, copy_state) VALUES (?,?,?,?,'queued',?,?,?,?)",
                (cid, parent, batch, name, int(dirty), key, bases.get(slug) if key else None,
                 "working" if key else None))
            await db.commit()
            kids.append(Child(
                cid=cid, parent=parent, above=above, batch=batch, name=name, agent=agent,
                task=task, shared=context or "", project=slug, schema=spec["schema"],
                seconds=spec["seconds"], budget=Share(money, spec["tokens"]),
                taint=broker.Detached(tainted=dirty, nav=broker._nav_tainted.get(op),
                                      box=boxes.turn_key(slug, parent, op,
                                                         runtime.artifact_slug.get())),
                copy_key=key, copy_base=bases.get(slug) if key else None,
                actor=_actor(above)))
        opened.clear()
    finally:
        for cid in opened:             # cut off half way: say so on the ones already open
            await agents_run.settle(db, cid, RuntimeError(
                "it was never started: the spawn was cut off"))
        await db.close()
    for kid in kids:
        _kids[kid.cid] = kid
        vm_turn.keep_live(kid.cid)
    ready = asyncio.Event()
    crew = asyncio.create_task(_crew(kids, ready))
    _crews.add(crew)
    crew.add_done_callback(_crews.discard)
    try:
        await ready.wait()
        if wait_for_all:
            async with agentslots.parked(op):
                return await _collect(parent, kids, seconds=None,
                                      patient=bool(runtime.ephemeral.get()))
    except asyncio.CancelledError:
        for kid in kids:
            kid.stop(WITH_PARENT)
        raise
    lines = [f"Started {len(kids)} agent{'' if len(kids) == 1 else 's'}:"]
    lines += [f"  {k.cid} \"{k.name}\"" + (" (its own copy)" if k.copy_key else "") for k in kids]
    lines.append("They work while you go on. Results come to you between your rounds as each "
                 "one ends; action \"wait\" waits for them.")
    return "\n".join(lines)


def _workplace(project: str | None) -> str | None:
    """Where the running turn's files of `project` are: its own copy, or the project."""
    from . import worktrees
    key = runtime.work_key.get()
    return key if key and worktrees.project_of(key) == project else project


# --- running --------------------------------------------------------------------------------

_doors: dict[str, list] = {}         # key -> [lock, how many are in or at it]


@contextlib.asynccontextmanager
async def _workspace(key: str | None):
    """Hold the guest's copy of `key` for as long as this lasts. A child's turn is a
    nested one and never brings the files itself, and its parent, who did, may be
    gone before it. One at a time through the door: the first in ships the copy,
    and the next must not start before it is there."""
    if not key:
        yield
        return
    from . import orchestrator
    ws = orchestrator.job_workspace(key, top_level=True)
    door = _doors.setdefault(key, [asyncio.Lock(), 0])
    door[1] += 1
    try:
        async with door[0]:
            await ws.__aenter__()
        try:
            yield
        finally:
            await ws.__aexit__(None, None, None)
    finally:
        door[1] -= 1
        if not door[1]:
            _doors.pop(key, None)


@contextlib.asynccontextmanager
async def _box(kid: Child):
    """Hold the child's box from before it queues to work until it is over. The turn
    that spawned it may be gone by then, and a box nobody is bound to is stopped, or
    handed to whoever needs room. Waiting for one is the child's wait, not its
    parent's (`placed`), and takes no slot."""
    key, op = kid.taint.box, f"job:agent-{kid.cid}"
    if not key or not boxes.enabled():
        yield
        return
    async with contextlib.aclosing(boxes.turn_box(key)) as room:
        async for what, got in room:
            if what == "box":
                boxes.bind_op(op, got, key)          # no await between the two
            else:
                kid.doing = got
                vm_turn.say_queued(kid.cid, got)
                kid.placed.set()
    kid.doing = ""
    try:
        yield
    finally:
        boxes.unbind_op(op)


async def _crew(kids: list[Child], ready: asyncio.Event) -> None:
    """One batch, from its first child to its last. Brings home what the children
    write while they work: the turn that would have done it may be over."""
    shared = sorted({_workplace(k.project) for k in kids if k.project and not k.copy_key})
    from . import orchestrator
    try:
        for k in kids:
            k.runner = asyncio.create_task(_drive(k))
        # the parent's turn goes on (and may end) once each has hold of its box and
        # its files, or has to wait for a box
        for k in kids:
            await k.placed.wait()
        ready.set()
        left = {k.runner for k in kids}
        while left:
            _, left = await asyncio.wait(left, timeout=settings.turn_flush_seconds or None)
            for key in shared if left else ():
                await orchestrator.flush_workspace(key)
    except Exception as e:  # noqa: BLE001 — the children must end with a reason, not hang
        log.exception("batch %s", kids[0].batch)
        for k in kids:
            if k.runner is None:
                await _finish(k, None, f"it could not be started: {type(e).__name__}: {e}")
    finally:
        ready.set()
    _forget_old()
    await _tell_operator(kids)


async def _tell_operator(kids: list[Child]) -> None:
    """The chat that started them has answered without their results: whoever walked
    away is told once, for the batch, on the channel that announces any finished
    run. A turn still going on may read them yet, so its end comes first."""
    parent = kids[0].parent
    while any(e.conversation_id == parent for e in broker.live_turns()):
        if all(k.collected for k in kids):
            return
        await asyncio.sleep(NEWS_S)
    await _read_in_mail(kids)
    if parent in _runs or all(k.collected for k in kids):
        return
    from . import agents_run
    bad = [k for k in kids if k.state in ("failed", "stopped")]
    n = len(kids)
    bus.publish(agents_run.NOTICE_CHAN, {
        "type": "agent_run_done", "conversation_id": parent,
        "agent": f"{n} agent{'' if n == 1 else 's'}", "slug": None,
        "project": kids[0].project, "ok": not bad,
        "error": f"{len(bad)} of {n} did not finish" if bad else None,
        "took": agents_run._human_secs(max(k.ended or 0 for k in kids)
                                       - min(k.started or k.ended or 0 for k in kids)),
        "summary": "Their results are in the chat: it reads them at your next message."})


def _forget_old() -> None:
    over = [c for c, k in _kids.items() if k.over]
    for c in sorted(over, key=lambda c: not _kids[c].collected)[:max(0, len(over) - KEEP_DONE)]:
        del _kids[c]


async def _drive(kid: Child) -> None:
    """One child, from its place in the queue to its result."""
    from . import agentcopies, agents_run
    res, err, lost = None, None, False
    # its own context: everything set here is seen by this child and what it starts
    runtime.spawn_depth.set(runtime.spawn_depth.get() + 1)
    budget_mod.active_budget.set(kid.budget)       # for when the parent's op is gone
    budget_mod.register(kid.op, kid.budget)
    try:
        if kid.stopping:                # before it had a task to cancel
            raise asyncio.CancelledError
        # the box, then the files it shares with its siblings (each of them holds them, so
        # they are there from the first to the last), and a slot only after both
        async with _box(kid), _workspace(None if kid.copy_key else _workplace(kid.project)):
            kid.placed.set()
            async with agentslots.held(kid.op, budget_mod.active_op_id.get() or kid.op,
                                       lambda why: vm_turn.say_queued(kid.cid, why)):
                kid.started, kid.state = time.monotonic(), "running"
                if kid.copy_key:
                    await agentcopies.create(kid.project, kid.batch, kid.copy_key, kid.copy_base)
                async with _workspace(kid.copy_key):
                    run = asyncio.create_task(agents_run._run_headless(
                        kid.agent, kid.task, kid.project, opened=(kid.cid, kid.project),
                        shared=kid.shared, detached=kid.taint, on_event=kid.saw,
                        check=agentresults.checker(kid.schema),
                        **({"work_key": kid.copy_key} if kid.copy_key else {})))
                    try:
                        await _watch(kid, run)
                    finally:
                        if not run.done():
                            run.cancel()
                            await asyncio.wait({run})
                        if not await agentcopies.bring_home(kid.copy_key):
                            lost = True
                    if not run.cancelled():
                        res = run.result()
    except asyncio.CancelledError:
        pass                    # stop(): the only one who cancels this, and only once
    except Exception as e:  # noqa: BLE001 — a child that dies is a result, not a crash
        log.warning("agent %s (%s) failed: %s: %s", kid.cid, kid.name, type(e).__name__, e)
        err = str(e) or repr(e)
    finally:
        kid.placed.set()
        budget_mod.release(kid.op)
    if lost and err is None:
        kid.limit = kid.limit or "its last changes could not be fetched from the box"
    await _finish(kid, res, err)


async def _watch(kid: Child, run: asyncio.Task) -> None:
    """Wait for the run, within its limits. The clock starts when it has its slot,
    so a long queue does not eat a short limit."""
    nudged = False
    while True:
        await asyncio.wait({run}, timeout=TICK_S)
        if run.done():
            return
        spent = (time.monotonic() - kid.started) / kid.seconds
        if spent >= 1:
            kid.limit = f"its time limit of {_took(kid.seconds)} ran out"
            run.cancel()
            await asyncio.wait({run})
            return
        used = kid.budget.used() / kid.budget.cap if kid.budget.cap else 0
        if not nudged and max(spent, used) >= NUDGE_AT:
            nudged = True
            what = "time" if spent >= used else "tokens"
            await _nudge(kid, (
                f"[limit] You have used {int(max(spent, used) * 100)}% of the {what} you were "
                "given. Stop exploring: finish the step you are on and give your final answer "
                "now, with what is left in open_problems."))


async def _nudge(kid: Child, text: str) -> None:
    from . import agentmsg
    with _advisory("nudge", kid.cid):
        await agentmsg.note(to=kid.cid, sender=kid.parent, label="cntrl", body=text)


def _outcome(kid: Child, res: dict | None, err: str | None) -> tuple[str, str | None]:
    if err is not None:
        return "failed", err
    ended = (res or {}).get("ended")
    if kid.limit:
        return "partial", kid.limit
    if res is None or ended == "stopped":
        return "stopped", kid.why or "it was stopped by the operator"
    if ended == "budget":
        return "partial", ("its share of the token budget is spent" if kid.budget.capped()
                           else "the token budget it shares with you is spent")
    if ended == "cap":
        return "partial", f"it ran out of rounds ({res.get('cap')})"
    if ended == "dead_end":
        return "partial", "its tool calls kept failing"
    return "done", None


async def _finish(kid: Child, res: dict | None, err: str | None) -> None:
    """Write its result down, then hand it over. Whatever goes wrong in here, the
    child ends: a parent is waiting for it."""
    kid.ended = time.monotonic()
    status, why = _outcome(kid, res, err)
    result = {"id": kid.cid, "name": kid.name, "status": status, "why": why}
    try:
        # stopped, it told its own agents to stop: what they did is part of what it did,
        # and they may be working in the copy that is about to be put away
        await _until([k for k in _kids.values() if kid.cid in k.above], seconds=SETTLE_S)
        from . import agentcopies
        db = await get_db()
        try:
            async with db.execute("SELECT status FROM agent_runs WHERE conversation_id = ?",
                                  (kid.cid,)) as cur:
                row = await cur.fetchone()
            if row and row["status"] == "queued":       # it never got as far as its first turn
                from . import agents_run
                await agents_run.settle(db, kid.cid, RuntimeError(why) if status == "failed"
                                        else asyncio.CancelledError())
            final = (res or {}).get("final") or await agentresults.last_words(db, kid.cid)
            claimed = agentresults.claims(final, kid.schema)
            wrong = claimed.pop("errors", None)
            if wrong and status == "done":
                status, why = "partial", "its result does not match the schema: " + "; ".join(wrong)
                result.update(status=status, why=why[:400])
            facts = await agentresults.recorded(db, kid.cid)
            facts["seconds"] = round(kid.ended - kid.started) if kid.started else 0
            facts["tokens"] = kid.budget.input_tokens + kid.budget.output_tokens
            result.update(recorded=facts, claimed=claimed, report_chars=len(final))
            if kid.copy_key:
                changes = await agentcopies.finish(db, kid.cid, kid.copy_key, kid.copy_base)
                facts["files_changed"] = changes.pop("files")
                result["copy"] = changes
            kid.result = result
            await run_ended(db, kid.cid, status, why, tainted=kid.taint.tainted)
            await db.execute("UPDATE agent_runs SET result = ? WHERE conversation_id = ?",
                             (json.dumps(result), kid.cid))
            await db.commit()
        finally:
            await db.close()
    except Exception as e:  # noqa: BLE001
        log.exception("could not write down the result of agent %s", kid.cid)
        result.setdefault("claimed", {"summary": "", "open_problems": []})
        result["why"] = why or f"its result could not be read: {type(e).__name__}: {e}"
    finally:
        kid.result, kid.state, kid.why = result, status, why
        vm_turn.let_go(kid.cid)
        kid.done.set()
        for f in list(_watchers):
            if not f.done():
                f.set_result(None)
    if not kid.waiters:
        await _post(kid)


async def _post(kid: Child) -> None:
    """Nobody is waiting: put the result in the parent's inbox. A parent whose
    conversation is gone has none, and the run keeps its own page."""
    if kid.collected or kid.mail is not None:
        return
    from . import agentmsg
    kid.mail = POSTING
    mid = None
    with _advisory("result", kid.cid):
        mid = await agentmsg.note(
            to=kid.parent, sender=kid.cid, label=kid.name, trusted=not kid.taint.tainted,
            body=(f"Agent {kid.cid} (\"{kid.name}\"), which you started, has ended. "
                  f"{agentresults.HOW_TO_READ}\n" + agentresults.render([kid.result], 3600)))
    kid.mail = mid
    if kid.collected and mid is not None:       # taken by a wait while this was being written
        await _unpost([mid])


async def _unpost(mail: list[int]) -> None:
    db = await get_db()
    try:
        await db.executemany("DELETE FROM agent_messages WHERE id = ? AND "
                             "delivered_at IS NULL", [(m,) for m in mail])
        await db.commit()
    finally:
        await db.close()


# --- waiting and collecting -------------------------------------------------------------------

async def _news(timeout: float) -> None:
    """Until some child ends, or `timeout`."""
    f = asyncio.get_running_loop().create_future()
    _watchers.add(f)
    try:
        await asyncio.wait({f}, timeout=timeout)
    finally:
        _watchers.discard(f)


async def _until(kids: list[Child], *, any_: bool = False, seconds: float | None = None,
                 caller: int | None = None, beat=None) -> str | None:
    """Wait for all of `kids` (or any). Returns why it stopped early, or None. A
    message for `caller` ends the wait: it reads its inbox only between rounds."""
    from . import agentmsg
    end = None if seconds is None else time.monotonic() + seconds
    beat_at = 0.0
    while True:
        over = [k for k in kids if k.over]
        if len(over) == len(kids) or (any_ and over):
            return None
        now = time.monotonic()
        if end is not None and now >= end:
            return f"Waited {_took(seconds)}."
        # its own children's results are not news here; one just being written cannot
        # be told apart yet, so that round does not look
        if caller is not None and not any(k.mail == POSTING for k in _kids.values()) \
                and await agentmsg.waiting(caller, but=[k.mail for k in _kids.values()]):
            return "A message arrived for you; you get it right after this result."
        if beat is not None and now >= beat_at:
            beat({"type": "waiting", "for": [k.cid for k in kids if not k.over]})
            beat_at = now + BEAT_S
        await _news(NEWS_S if end is None else min(NEWS_S, end - now))


@contextlib.contextmanager
def _waiting_for(kids: list[Child]):
    """While this lasts, what these children bring is taken here, not mailed."""
    for k in kids:
        k.waiters += 1
    try:
        yield
    finally:
        for k in kids:
            k.waiters -= 1
            if k.over and not k.collected and not k.waiters and k.mail is None:
                _background(_post(k))


async def _take(kids: list[Child], op: str | None) -> None:
    """These results are being handed over now: out of the inbox with them, and
    whoever reads them is as tainted as the children were."""
    mail = []
    for k in kids:
        k.collected = True
        if k.mail:
            mail.append(k.mail)
        if k.taint.tainted:
            broker.child_taint(op, k.taint.nav)
    if mail:
        await _unpost(mail)


async def _read_in_mail(kids: list[Child]) -> None:
    """Mark the ones whose result the parent has already had from its inbox."""
    ids = {k.mail: k for k in kids if k.mail and not k.collected}
    if not ids:
        return
    db = await get_db()
    try:
        async with db.execute(
                "SELECT id FROM agent_messages WHERE delivered_at IS NOT NULL AND id IN "
                f"({','.join('?' * len(ids))})", list(ids)) as cur:
            for r in await cur.fetchall():
                ids[r["id"]].collected = True
    finally:
        await db.close()


async def _collect(caller: int, kids: list[Child], *, any_: bool = False,
                   seconds: float | None = None, patient: bool = False,
                   old: list[dict] | None = None) -> str:
    """Wait, then say what ended and what did not."""
    op = budget_mod.active_op_id.get()
    with _waiting_for(kids):
        early = await _until(kids, any_=any_, seconds=seconds,
                             caller=None if patient else caller)
        over = [k for k in kids if k.over]
        await _take(over, op)
    results = [k.result for k in over] + (old or [])
    left = [k for k in kids if not k.over]
    out = [f"{len(results)} of {len(results) + len(left)} ended."
           + (f" {early}" if early and left else "")]
    if results:
        out += [agentresults.HOW_TO_READ,
                agentresults.render(results, RESULT_ROOM - 120 * len(left))]
    if left:
        out += ["Still at work:"] + [_line(k) for k in left]
    return "\n".join(out)


async def join(cid: int, beat=None) -> tuple[str, bool]:
    """The run `cid` has given its last answer, and nobody will prompt it again:
    wait for the children it left at work. Returns (their results as text to add to
    the answer, whether any of them had read untrusted content)."""
    kids = [k for k in _kids.values() if k.parent == cid and not k.collected]
    await _read_in_mail(kids)
    kids = [k for k in kids if not k.collected]
    if not kids:
        return "", False
    with _waiting_for(kids):
        # its own turn is over, but a batch child holds its slot until its run is
        async with agentslots.parked(f"guest:{cid}"):
            await _until(kids, beat=beat)
        await _take(kids, None)
    n = len(kids)
    return (f"\n\n[{n} agent{'' if n == 1 else 's'} this run had started ended after the answer "
            f"above. {agentresults.HOW_TO_READ}]\n"
            + agentresults.render([k.result for k in kids], RESULT_ROOM),
            any(k.taint.tainted for k in kids))


# --- the actions on children --------------------------------------------------------------------

def _ids(ids) -> list[int]:
    """43, "43", "#43", "43, 44", [43, "44"]."""
    if isinstance(ids, str):
        ids = ids.replace("[", " ").replace("]", " ").replace(",", " ").split()
    out = []
    for x in ids if isinstance(ids, (list, tuple)) else [ids]:
        try:
            out.append(int(str(x).strip().lstrip("#")))
        except ValueError:
            raise ValueError(f"error: {x!r} is not an agent id (a number, as spawn "
                             "returned it).") from None
    return list(dict.fromkeys(out))


async def _named(caller: int, ids) -> tuple[list[Child], list[int]]:
    """The children a call names: (those this process still holds, the ids of older
    ones). A turn reaches the agents under its own conversation and no others."""
    kids, old, db = [], [], None
    try:
        for i in _ids(ids):
            kid = _kids.get(i)
            if kid is not None:
                ok = caller in kid.above
            else:
                db = db or await get_db()
                ok = i != caller and caller in await _above(db, i)
            if not ok:
                raise ValueError(f"error: {i} is not an agent you started. Action \"status\" "
                                 "lists yours.")
            kids.append(kid) if kid is not None else old.append(i)
    finally:
        if db is not None:
            await db.close()
    return kids, old


async def _old_result(cid: int, op: str | None) -> dict:
    """The result of a run this process does not hold: from its row, or made now for
    one started on its own, which never needed a result before."""
    db = await get_db()
    try:
        async with db.execute("SELECT * FROM agent_runs WHERE conversation_id = ?",
                              (cid,)) as cur:
            row = await cur.fetchone()
        if row is None or row["tainted"]:        # no record of what it read: assume the worst
            broker.child_taint(op)
        if row is not None and row["result"]:
            return json.loads(row["result"])
        final = await agentresults.last_words(db, cid)
        return {"id": cid, "name": (row["name"] if row else None) or f"agent {cid}",
                "status": row["status"] if row else "done",
                "why": row["why"] if row else None,
                "recorded": await agentresults.recorded(db, cid),
                "claimed": agentresults.claims(final, None), "report_chars": len(final)}
    finally:
        await db.close()


def _caller() -> int:
    cid = runtime.conversation_id.get()
    if cid is None:
        raise ValueError("error: this only works inside a running turn.")
    return cid


async def wait(ids=None, any_: bool = False, seconds=None) -> str:
    try:
        caller = _caller()
        if ids in (None, "", [], "all", ["all"]):
            kids, old = [k for k in _kids.values() if k.parent == caller and not k.collected], []
            await _read_in_mail(kids)
            kids = [k for k in kids if not k.collected]
            if not kids:
                return ("Nothing to wait for: every agent you started has ended and you have "
                        "its result.")
        else:
            kids, old = await _named(caller, ids)
        n = _whole(600 if seconds is None else seconds, 0, MAX_WAIT_S)
        if n is None:
            return "error: timeout is a number of seconds."
    except ValueError as e:
        return str(e)
    op = budget_mod.active_op_id.get()
    done = [await _old_result(i, op) for i in old]
    return await _collect(caller, kids, any_=any_ and not done, seconds=n, old=done)


def _line(k: Child, depth: int = 0) -> str:
    head = f"{'  ' * (depth + 1)}{k.cid} \"{k.name}\" · "
    if k.over:
        took = _took(k.ended - k.started) if k.started else "never started"
        return (head + f"{k.state} · {took}" + (f" · {k.why}" if k.why else "")
                + ("" if k.collected else " · result not read yet"))
    if k.started is None:
        return head + (agentslots.queued(k.op) or k.doing or "starting")
    return (head + f"working {_took(time.monotonic() - k.started)} · {k.calls} calls · "
            f"{k.budget.input_tokens + k.budget.output_tokens:,} tokens"
            + (f" · now: {k.doing}" if k.doing else ""))


async def status(ids=None) -> str:
    try:
        caller = _caller()
        if ids in (None, "", [], "all", ["all"]):
            tops, old = [k for k in _kids.values() if k.parent == caller], []
        else:
            tops, old = await _named(caller, ids)
    except ValueError as e:
        return str(e)
    await _read_in_mail(tops)
    if not tops and not old:
        return "You have started no agents that are still known here."
    lines: list[str] = []

    def walk(k: Child, depth: int) -> None:
        lines.append(_line(k, depth))
        for c in _kids.values():
            if c.parent == k.cid:
                walk(c, depth + 1)
    # the finished ones whose result is read are only counted once the list is long
    quiet = [k for k in tops if k.over and k.collected] if len(tops) > 20 and not ids else []
    for k in tops:
        if k not in quiet:
            walk(k, 0)
    if quiet:
        lines.append(f"  (and {len(quiet)} that ended, results read)")
    for i in old:
        r = await _old_result(i, None)
        lines.append(f"  {i} \"{r['name']}\" · {r['status']}" + (f" · {r['why']}" if r.get("why") else ""))
    s = agentslots.snapshot()
    lines.append(f"Server: {s['working']} of {s['limit']} agents working, {s['queued']} queued.")
    return "\n".join(lines)


async def read(ident, offset=0, limit=None) -> str:
    """A run's own words, whole, a slice at a time."""
    try:
        caller = _caller()
        kids, old = await _named(caller, ident)
    except ValueError as e:
        return str(e)
    if len(kids) + len(old) != 1:
        return "error: read takes one id."
    cid = kids[0].cid if kids else old[0]
    start = _whole(offset or 0, 0, 10**9)
    size = _whole(limit or 8000, 200, RESULT_ROOM)
    if start is None or size is None:
        return "error: offset and limit are numbers of characters."
    db = await get_db()
    try:
        async with db.execute("SELECT status, tainted, name FROM agent_runs "
                              "WHERE conversation_id = ?", (cid,)) as cur:
            row = await cur.fetchone()
        text = await agentresults.last_words(db, cid)
    finally:
        await db.close()
    if row is None or row["tainted"] or broker.op_tainted(f"guest:{cid}"):
        broker.child_taint(budget_mod.active_op_id.get())
    live = cid in _runs or (kids and not kids[0].over)
    what = "what it said last; it is still working" if live else "its report"
    if not text:
        return f"[agent {cid}: {'nothing said yet' if live else 'it left no words'}]"
    if start >= len(text):
        return f"[agent {cid}: {what} has {len(text):,} characters; nothing at {start:,}]"
    part = text[start:start + size]
    end = start + len(part)
    return (f"[agent {cid}, {what}, characters {start:,} to {end:,} of {len(text):,}"
            + (f"; next: offset={end}" if end < len(text) else "") + f"]\n{part}")


async def cancel(ids) -> str:
    try:
        caller = _caller()
        if ids in (None, "", []):
            return "error: name the ids to cancel, or \"all\"."
        kids, old = ([k for k in _kids.values() if k.parent == caller and not k.over], []) \
            if ids in ("all", ["all"]) else await _named(caller, ids)
    except ValueError as e:
        return str(e)
    live = [k for k in kids if not k.over]
    if not live:
        return "Nothing to cancel: none of them is running."
    for k in live:
        k.stop("you cancelled it")
    # what they had is still a result, and they need a moment to write it down
    return await _collect(caller, live, seconds=30, patient=True)


async def copy(ident, do: str = "diff", files=None) -> str:
    """Look at, bring over or throw away what a child with its own copy changed."""
    from . import agentcopies, permissions
    if do not in ("diff", "merge", "drop"):
        return "error: do is diff, merge or drop."
    if isinstance(files, str):
        files = [f for f in files.split(",")]
    files = [str(f).strip().removeprefix("./") for f in files or [] if str(f).strip()] or None
    try:
        caller = _caller()
        kids, old = await _named(caller, ident)
    except ValueError as e:
        return str(e)
    if len(kids) + len(old) != 1:
        return "error: copy takes one id."
    cid = kids[0].cid if kids else old[0]
    if kids and not kids[0].over:
        return f"error: agent {cid} is still at work. Wait for it first."
    op = budget_mod.active_op_id.get()
    db = await get_db()
    try:
        async with db.execute("SELECT * FROM agent_runs WHERE conversation_id = ?",
                              (cid,)) as cur:
            row = await cur.fetchone()
        state = row["copy_state"] if row is not None else None
        if state is None:
            return (f"error: agent {cid} had no copy of its own: what it wrote is in the "
                    "project already.")
        if state != "ready":
            return {"merged": f"Agent {cid}'s copy is merged already.",
                    "dropped": f"error: agent {cid}'s copy was dropped.",
                    "empty": f"Agent {cid} changed nothing in its copy."}.get(
                        state, f"error: agent {cid}'s copy could not be read back when it ended; "
                               f"its files are on the server in {row['copy_key']}.")
        if do == "drop":
            return await agentcopies.drop(db, row)
        if do == "diff":
            if row["tainted"]:
                broker.child_taint(op)
            return await agentcopies.diff(row, files)
        from . import worktrees
        into = _workplace(worktrees.project_of(row["copy_key"]))
        blocked = await permissions.gate("agents_merge", {
            "agent": cid, "into": into, "files": files or "all of its changes",
            "changes": await agentcopies.summary(row, files)})
        if blocked:
            return blocked
        return await agentcopies.merge(
            db, row, into, files, op=op,
            tainted=bool(row["tainted"]) or bool(op and broker.op_tainted(op)))
    finally:
        await db.close()


async def ended(db, cid: int) -> str | None:
    """Why a message to this batch child would never be read, or None."""
    kid = _kids.get(cid)
    if kid is not None:
        over = kid.over
    else:
        async with db.execute("SELECT status FROM agent_runs WHERE conversation_id = ? "
                              "AND batch IS NOT NULL", (cid,)) as cur:
            row = await cur.fetchone()
        over = row is not None and row["status"] in OVER
    if not over:
        return None
    return (f"agent {cid} has ended, and it ran once. Its report: action \"read\". For more "
            "work, start another.")


def related(a: int, b: int | None) -> bool:
    """Is one of these conversations above the other in a batch spawn?"""
    ka, kb = _kids.get(a), _kids.get(b)
    return bool((ka is not None and b in ka.above) or (kb is not None and a in kb.above))


async def gone(cid: int, timeout: float = 15) -> bool:
    """Stop what is under a conversation that is being deleted, and wait for it."""
    kids = [k for k in _kids.values() if cid in k.above]
    for k in kids:
        k.collected = True              # nobody is left to hand the result to
        k.stop("the chat that started it was deleted")
    left = [asyncio.ensure_future(k.done.wait()) for k in kids if not k.over]
    if left:
        _, pending = await asyncio.wait(left, timeout=timeout)
        for t in pending:
            t.cancel()
        return not pending
    return True


# --- at boot -----------------------------------------------------------------------------------

async def settle_lost() -> int:
    """No run survives a restart. The rows that say "running" are wrong now: say what
    happened, on the run and to the chat that was waiting for it, and keep what a
    child had already changed in its own copy."""
    from . import agentcopies, agentmsg, agents_run
    from .agenttree import LOST
    db = await get_db()
    try:
        async with db.execute(
                "SELECT r.*, p.kind AS parent_kind FROM agent_runs r "
                "LEFT JOIN conversations p ON p.id = r.parent_id "
                "WHERE r.status IN ('queued', 'running') ORDER BY r.conversation_id") as cur:
            rows = [dict(r) for r in await cur.fetchall()]
        for r in rows:
            cid = r["conversation_id"]
            async with db.execute("SELECT role, content FROM messages WHERE conversation_id = ? "
                                  "ORDER BY id DESC LIMIT 1", (cid,)) as cur:
                last = await cur.fetchone()
            if last is None or last["role"] != "assistant":
                # settle_lost_heads has said it for a run that had no answer at all
                await agents_run.record_failure(db, cid, RuntimeError(LOST))
            await run_ended(db, cid, "failed", LOST)
            if not r["batch"]:
                continue
            result = {"id": cid, "name": r["name"], "status": "failed", "why": LOST,
                      "recorded": await agentresults.recorded(db, cid),
                      "claimed": agentresults.claims(
                          await agentresults.last_words(db, cid), None)}
            if r["copy_key"]:
                try:
                    changes = await agentcopies.finish(db, cid, r["copy_key"], r["copy_base"])
                    result["recorded"]["files_changed"] = changes.pop("files")
                    result["copy"] = changes
                except Exception:  # noqa: BLE001 — the copy stays where it is
                    log.exception("could not keep the copy of agent %s", cid)
            await db.execute("UPDATE agent_runs SET result = ? WHERE conversation_id = ?",
                             (json.dumps(result), cid))
            await db.commit()
            if r["parent_kind"] == "chat":
                with _advisory("loss", cid):
                    await agentmsg.note(
                        to=r["parent_id"], sender=cid, label=r["name"] or "agent",
                        trusted=not r["tainted"],
                        body=f"Agent {cid}, which you started, did not finish: {LOST}. "
                             "Start it again if you still need it.\n"
                             + agentresults.render([result], 3000))
        return len(rows)
    finally:
        await db.close()
