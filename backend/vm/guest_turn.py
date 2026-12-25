"""Host-side driver for a turn that runs INSIDE the guest.

Same event contract as `run_turn` (yields token / tool / tool_result / final), so
a caller swaps `run_turn(...)` for `guest_turn(...)`. It resolves the rules +
config host-side, registers the op_id budget, connects to the guest's run-turn
server over vsock (host -> guest, the guest's CID), ships the turn spec, and
re-yields the guest's streamed events. The loop's own model calls dial back to
the host gateway (guest -> host); the op_id ties both to one host-side budget.

M1 runs no-tools turns; M2 adds tool_specs + host tool-brokering + tool-call
persistence reconstructed here from the tool/tool_result events.
"""
import asyncio
import base64
import contextlib
import json
import logging
import secrets
import socket  # noqa: F401 -- tests patch gt.socket.socket
import weakref

from ..agent import budget as budget_mod
from ..agent.budget import Budget
from .. import runtime as _rt
from .. import compaction, taintpaths
from ..worktrees import is_work_key, project_of
from .. import turnstats
from ..config import settings
from ..memory import with_today
from . import boxes, broker, deathnote, workspace_xfer
from . import persist as persist_mod

log = logging.getLogger("cntrl.guest_turn")

GUEST_RUNTURN_PORT = 5556                   # must match jarvis_guest.server.PORT

# One short RPC to a guest (prime / pull), and the wait for the write buffer
# that follows a turn's `final`: a guest that hangs must not wedge a stop or
# keep the VM pinned. The rescue pull in a turn's `finally` gets a shorter
# leash, since the guest may simply be gone.
RPC_TIMEOUT = 120.0
RESCUE_TIMEOUT = 20.0

# The guest is the hostile side: one line it sends (an event, or the write buffer
# as base64) is read into host memory, so it is bounded. The biggest honest line
# is the turn-end buffer; workspace_xfer caps what that may unpack to.
MAX_LINE = 192 * 1024 * 1024


class GuestLoopError(RuntimeError):
    """The guest's agent loop crashed (e.g. the model stream failed for good):
    a failure to report, never an answer to store."""


class WorkspaceError(GuestLoopError):
    """The project's files did not get into its box, or the edits did not come back.
    Always told: an agent without its files works on an empty project and says "done"."""


class GuestStreamError(ConnectionError):
    """The guest's stream ended before the turn did: the socket closed with no
    `final` (the guest crashed or ran out of memory, or its VM was reaped)."""


class BoxRestarted(GuestStreamError):
    """The box a project's copy was in has restarted: what was written there and not
    brought home yet is gone."""


# One guest, one workspace dir per slug. Unpacking rmtree's that dir, so only
# the FIRST concurrent operation on a slug may ship a fresh copy — later ones
# join the existing one (like nested turns always have), and the LAST one out
# sweeps the shared write buffer home. Single event loop: plain dict, but the
# check+increment must happen with no await in between.
_ws_holds: dict[str, int] = {}


class _Push:
    """One copy on its way into the guest, for as long as the slug is held. Joiners
    wait for `settled`; when it settled without `ok` (the turn that was sending it was
    stopped, or it did not fit) the first of them sends the copy instead.

    `began` counts the turns that worked in it, `running` those that still do, and
    `home` is `began` as of the last pull with none running: while the two differ, there
    may be edits that exist only in the box."""

    def __init__(self, boot):
        self.settled, self.ok, self.boot = asyncio.Event(), False, boot
        self.began = self.running = self.home = 0

    def settle(self, ok: bool) -> None:
        if not self.settled.is_set():
            self.ok = ok
            self.settled.set()


_pushes: dict[str, _Push] = {}
# one pull per slug at a time: a buffer applied after a newer one puts old text back
_pulls: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()


def acquire_workspace(slug: str) -> bool:
    """Register a workspace user; True when this caller should push the copy."""
    n = _ws_holds.get(slug, 0)
    _ws_holds[slug] = n + 1
    return n == 0


def release_workspace(slug: str) -> bool:
    """Drop a hold; True when this caller was the last one out."""
    n = _ws_holds.get(slug, 1) - 1
    if n <= 0:
        _ws_holds.pop(slug, None)
        _pushes.pop(slug, None)
        return True
    _ws_holds[slug] = n
    return False


async def _claim_push(slug: str, first_in: bool, ctl) -> _Push | None:
    """For a caller that just took its hold: the _Push it must carry out (and settle),
    or None when the copy is in the guest already. Waits for one that is on its way: a
    joiner that ran ahead of it found an empty project. A copy from before the box
    restarted is gone with that box, so it is sent again."""
    boot = getattr(ctl, "booted_at", None)
    while not first_in:
        p = _pushes.get(slug)
        if p is None:                   # the holder pushed it some other way
            return None
        await p.settled.wait()
        if _pushes.get(slug) is not p:
            continue
        if p.ok and p.boot == boot:
            return None
        break                           # no await from here to the line below
    mine = _pushes[slug] = _Push(boot)
    return mine


def _did_not_arrive(slug: str, why: str) -> WorkspaceError:
    msg = f"the project's files could not be put in its box ({slug}): {why}"
    if "No space left" in why:
        msg += (". The box is out of memory for them: give the project more (Runs in, "
                "or CNTRL_DOCKER_BOX_MEM_MB)")
    return WorkspaceError(msg[:500])

_CONFIG_KNOBS = (
    "max_react_iterations", "subagent_max_iterations", "dead_end_force_answer",
    "dead_end_error_streak", "delegate_nudge_round", "tool_result_max_chars",
    "read_file_max_chars",
    "tool_result_keep_recent", "tool_result_evict_chars", "tool_result_pressure_chars",
    "plan_recheck_every", "web_handroll_nudge",
)


def config_snapshot() -> dict:
    return {k: getattr(settings, k) for k in _CONFIG_KNOBS}


async def guest_turn(conversation_id, system_prompt, history, *, rules="",
                     tool_specs=None, read_only=None, op_id=None, envelope=None,
                     active_slug=None, push_workspace=False, model_name=None,
                     base_url=None, self_check=True, max_iterations=None,
                     rewrite_rules=True, inject_rules=True, inbox=False,
                     persist=False):
    """Run one turn in the guest, yielding its events. Raises on a transport
    failure (connect/read, or a stream that ends without `final`) so the caller
    can fall back or surface an error.

    `envelope` (a broker.TurnEnvelope) is registered host-side by op_id for the
    turn's tool_broker_calls; the guest never carries it.

    `active_slug` is the project the guest's in-guest file tools operate on.
    `push_workspace` marks a TOP-LEVEL turn, a NESTED one (a spawn_agent /
    deploy_agents child, a plan item) leaves it False. Either way the turn holds
    the project's workspace while it runs: the first in ships a copy (see _ws_holds
    above), everyone else works on that one, and the last one out sweeps the shared
    write buffer home. So a nested turn normally reuses its parent's copy, and one
    whose parent has none (another project, a job that could not push) gets its own
    instead of an empty directory. A turn that stops before its edits came home (an
    operator stop, a dropped stream) pulls them in its `finally`.

    The workspace owner's `final` is held until its edits are applied, so a file
    the host refused or could not write is told in the answer (see
    workspace_xfer.describe_unapplied) instead of vanishing.

    `persist` asks for the project's approved /persist disk (vm/persist.py).
    It is honoured only for a top-level turn (`push_workspace`) of a project
    the operator approved, never for an ephemeral (incognito) envelope; the
    caller passes False for anything else. Off by default: fail closed.

    A nested turn passes an op_id already carrying the operation's Budget; a
    top-level turn's op_id is fresh, and it inherits the operation's Budget if one
    is in scope (contextvar) so every turn in one operation meters into one Budget."""
    op_id = op_id or f"guest:{conversation_id}"
    # nov2: an orchestrator item on a branch works in its own copy: the workspace key
    # (the guest's dir name, the host files) is the work key; the box, persist and
    # every policy stay the project's.
    active_slug = _rt.work_key.get() or active_slug
    proj = project_of(active_slug)
    # which box runs this turn: the shared box unless boxes are enabled and
    # the project's profile gives it its own (or there is no KVM here). Resolved
    # BEFORE anything is registered, so a refusal (BoxCapError) leaks no budget or
    # token. With no room it waits, and says so: `waiting` for a client that knows the
    # event, a line of `think` for one that does not. A joined box (placement "join")
    # runs one project's turns at a time so its egress is attributed to the right
    # project; nothing awaits between the box and bind_op below, so neither the slot
    # nor the box can be taken in between.
    box_key = proj or getattr(getattr(envelope, "detached", None), "box", None) or boxes.turn_key(
        proj, conversation_id, getattr(envelope, "parent_op", None),
        getattr(envelope, "artifact_slug", None))
    waited = False
    async with contextlib.aclosing(boxes.turn_box(box_key)) as room:   # a stop leaves the queue
        async for what, got in room:
            if what == "box":
                box = got
                continue
            waited = True
            yield {"type": "waiting", "reason": got}
            yield {"type": "think", "text": f"({got})\n"}
    guest_vm = boxes.controller(box)  # the shared box: lifecycle.vm, as before
    holds_ws = bool(active_slug)
    # What this turn has registered, so the ONE finally below undoes exactly that
    # however the generator exits. A flag is set before the call it guards (an
    # undo of something never done is a no-op; a missed undo is a leak) except
    # `pinned`, which counts only a boot that succeeded. A failed boot used to
    # leave the workspace hold, budget, envelope, op token and egress attribution
    # behind, and every later turn on the project then lost its workspace push.
    owns_budget = registered_env = registered_token = bound = pinned = False
    ws_held = owns_ws = staged_done = saw_final = False
    push = None                       # the copy this turn is sending (_Push)
    copy = None                       # the copy it works in, sent by whoever
    ckpt = None                       # the mid-turn checkpoint task (owner only)
    persist_fact, persist_gen = None, 0
    held_final = None       # the owner's `final`, held until its edits are applied
    lost = None             # how the stream broke, when it broke with an error
    loop = asyncio.get_running_loop()
    s = None
    try:
        owns_budget = budget_mod.get(op_id) is None
        if owns_budget:
            # share the operation's Budget object if we're inside one (nested), else
            # open this operation's own — release() later drops only this id's alias.
            inherited = budget_mod.current()
            budget_mod.register(op_id, inherited or Budget(
                settings.max_op_input_tokens, settings.max_op_output_tokens))
        if envelope is not None:
            registered_env = True
            # the names the guest is about to be handed are the ones it may call
            envelope.granted = frozenset(t["function"]["name"] for t in tool_specs or [])
            broker.register_turn(envelope)
        # The turn's capability token: an op_id names a turn, this proves one. Minted
        # here because this is the single place op_ids are handed out, registered
        # host-side, and shipped exactly once in the spec below — the guest keeps it
        # task-local (turnctx) so concurrent turns in one guest cannot use each
        # other's. Registered unconditionally, not just when there is an envelope,
        # because `model_call` is gated on it too and a no-envelope turn still spends.
        op_token = secrets.token_urlsafe(24)
        registered_token = True
        broker.register_token(op_id, op_token)
        if boxes.enabled():
            bound = True
            boxes.bind_op(op_id, box, box_key)   # the gateway refuses it from any other box
        if waited:
            yield {"type": "waiting", "reason": None}
        # /persist is a shared-box mechanism (retired in favour of service boxes)
        want_persist = bool(persist and push_workspace and holds_ws and box.is_shared
                            and not (envelope is not None and envelope.ephemeral)
                            and await persist_mod.approved(proj))
        spec = {
            "conversation_id": conversation_id,
            "system_prompt": system_prompt,
            # today's date rides the last message, like the rules (and is left out
            # with them: the voice local tier answers such text)
            "history": with_today(history) if inject_rules else history,
            "rules": rules,
            "tool_specs": tool_specs or [],
            "read_only": list(read_only or []),
            "op_id": op_id,
            # ...and the secret that makes the op_id above mean something. Every
            # model_call and tool_broker_call must carry it back or the gateway
            # refuses: without it, guessing a live op_id was enough to act as that
            # turn (see broker._op_tokens).
            "op_token": op_token,
            "gateway_port": settings.vm_vsock_port,
            "model_name": model_name,
            "base_url": base_url,
            "self_check": self_check,
            # voice turns skip the second-pass rules rewrite — the streamed text was
            # already spoken aloud, so rewriting it costs a model call and changes
            # nothing the operator will hear
            "rewrite_rules": rewrite_rules,
            "inject_rules": inject_rules,
            "max_iterations": max_iterations,
            "config": config_snapshot(),
            # the pressure knob above, less for a model with a small context. Its
            # own key: the config is shared by every turn in the guest
            "evict_chars": compaction.eviction_chars(model_name, base_url),
            "active_slug": active_slug,
            # WP5: whether this turn is addressable. On, the guest loop drains its
            # inbox over the broker between iterations; off, it never asks and pays
            # nothing. Off for anything with no identity worth writing to.
            "inbox": inbox,
            # the project's files a tainted turn wrote (backend/taintpaths.py): the
            # guest reports a read of one, so the turn is tainted like a web_read
            "tainted_paths": (sorted(set(taintpaths.paths(active_slug)) | set(taintpaths.paths(proj)))
                              if active_slug else []),
        }
        await guest_vm.acquire()      # boot + pin the guest for this turn's life
        pinned = True                 # (a failed acquire took no pin: release would steal one)
        # Only now is the hold taken and the copy built: everything above can
        # fail (no image, boot timeout, no KVM) and none of it may leave a hold
        # behind. First-in pushes a fresh copy; joiners reuse it (no await between
        # the check and the set) once it is in the guest.
        if holds_ws:
            ws_held = True
            push = await _claim_push(active_slug, acquire_workspace(active_slug), guest_vm)
            owns_ws = push is not None
            if copy := _pushes.get(active_slug):
                copy.began += 1
                copy.running += 1
        if owns_ws:
            # ship the workspace so the in-guest file tools work on a copy; the
            # guest's write buffer comes back after the turn. Built in a thread: with
            # dozens of agents, packing one project must not stop everyone's streams.
            spec["workspace_tar_b64"] = await asyncio.to_thread(_workspace_b64, active_slug)
        if (push_workspace or owns_ws) and (note := workspace_xfer.workspace_note(active_slug)):
            # what the copy leaves out (a dist/ over the cap), told once per turn
            spec["system_prompt"] = f"{system_prompt or ''}\n\n{note}"
        if want_persist:
            # attach + mount BEFORE the turn starts (the guest is pinned, so the
            # reaper can't scrub between here and the release in finally). The
            # guest reads this to tell the agent /persist exists; absent, the
            # agent is told nothing.
            persist_fact = await persist_mod.attach_for_turn(proj)
            if persist_fact:
                persist_gen = persist_mod.generation()   # no await since attach
                spec["persist"] = persist_fact
        # the box's transport: vsock (executor connect: uvloop's sock_connect
        # chokes on an AF_VSOCK (cid, port) tuple) or a docker box's unix
        # socket. Either way a connected non-blocking socket.
        s = await box.transport.connect(GUEST_RUNTURN_PORT)
        await loop.sock_sendall(s, await asyncio.to_thread(_line, spec) if owns_ws
                                else _line(spec))
        if owns_ws and settings.turn_flush_seconds > 0:
            ckpt = asyncio.create_task(_checkpoints(active_slug, op_id))
        buf = bytearray()
        while True:
            # once the answer is held the write buffer is due within seconds: a
            # guest that stalls there must not hold the answer forever
            try:
                line = await _recv_line(loop, s, buf, MAX_LINE,
                                        RPC_TIMEOUT if held_final is not None else None)
            except GuestStreamError:
                raise
            except OSError as e:          # a vsock reset arrives as an error, not an EOF
                lost, line = f"{type(e).__name__}: {e}", None
            if line is None:
                break                     # the guest closed the connection
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                ev = None
            if not isinstance(ev, dict):
                raise GuestStreamError("guest sent a line that is not an event (not a JSON object)")
            kind = ev.get("type")
            if push is not None:
                # the guest unpacks before it does anything else, so its first word
                # says the copy is in, unless it says that it is not
                push.settle(not (kind == "workspace" and ev.get("ok") is False))
            if kind == "workspace":
                if ev.get("ok") is False:
                    staged_done = True          # nothing was unpacked: nothing to bring back
                    raise _did_not_arrive(active_slug, str(ev.get("error") or "no reason given"))
                continue
            if kind == "staged":
                # the guest's write buffer, sent AFTER `final` — apply it
                # host-side (writes.apply_write: secret refusal + advisory diff
                # gate) and don't surface it to the caller. Only the workspace
                # owner receives this; joiner/nested edits ride the shared
                # buffer. The stream ends when the guest closes.
                if owns_ws:
                    staged_done = True
                    # a checkpoint pull still landing an OLDER buffer must not finish
                    # after this one and put stale bytes back: stop it first
                    ckpt = await _stop_checkpoints(ckpt)
                    note = await _apply_staged(active_slug, ev, op_id)
                    if note and held_final is not None:
                        held_final = {**held_final,
                                      "content": (held_final.get("content") or "") + note}
                continue
            if kind == "turn_stats":
                # the loop's per-turn counters (RUNS-08): recorded here, never
                # surfaced. An incognito turn leaves no row.
                if not (envelope is not None and envelope.ephemeral):
                    await turnstats.record(conversation_id, op_id, ev,
                                           box_id=getattr(box, "id", None))
                continue
            if kind == "final":
                saw_final = True
                if owns_ws and not staged_done:
                    # the owner's edits are still to come: hold the answer so a
                    # refused or failed file can be told in it (it is what the
                    # operator reads and what the next turn's history keeps)
                    held_final = ev
                    continue
                if ev.get("error"):
                    raise GuestLoopError(str(ev["error"])[:500])
            yield ev
        if not saw_final:
            raise GuestStreamError(await _lost_message(box, guest_vm, lost))
        if held_final is not None:
            if not staged_done:
                # `final` came but the edits did not: fetch them while the guest is up
                staged_done = True
                res = await _rescue(active_slug, op_id)
                held_final = {**held_final, "content": (held_final.get("content") or "") + (
                    workspace_xfer.describe_unapplied(res) if res is not None
                    else workspace_xfer.LOST_NOTE)}
            if held_final.get("error"):
                raise GuestLoopError(str(held_final["error"])[:500])
            yield held_final
    finally:
        # a stop must also stop what the guest had brokered to the host (a
        # spawn_agent child, a research job, a model stream): nothing else will
        getattr(broker, "cancel_inflight", lambda _op: None)(op_id)
        if s is not None:
            s.close()
        if push is not None:
            push.settle(False)        # (no-op once it arrived) a joiner sends it instead
        if copy is not None:
            copy.running -= 1
        last_out = False
        ckpt = await _stop_checkpoints(ckpt)      # before the rescue: no pull races it
        try:
            if owns_ws and push.ok and not staged_done:
                # stopped (or failed) before the edits came home: bring them now,
                # while the copy is still whole. The next turn's unpack would wipe
                # them, and the history would still say the writes succeeded.
                # Before the hold is released, so a newcomer's push cannot land first.
                await _rescue(active_slug, op_id)
        finally:
            if ws_held:
                last_out = release_workspace(active_slug)
            try:
                if last_out and not owns_ws:
                    # last one out of a shared workspace, and the owner's turn-end
                    # pack already happened (or never will): sweep the buffer home.
                    # Repeat applies of the same bytes are idempotent.
                    try:
                        await asyncio.wait_for(pull_writes(active_slug, copy=copy),
                                               RESCUE_TIMEOUT)
                    except Exception as e:  # noqa: BLE001 — a finished turn stays finished
                        log.warning("could not bring the last edits home for %s: %s: %s",
                                    active_slug, type(e).__name__, e)
                if persist_fact:
                    # last one out unmounts + unplugs, while the guest is still pinned
                    try:
                        await asyncio.wait_for(
                            persist_mod.release_for_turn(proj, persist_gen), RPC_TIMEOUT)
                    except Exception as e:  # noqa: BLE001 — the unwind must reach the pin
                        log.warning("persist release for %s failed: %s: %s",
                                    active_slug, type(e).__name__, e)
            finally:
                if pinned:
                    guest_vm.release()
                if bound:
                    boxes.unbind_op(op_id)
                if registered_token:
                    broker.release_token(op_id)
                if registered_env:
                    broker.release_turn(op_id)
                if owns_budget:
                    budget_mod.release(op_id)


DEATH_NOTE_TIMEOUT = 8.0


async def _lost_message(box, guest_vm, lost: str | None) -> str:
    """The error for a stream that ended with no `final`: what happened, plus what
    the box can say about WHY (a container's exit state and last output, a KVM
    guest's OOM line), also written to the box's history. It used to read only "the
    guest crashed, ran out of memory or its VM was reaped" and the evidence was
    never looked at (benchmark-game, 2026-10-01). Never raises."""
    msg = ("guest closed the connection mid-turn (no final answer: the guest crashed, "
           "ran out of memory or its VM was reaped)" if not lost
           else f"the connection to the guest broke mid-turn ({lost})")
    try:
        note = await asyncio.wait_for(guest_vm.death_note(), DEATH_NOTE_TIMEOUT)
    except Exception:  # noqa: BLE001 -- a controller without one, or a daemon that will not say
        note = ""
    if note:
        try:
            from . import boxlog
            await boxlog.record(box, "error", reason=f"a turn lost its guest: {note}",
                                actor="app")
        except Exception:  # noqa: BLE001 -- the history is advice
            pass
    return deathnote.with_note(msg, note)


def _workspace_b64(slug: str) -> str:
    return base64.b64encode(workspace_xfer.build_merged_tar(slug)).decode()


def _line(spec: dict) -> bytes:
    return (json.dumps(spec) + "\n").encode()


async def _drop_copy(slug: str, box) -> None:
    """Delete a finished plan item's copy from its box. Only hold_workspace calls this,
    right after a pull that worked: the copy may be the only one of the edits. Every
    item has one and they all live in the box's memory. A project's own copy stays:
    a shell or a server the agent started may still use it, and the next turn
    replaces it. Best-effort."""
    if not is_work_key(slug) or _ws_holds.get(slug):
        return
    try:
        await asyncio.wait_for(_guest_rpc({"mode": "drop", "active_slug": slug}, box),
                               RESCUE_TIMEOUT)
    except Exception as e:  # noqa: BLE001
        log.info("could not drop the finished copy %s: %s: %s", slug, type(e).__name__, e)


async def _apply_staged(slug: str, ev: dict, op_id: str | None) -> str:
    """Apply the guest's `staged` buffer host-side. Returns what to tell the
    reader about files that did not land ('' when all did)."""
    try:
        res = await workspace_xfer.apply_guest_writes(
            slug, base64.b64decode(ev.get("tar_b64") or ""), op_id)
    except Exception as e:  # noqa: BLE001 — a corrupt buffer must not fail a finished turn
        log.warning("could not apply the guest's edits for %s: %s: %s",
                    slug, type(e).__name__, e)
        return workspace_xfer.LOST_NOTE
    return workspace_xfer.describe_unapplied(res)


async def _stop_checkpoints(task: asyncio.Task | None) -> None:
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return None


async def _checkpoints(slug: str, op_id: str | None) -> None:
    """Mid-turn: every settings.turn_flush_seconds hand the guest's write buffer home
    (pull_writes is idempotent), so a box that dies loses a minute, not the turn. A
    failed pull is logged and tried again next round."""
    while True:
        await asyncio.sleep(settings.turn_flush_seconds)
        try:
            await asyncio.wait_for(pull_writes(slug, op_id), RESCUE_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("mid-turn checkpoint for %s failed: %s", slug, e)


async def _rescue(slug: str, op_id: str | None) -> dict | None:
    """Pull the guest's write buffer and apply it (a turn that stopped early, or
    a guest that closed before sending it). None when the guest cannot be reached."""
    try:
        return await asyncio.wait_for(pull_writes(slug, op_id), RESCUE_TIMEOUT)
    except Exception as e:  # noqa: BLE001 — a dead guest must not block the unwind
        log.warning("could not bring the guest's edits home for %s: %s: %s",
                    slug, type(e).__name__ or "error", e)
        return None


async def _recv_line(loop, sock, buf: bytearray, limit: int, timeout=None) -> bytes | None:
    """The next newline-terminated line from `sock` (leftover bytes stay in
    `buf`), or None when the peer closed (or, with a `timeout`, went quiet).
    Linear in the line's size, and a line over `limit` bytes is an error: the
    old `buf += chunk; while b"\\n" not in buf` copied the whole line on every
    chunk and had no bound, so 16 MB with no newline cost 550 MB and seconds."""
    start = 0
    while True:
        i = buf.find(b"\n", start)
        if i >= 0:
            line = bytes(buf[:i])
            del buf[:i + 1]
            return line
        start = len(buf)
        if start > limit:
            raise GuestStreamError(f"guest sent a line of over {limit:,} bytes")
        try:
            if timeout is None:
                chunk = await loop.sock_recv(sock, 65536)
            else:
                chunk = await asyncio.wait_for(loop.sock_recv(sock, 65536), timeout)
        except asyncio.TimeoutError:
            return None
        if not chunk:
            return None
        buf += chunk


async def _guest_rpc(spec: dict, box=None) -> dict | None:
    """One short request/response to a box's run-turn server (prime / pull /
    ps). `box` None = the shared box."""
    loop = asyncio.get_running_loop()
    s = await (box or boxes.shared()).transport.connect(GUEST_RUNTURN_PORT)
    try:
        await loop.sock_sendall(s, await asyncio.to_thread(_line, spec)
                                if spec.get("workspace_tar_b64") else _line(spec))
        line = await _recv_line(loop, s, bytearray(), MAX_LINE)
        return json.loads(line) if line is not None else None
    finally:
        s.close()


async def _pinned_rpc(spec: dict, box) -> dict | None:
    """prime/pull against a project box boot + pin it for the call (it may be
    stopped or reaped between turns). The shared box keeps today's contract:
    the caller's operation already has it up. A guest that never answers ends
    the call after RPC_TIMEOUT rather than the caller's stop."""
    if box.is_shared:
        return await asyncio.wait_for(_guest_rpc(spec), RPC_TIMEOUT)
    ctl = boxes.controller(box)
    await ctl.acquire()
    try:
        return await asyncio.wait_for(_guest_rpc(spec, box), RPC_TIMEOUT)
    finally:
        ctl.release()


async def prime_workspace(slug: str) -> None:
    """Push ONE fresh workspace copy for an operation whose turns will reuse it
    (orchestrator leaves fan out concurrently on one project — priming once up
    front avoids each leaf racing a fresh unpack of the shared guest dir).
    Callers hold the slug via acquire_workspace and prime only when first in.
    Raises WorkspaceError unless the guest says that it has the files."""
    tar_b64 = await asyncio.to_thread(_workspace_b64, slug)
    ev = await _pinned_rpc({"mode": "prime", "active_slug": slug,
                            "workspace_tar_b64": tar_b64},
                           await boxes.for_project(project_of(slug)))
    if not isinstance(ev, dict) or ev.get("type") != "primed" or ev.get("ok") is False:
        why = (ev or {}).get("error") if isinstance(ev, dict) else None
        raise _did_not_arrive(slug, str(why or "the guest hung up while unpacking them"))


@contextlib.asynccontextmanager
async def hold_workspace(slug: str, on_wait=None):
    """Hold a project's workspace (or a plan item's copy of it) for a whole job: pin
    the box the project really runs in, push one copy its turns share, and bring the
    edits home at the end (orchestrator.job_workspace).

    Every step that fails raises, with the reason. It used to pin the shared KVM guest
    whatever the project's box was, and to go on without a word when that failed: on a
    host without KVM the workers then ran on an empty directory and reported "done".
    `on_wait(why)` is told when there is no room for the box yet."""
    proj = project_of(slug)
    op = f"job:{secrets.token_hex(8)}"
    async with contextlib.aclosing(boxes.turn_box(proj)) as room:
        async for what, got in room:
            if what == "box":
                box = got
            elif on_wait is not None:
                on_wait(got)
    # bound like a turn is: the box is in use from here on (never handed to another
    # project that needs room), and the job's turns all land in this one
    if boxes.enabled():
        boxes.bind_op(op, box, proj)
    ctl = boxes.controller(box)
    pinned = held = arrived = broke = False
    push = ckpt = None
    try:
        await ctl.acquire()             # boot + pin for the whole job
        pinned = held = True
        push = await _claim_push(slug, acquire_workspace(slug), ctl)
        if push is not None:
            await prime_workspace(slug)
            push.settle(True)
            if settings.turn_flush_seconds > 0:
                ckpt = asyncio.create_task(_checkpoints(slug, None))
        arrived = True
        yield
    except BaseException:
        broke = True
        raise
    finally:
        if push is not None:
            push.settle(False)          # (no-op once it arrived)
        await _stop_checkpoints(ckpt)
        copy = _pushes.get(slug)            # (the release forgets it)
        try:
            # last out sweeps the shared buffer; with others still on the copy, theirs do
            if held and release_workspace(slug) and arrived:
                try:
                    res = await pull_writes(slug, copy=copy) or {}
                    if res.get("failed"):
                        raise WorkspaceError(workspace_xfer.describe_unapplied(res).strip())
                    if note := workspace_xfer.describe_unapplied(res).strip():
                        log.warning("a job's edits in %s: %s", slug, note)   # refused, held
                except Exception as e:  # noqa: BLE001
                    why = f"{type(e).__name__}: {e}"
                    log.warning("could not bring a job's edits home for %s: %s", slug, why)
                    if not broke:       # the job's own error says more than this one
                        raise WorkspaceError(
                            f"the edits made in {slug} could not be brought back from "
                            f"{box.id}: {why}"[:500]) from e
                else:
                    await _drop_copy(slug, box)
        finally:
            if pinned:
                ctl.release()
            boxes.unbind_op(op)


async def pull_writes(slug: str, op_id: str | None = None, *,
                      copy: _Push | None = None) -> dict:
    """Pull the operation's accumulated guest write buffer and apply it host-side
    (secret refusal + advisory diff gate) — the counterpart to prime_workspace.
    Returns what apply_guest_writes did. Raises when the guest did not hand the buffer
    over (one that hung up while packing it looked like one with nothing to give), and
    BoxRestarted when the guest the copy went into is gone with edits nobody fetched.
    `copy`: which one, for a caller that has released its hold."""
    copy = copy or _pushes.get(slug)          # before any wait: it may be sent again
    lock = _pulls.get(slug)
    if lock is None:
        lock = _pulls[slug] = asyncio.Lock()
    async with lock:
        # a turn that runs now may still write after this pull has read the buffer
        seen = copy.began if copy is not None and not copy.running else None
        box = await boxes.for_project(project_of(slug))
        ev = await _pinned_rpc({"mode": "pull", "active_slug": slug}, box)
        if (copy is not None and copy.ok
                and getattr(boxes.controller(box), "booted_at", None) != copy.boot):
            if copy.home == copy.began:
                return {}                     # nothing was in it that is not here
            raise BoxRestarted(f"{box.id} restarted: what was written in {slug} since its "
                               "edits were last brought home is lost")
        if not isinstance(ev, dict) or ev.get("type") != "staged":
            why = ev.get("error") if isinstance(ev, dict) else None
            raise WorkspaceError(f"the guest did not hand over the edits in {slug}: "
                                 f"{why or 'it hung up'}"[:500])
        res = await workspace_xfer.apply_guest_writes(
            slug, base64.b64decode(ev.get("tar_b64") or ""), op_id)
        if seen is not None:
            copy.home = max(copy.home, seen)
        return res


# What one push_files call may carry: a file the host just wrote and told the
# model to read (a research document), not a way to ship a project.
PUSH_MAX_BYTES = 4 * 1024 * 1024


async def push_files(slug: str, files: dict[str, bytes]) -> bool | None:
    """Put files the HOST just wrote (rel path -> bytes) into the guest's live
    copy of the project, mid-turn. The copy is only built at turn start, so a
    file a host-side tool writes (research's document) is not in it, and the
    next read_file says "no such file" (benchmark-game, 2026-10-01).

    Unlike prime_workspace this leaves the rest of the copy, and the turn's own
    write buffer, alone: the guest writes just these paths and drops its own
    pending copy of them (the host's text is the newer). True when the guest has
    them, False when it could not take them (the caller must say so), None
    outside a brokered guest tool call (a host-run turn reads the host's files)."""
    from ..agent import budget as budget_mod
    op = budget_mod.active_op_id.get()
    if not files or not op or broker.get_turn(op) is None:
        return None
    if sum(len(b) for b in files.values()) > PUSH_MAX_BYTES:
        return False
    try:
        ev = await _pinned_rpc(
            {"mode": "put_files", "active_slug": slug,
             "files": {rel: base64.b64encode(b).decode() for rel, b in files.items()}},
            await boxes.for_project(project_of(slug)))
    except Exception as e:  # noqa: BLE001 — the caller still has the file's head to show
        log.warning("could not put %d file(s) into the guest's %s: %s: %s",
                    len(files), slug, type(e).__name__, e)
        return False
    if not (ev and ev.get("type") == "put" and ev.get("ok")):
        log.warning("the guest did not take %d file(s) for %s: %s", len(files), slug,
                    (ev or {}).get("error") or ev)
        return False
    for rel, data in files.items():
        workspace_xfer.note_shipped(slug, rel, data)
    return True


async def box_rpc(box, spec: dict) -> dict | None:
    """Public one-shot RPC to a box's run-turn server, e.g. {"mode": "ps"}
    (WP4's poller). Does not boot the box: a stopped box raises OSError."""
    return await _guest_rpc(spec, box)
