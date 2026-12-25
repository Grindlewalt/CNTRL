"""Who sends a project's files into its box when several turns share the copy
(guest_turn._claim_push). The copy is built in a thread, so the turns that join one have
to wait until it is in the guest; and a turn whose parent never sent one sends its own
instead of working in an empty directory (2026-12-24, the orchestration audit)."""
import asyncio
import json
import socket
import types

import pytest

from backend.vm import boxes, guest_turn as gt


class Box:
    """A box whose guest answers every connection with `serve(spec)`'s events."""

    def __init__(self, monkeypatch):
        self.specs, self.serve = [], self._ok
        self.ctl = types.SimpleNamespace(booted_at=1.0, acquire=self._acquire,
                                         release=lambda: None)
        self.box = types.SimpleNamespace(
            is_shared=True, id="shared", kind="shared", project=None, joined=set(),
            transport=types.SimpleNamespace(connect=self._connect))
        self.tasks = []

        async def for_project(slug):
            return self.box
        monkeypatch.setattr(boxes, "for_project", for_project)
        monkeypatch.setattr(boxes, "shared", lambda: self.box)
        monkeypatch.setattr(boxes, "controller", lambda b: self.ctl)
        monkeypatch.setattr(gt.workspace_xfer, "build_merged_tar", lambda s: b"tar")

    async def _acquire(self):
        return None

    async def _connect(self, port):
        a, b = socket.socketpair()
        a.setblocking(False)
        b.setblocking(False)
        self.tasks.append(asyncio.create_task(self._guest(b)))
        return a

    async def _guest(self, s):
        loop = asyncio.get_running_loop()
        buf = b""
        while b"\n" not in buf:
            c = await loop.sock_recv(s, 65536)
            if not c:
                break
            buf += c
        try:
            if buf:
                spec = json.loads(buf)
                self.specs.append(spec)
                async for ev in self.serve(spec):
                    await loop.sock_sendall(s, (json.dumps(ev) + "\n").encode())
        except OSError:
            pass
        finally:
            s.close()

    async def _ok(self, spec):
        if spec.get("mode") == "pull":
            yield {"type": "staged", "tar_b64": ""}
        elif spec.get("mode"):
            yield {"type": {"prime": "primed", "drop": "dropped"}[spec["mode"]], "ok": True}
        else:
            if spec.get("workspace_tar_b64"):
                yield {"type": "workspace", "ok": True}
            yield {"type": "final", "content": "done"}
            if spec.get("workspace_tar_b64"):
                yield {"type": "staged", "tar_b64": ""}

    @property
    def turns(self):
        return [(s["conversation_id"], bool(s.get("workspace_tar_b64")))
                for s in self.specs if not s.get("mode")]


@pytest.fixture
def guest(tmp_env, monkeypatch):
    async def applied(*a, **k):
        return {}
    monkeypatch.setattr(gt.workspace_xfer, "apply_guest_writes", applied)
    b = Box(monkeypatch)
    yield b
    gt._ws_holds.clear()
    gt._pushes.clear()


async def turn(cid, slug="alpha", push=False):
    return [ev async for ev in gt.guest_turn(cid, "s", [], active_slug=slug,
                                             push_workspace=push)]


async def test_a_nested_turn_with_no_copy_to_share_sends_its_own(guest):
    evs = await asyncio.wait_for(turn(1), 5)
    assert guest.turns == [(1, True)] and evs[-1]["content"] == "done"
    assert not gt._ws_holds


async def test_a_nested_turn_shares_the_copy_its_parent_sent(guest):
    assert gt.acquire_workspace("alpha")
    await asyncio.wait_for(turn(1), 5)
    assert guest.turns == [(1, False)]


async def test_a_joiner_waits_until_the_copy_is_in_the_guest(guest):
    gate = asyncio.Event()

    async def serve(spec):
        if spec.get("workspace_tar_b64"):
            await gate.wait()               # still unpacking
        async for ev in guest._ok(spec):
            yield ev
    guest.serve = serve
    a = asyncio.create_task(turn(1, push=True))
    while not guest.turns:
        await asyncio.sleep(0.01)
    b = asyncio.create_task(turn(2, push=True))
    await asyncio.sleep(0.1)
    assert guest.turns == [(1, True)], "the joiner ran before the files were there"
    gate.set()
    await asyncio.wait_for(asyncio.gather(a, b), 5)
    assert guest.turns == [(1, True), (2, False)]


async def test_a_joiner_sends_the_copy_when_the_first_turn_was_stopped(guest):
    async def serve(spec):
        if spec.get("conversation_id") == 1:
            await asyncio.Event().wait()
        async for ev in guest._ok(spec):
            yield ev
    guest.serve = serve
    a = asyncio.create_task(turn(1, push=True))
    while not guest.turns:
        await asyncio.sleep(0.01)
    b = asyncio.create_task(turn(2, push=True))
    await asyncio.sleep(0.05)
    a.cancel()
    await asyncio.gather(a, return_exceptions=True)
    await asyncio.wait_for(b, 5)
    assert guest.turns == [(1, True), (2, True)]
    assert not gt._ws_holds and not gt._pushes


async def test_files_that_do_not_fit_end_the_turn_with_the_reason(guest):
    async def serve(spec):
        yield {"type": "workspace", "ok": False,
               "error": "OSError: [Errno 28] No space left on device"}
    guest.serve = serve
    with pytest.raises(gt.WorkspaceError, match="No space left.*out of memory"):
        await asyncio.wait_for(turn(1, push=True), 5)
    assert not gt._ws_holds
    # nothing was unpacked, so nothing is asked back
    assert [s.get("mode") for s in guest.specs] == [None]


async def test_a_box_that_restarted_gets_the_files_again(guest):
    """A plan holds the copy for hours; its box crashed and came back empty."""
    assert gt.acquire_workspace("alpha")                    # the plan's hold
    p = await gt._claim_push("alpha", True, guest.ctl)
    p.settle(True)
    await asyncio.wait_for(turn(1), 5)
    guest.ctl.booted_at = 2.0
    await asyncio.wait_for(turn(2), 5)
    await asyncio.wait_for(turn(3), 5)
    assert guest.turns == [(1, False), (2, True), (3, False)]


async def test_a_finished_items_copy_is_deleted_and_a_projects_is_kept(guest):
    from backend import worktrees
    key = worktrees.work_key("alpha", "job1", "i1")
    async with gt.hold_workspace(key):
        await turn(1, slug=key)
    assert [s.get("mode") for s in guest.specs] == ["prime", None, "pull", "drop"]
    guest.specs.clear()
    async with gt.hold_workspace("alpha"):
        pass
    assert [s.get("mode") for s in guest.specs] == ["prime", "pull"]


async def test_a_copy_whose_edits_did_not_come_home_is_kept(guest):
    from backend import worktrees
    key = worktrees.work_key("alpha", "job1", "i1")

    async def serve(spec):
        if spec.get("mode") == "pull":
            return                          # hangs up
        async for ev in guest._ok(spec):
            yield ev
    guest.serve = serve
    with pytest.raises(gt.WorkspaceError, match="could not be brought back"):
        async with gt.hold_workspace(key):
            await turn(1, slug=key)
    assert "drop" not in [s.get("mode") for s in guest.specs]
    assert not gt._ws_holds and not gt._pushes
