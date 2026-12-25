"""How many agents work at once on this server, and who goes next.

One agent turn is one slot: a spawned agent, a plan item, a funnel worker, an
agent the operator started, a scheduled run (vm/turn.py takes it, so nothing has
to remember to). A chat turn takes none: the operator is watching it. The limit
is settings.agents_max_working, or auto_limit() when that is 0.

It is a different number from the box caps (vm_box_cpus and friends, which bound
what ONE box may use). Those protect the host from a build that runs away; this
one bounds how many loops are thinking, reading and running commands at the same
time across all of them.

These rules keep it honest:

- An agent that is WAITING holds no slot. A parent waiting for its children, or
  for the operator, gives its slot up for the wait (`parked`) and takes one back
  after. Without that, as many waiting parents as there are slots would stop every
  child they wait for, for good.
  The same for one waiting for a box (boxes.turn_box, the queue for room on this
  machine): it gives its slot up and asks again once it has the box. So whoever
  holds a slot has its box, and the two queues cannot wait for each other.
- The queue is fair between parents, not between agents: a free slot goes to the
  parent with the fewest agents working (the one served longest ago on a tie), so
  one that asked for fifty does not hold up one that asked for two.
- A parent coming back from its wait goes first. It has work in hand, and the
  agents it waited for have just made room.

Everything is in this process and on its one event loop: there is no await between
a check and the change it allows.
"""
from __future__ import annotations

import asyncio
import contextlib
import os

from .config import settings

QUEUE_BEAT_S = 15.0

_turns: dict[str, str] = {}      # op_id -> the parent it counts against; every turn in here
_entered: dict[str, int] = {}    # op_id -> enter() calls without their leave()
_held: dict[str, str] = {}       # ...and the ones that hold a slot now
_parked: dict[str, int] = {}     # op_id -> waits it is inside of
_waiting: list["Ticket"] = []    # in the order they came
_served: dict[str, int] = {}     # parent -> when it last got a slot
_clock = 0


def _host_mb() -> int:
    """RAM this process may use, in MB: the host's, or its container's if less."""
    try:
        mb = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2**20
    except (ValueError, OSError, AttributeError):
        return 4096
    try:
        with open("/sys/fs/cgroup/memory.max") as f:
            cap = f.read().strip()
        if cap.isdigit():
            mb = min(mb, int(cap) // 2**20)
    except OSError:
        pass
    return mb


def auto_limit(cpus: int | None = None, ram_mb: int | None = None) -> int:
    """Three agents per CPU, one per GB of RAM, whichever is less, in 3..32. An
    agent spends most of its time waiting for the model, so there are more of them
    than CPUs; what it costs the host is its files and commands, so RAM bounds it
    too. A 4 GB Raspberry Pi gets 4, an 8-core machine with 32 GB gets 24."""
    cpus = cpus or os.cpu_count() or 2
    # the kernel keeps a little for itself: "4 GB" reads as about 3,800 MB
    gb = round((ram_mb or _host_mb()) / 1024)
    return max(3, min(32, cpus * 3, gb))


def limit() -> int:
    return settings.agents_max_working if settings.agents_max_working > 0 else auto_limit()


class Ticket:
    """One turn's place in the queue. Granted at once when there is room."""

    def __init__(self, op: str, key: str, back: bool = False):
        self.op, self.key, self.back = op, key, back
        self.granted = asyncio.Event()

    async def wait(self, timeout: float | None = None) -> bool:
        try:
            await asyncio.wait_for(self.granted.wait(), timeout)
        except asyncio.TimeoutError:
            pass
        return self.granted.is_set()

    def reason(self) -> str:
        """Why it is not working yet, for a person to read."""
        ahead = _waiting.index(self) if self in _waiting else 0
        n = len(_held)
        return (f"queued: {n} agent{'' if n == 1 else 's'} working now, the most this "
                "server runs at once" + (f"; {ahead} asked earlier" if ahead else ""))


def _pick() -> Ticket:
    back = next((t for t in _waiting if t.back), None)
    if back is not None:
        return back
    load: dict[str, int] = {}
    for key in _held.values():
        load[key] = load.get(key, 0) + 1
    # min() keeps the first of equals: within one parent, in the order they came
    return min(_waiting, key=lambda t: (load.get(t.key, 0), _served.get(t.key, 0)))


def _grant() -> None:
    global _clock
    while _waiting and len(_held) < limit():
        t = _pick()
        _waiting.remove(t)
        _held[t.op] = t.key
        _clock += 1
        _served[t.key] = _clock
        t.granted.set()
    if not _turns:
        _served.clear()


def enter(op: str, key: str) -> Ticket:
    """Ask for a slot for the turn `op`, spawned by `key`. Pair it with leave().
    Inside `held` for the same turn it is that slot, not a second one."""
    _entered[op] = _entered.get(op, 0) + 1
    if op in _turns:
        t = Ticket(op, _turns[op])
        t.granted.set()
        return t
    _turns[op] = key
    return _ask(Ticket(op, key))


@contextlib.asynccontextmanager
async def held(op: str, key: str, on_wait=None):
    """Hold the slot of the turn `op` from before the turn starts: a batch child, so
    that nothing is prepared for one still queued and they start in order, and a job
    worker. `on_wait(reason)` is called when it has to queue and every QUEUE_BEAT_S."""
    ticket = enter(op, key)
    try:
        while not ticket.granted.is_set():
            if on_wait is not None:
                on_wait(ticket.reason())
            await ticket.wait(QUEUE_BEAT_S)
        yield
    finally:
        leave(op)


def _ask(t: Ticket) -> Ticket:
    _waiting.append(t)
    _grant()
    return t


def leave(op: str) -> None:
    """The turn is over, wherever it was: working, queued or waiting."""
    _entered[op] = _entered.get(op, 0) - 1
    if _entered[op] > 0:
        return
    del _entered[op]
    _turns.pop(op, None)
    _held.pop(op, None)
    for t in [t for t in _waiting if t.op == op]:
        _waiting.remove(t)
        t.granted.set()              # nobody may be left waiting on it
    _grant()


def aside(op: str) -> None:
    """The turn `op` starts to wait for something: its slot is free. Pair it with
    back()."""
    if op not in _turns:
        return
    _parked[op] = _parked.get(op, 0) + 1
    if _held.pop(op, None) is not None:
        _grant()


def back(op: str, *, queue: bool = True) -> Ticket:
    """The wait is over: a ticket for its slot (granted at once when it has nothing to
    wait for). Without `queue` it just has it again: for a turn that is ending, whose
    leave() is about to take it back."""
    t = Ticket(op, _turns.get(op, op), back=True)
    n = _parked.pop(op, 0) - 1
    if n > 0:
        _parked[op] = n
    elif op in _turns and op not in _held:
        if queue:
            return _ask(t)
        _held[op] = _turns[op]
    t.granted.set()
    return t


@contextlib.asynccontextmanager
async def parked(op: str | None):
    """Wait for something without holding a slot. Nothing to do for a turn that has
    none (a chat). Calls may overlap: the slot comes back when the last one ends."""
    if op not in _turns:
        yield
        return
    aside(op)
    gone = False
    try:
        yield
    except (asyncio.CancelledError, GeneratorExit):
        gone = True
        raise
    finally:
        # a cancelled call: most likely the turn is ending, and it must not queue here
        # to find out
        await back(op, queue=not gone).wait()


def queued(op: str) -> str | None:
    """Why this turn is not working yet, or None when it is."""
    t = next((t for t in _waiting if t.op == op), None)
    return t.reason() if t is not None else None


def snapshot() -> dict:
    return {"limit": limit(), "working": len(_held), "queued": len(_waiting)}


def reset_for_tests() -> None:
    for d in (_turns, _entered, _held, _parked, _served):
        d.clear()
    _waiting.clear()
