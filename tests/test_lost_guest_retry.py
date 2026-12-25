"""One more try for a worker whose guest was lost (orchestrator.transient). It was not
safe while the job's only workspace copy lived in that guest: the second try saw an empty
project and could write new files over the real ones. Now the box that comes back gets the
project's files again before anyone works in it. Two things have to hold with it: what a
finished worker wrote is in the project before its part counts as done, and asking a box
that restarted for the edits is an error, not "there were none"."""
import asyncio

import pytest

from backend import orchestrator
from backend.vm import guest_turn as gt
from tests.test_workspace_handoff import Box, turn


@pytest.fixture
async def guest(tmp_env, monkeypatch):
    from backend.db import init_db
    await init_db()
    monkeypatch.setattr(orchestrator, "RETRY_WAIT_S", 0)
    b = Box(monkeypatch)
    b.applied = []

    async def applied(slug, tar, op_id=None):
        b.applied.append(slug)
        return {}
    monkeypatch.setattr(gt.workspace_xfer, "apply_guest_writes", applied)
    yield b
    gt._ws_holds.clear()
    gt._pushes.clear()
    gt._pulls.clear()                       # a failed pull's traceback keeps its lock


def _split(monkeypatch, *titles):
    async def decompose(brief, kind, files=""):
        return [{"kind": "subagent", "title": t} for t in titles] if kind == "head" else []

    async def rollup(brief, output):
        return output
    monkeypatch.setattr(orchestrator, "_decompose", decompose)
    monkeypatch.setattr(orchestrator, "_rollup", rollup)


async def test_a_worker_whose_guest_was_lost_is_tried_again_with_the_files(guest, monkeypatch):
    _split(monkeypatch, "audit the api")
    n = 0

    async def serve(spec):
        nonlocal n
        if not spec.get("mode"):
            n += 1
            if n == 1:                       # the container dies: next boot is a new one
                yield {"type": "token", "content": "par"}
                guest.ctl.booted_at = 2.0
                return
        async for ev in guest._ok(spec):
            yield ev
    guest.serve = serve
    out = await asyncio.wait_for(orchestrator.run_job("job-1", "audit", "alpha"), 10)
    assert out["status"] == "done" and out["failed"] == []
    assert [has_files for _, has_files in guest.turns] == [False, True], \
        "the second try ran without the project's files"
    again = guest.specs[[i for i, s in enumerate(guest.specs) if not s.get("mode")][1]]
    text = again["history"][-1]["content"]
    assert "earlier attempt" in text and "may be missing" in text


async def test_a_worker_is_done_only_when_its_edits_are_home(guest, monkeypatch):
    """Its box died after it answered and before anyone fetched its files."""
    _split(monkeypatch, "audit the api")
    n = 0

    async def serve(spec):
        nonlocal n
        async for ev in guest._ok(spec):
            yield ev
        if not spec.get("mode"):
            n += 1
            if n == 1:
                guest.ctl.booted_at = 2.0
    guest.serve = serve
    out = await asyncio.wait_for(orchestrator.run_job("job-2", "audit", "alpha"), 10)
    assert len(guest.turns) == 2, "a part whose files were lost was reported done"
    assert out["status"] == "done"


async def test_a_box_that_restarted_has_no_edits_to_give_and_says_so(guest):
    async with gt.hold_workspace("alpha"):
        await turn(1)
        await gt.pull_writes("alpha")
        await turn(2)                         # its edits are only in the box
        guest.ctl.booted_at = 2.0
        with pytest.raises(gt.BoxRestarted, match="restarted"):
            await gt.pull_writes("alpha")
        await turn(3)                         # sends the files again, and is fetched
        assert [has for _, has in guest.turns] == [False, False, True]
        await gt.pull_writes("alpha")


async def test_a_job_whose_edits_were_all_home_does_not_fail_with_its_box(guest):
    """The box died while the job was only writing its summary: nothing was lost."""
    async with gt.hold_workspace("alpha"):
        await turn(1)
        await gt.pull_writes("alpha")
        guest.ctl.booted_at = 2.0


async def test_edits_a_running_worker_still_makes_are_not_counted_as_home(guest):
    gate = asyncio.Event()

    async def serve(spec):
        if spec.get("conversation_id") == 1:
            await gate.wait()
        async for ev in guest._ok(spec):
            yield ev
    guest.serve = serve
    with pytest.raises(gt.WorkspaceError, match="restarted"):
        async with gt.hold_workspace("alpha"):
            t = asyncio.create_task(turn(1))
            while not guest.turns:
                await asyncio.sleep(0.01)
            await gt.pull_writes("alpha")     # a sibling finished meanwhile
            gate.set()
            await t
            guest.ctl.booted_at = 2.0


async def test_a_pull_that_waited_for_another_still_sees_the_restart(guest, monkeypatch):
    """By its turn the copy may have been sent again: the new one lacks those edits."""
    gate = asyncio.Event()

    async def slow(slug, tar, op_id=None):
        await gate.wait()
        return {}
    async with gt.hold_workspace("alpha"):
        await turn(1)
        monkeypatch.setattr(gt.workspace_xfer, "apply_guest_writes", slow)
        first = asyncio.create_task(gt.pull_writes("alpha"))
        await asyncio.sleep(0.05)
        await turn(2)
        second = asyncio.create_task(gt.pull_writes("alpha"))
        await asyncio.sleep(0.05)
        guest.ctl.booted_at = 2.0
        sent_again = await gt._claim_push("alpha", False, guest.ctl)
        gate.set()
        await first
        with pytest.raises(gt.BoxRestarted):
            await second
        sent_again.settle(True)


async def test_two_pulls_never_apply_out_of_order(guest, monkeypatch):
    """Many workers finish at once: an older buffer applied after a newer one would put
    old text back."""
    running, most = 0, 0

    async def slow(slug, tar, op_id=None):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.02)
        running -= 1
        return {}
    monkeypatch.setattr(gt.workspace_xfer, "apply_guest_writes", slow)
    await asyncio.gather(*(gt.pull_writes("alpha") for _ in range(4)))
    assert most == 1


def test_a_lost_guest_is_worth_one_more_try():
    assert orchestrator.transient(gt.GuestStreamError("guest closed the connection mid-turn"))
    # a copy that does not fit will not fit the second time either
    assert not orchestrator.transient(gt.WorkspaceError("No space left on device"))
