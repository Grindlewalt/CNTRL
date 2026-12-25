"""An orchestrated job's workspace (orchestrator.job_workspace): it pins the box the
project really runs in, whatever the runtime, and says so when the files cannot go in
or come back. It used to pin lifecycle.vm (the shared KVM guest) and swallow the error:
on a host without KVM no workspace was ever pushed, so an item reported "done" with
zero files (2026-12-24, the orchestration audit)."""
import asyncio

import pytest

from backend import orchestrator
from backend.config import settings
from backend.vm import boxes, guest_turn as gt, lifecycle


class Ctl:
    """A box controller that counts pins."""

    def __init__(self, fail=None):
        self.fail, self.pins, self.taken, self.idle_since = fail, 0, 0, 0.0
        self.booted_at = 1.0

    @property
    def inflight(self):
        return self.pins

    def running(self):
        return self.taken > 0

    async def acquire(self):
        if self.fail:
            raise self.fail
        self.pins += 1
        self.taken += 1

    def release(self):
        self.pins -= 1


@pytest.fixture
def box(tmp_env, monkeypatch):
    """Project `alpha` runs in its own Docker box; the shared KVM guest cannot start."""
    monkeypatch.setattr(settings, "vm_boxes_enabled", True)
    monkeypatch.setattr(settings, "docker_enabled", True)
    monkeypatch.setattr(settings, "vm_guest_ram_budget_mb", 10**6)
    boxes.registry.reset()

    async def prof(slug):
        return {"separate_box": 1, "box_image": "main", "box_runtime": "docker"}
    monkeypatch.setattr(boxes, "project_profile", prof)

    async def no_kvm():
        raise lifecycle.VMError("no golden image: /dev/kvm is missing")
    monkeypatch.setattr(lifecycle.vm, "acquire", no_kvm)
    b = boxes.allocate("project", project="alpha", runtime="docker")
    b.ctl = Ctl()
    yield b
    gt._ws_holds.clear()
    boxes.registry.reset()


@pytest.fixture
def rpcs(monkeypatch):
    """Every one-shot guest RPC as (mode, box id); the replies can be changed."""
    seen = []
    replies = {"prime": {"type": "primed"}, "pull": {"type": "staged", "tar_b64": ""}}

    async def rpc(spec, box=None):
        seen.append((spec["mode"], box.id if box is not None else "shared"))
        r = replies.get(spec["mode"])
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(gt, "_guest_rpc", rpc)
    monkeypatch.setattr(gt.workspace_xfer, "build_merged_tar", lambda s: b"x")
    return seen, replies


async def test_a_job_pins_and_primes_the_projects_own_docker_box(box, rpcs):
    seen, _ = rpcs
    async with orchestrator.job_workspace("alpha", top_level=True):
        assert box.ctl.pins == 1, "the project's own box is not pinned"
        assert seen == [("prime", "p-alpha")]
        assert gt._ws_holds.get("alpha") == 1
    assert ("pull", "p-alpha") in seen, "the edits were never pulled back"
    assert box.ctl.pins == 0 and "alpha" not in gt._ws_holds


async def test_a_box_that_cannot_start_fails_the_job_with_the_reason(box, rpcs):
    box.ctl.fail = boxes.BoxError("docker daemon unavailable: is it running?")
    with pytest.raises(Exception, match="docker daemon unavailable"):
        async with orchestrator.job_workspace("alpha", top_level=True):
            raise AssertionError("the job ran without its files")
    assert "alpha" not in gt._ws_holds and box.ctl.pins == 0


@pytest.mark.parametrize("reply", [
    None, {"type": "primed", "ok": False, "error": "OSError: [Errno 28] No space left on device"},
    ConnectionResetError("gone")])
async def test_a_copy_that_did_not_arrive_fails_the_job(box, rpcs, reply):
    """prime_workspace ignored a guest that hung up (None) while unpacking."""
    _, replies = rpcs
    replies["prime"] = reply
    with pytest.raises(Exception, match="(?i)project's files|gone") as e:
        async with orchestrator.job_workspace("alpha", top_level=True):
            raise AssertionError("the job ran without its files")
    if isinstance(reply, dict):
        assert "No space left" in str(e.value)
    assert "alpha" not in gt._ws_holds and box.ctl.pins == 0


@pytest.mark.parametrize("reply", [
    ConnectionRefusedError("no guest"), None,
    {"type": "error", "error": "OSError: [Errno 28] No space left on device"}])
async def test_edits_that_cannot_come_back_fail_the_job(box, rpcs, reply):
    """A guest that hung up while packing them (None) read as "nothing to bring back"."""
    seen, replies = rpcs
    replies["pull"] = reply
    with pytest.raises(Exception, match="(?i)could not be brought back"):
        async with orchestrator.job_workspace("alpha", top_level=True):
            pass
    assert ("drop", "p-alpha") not in seen
    assert "alpha" not in gt._ws_holds and box.ctl.pins == 0


async def test_the_jobs_own_error_wins_over_the_pull_that_failed_after_it(box, rpcs):
    _, replies = rpcs
    replies["pull"] = ConnectionRefusedError("no guest")
    with pytest.raises(ValueError, match="the item broke"):
        async with orchestrator.job_workspace("alpha", top_level=True):
            raise ValueError("the item broke")
    assert "alpha" not in gt._ws_holds and box.ctl.pins == 0


async def test_a_nested_job_touches_nothing(box, rpcs):
    seen, _ = rpcs
    async with orchestrator.job_workspace("alpha", top_level=False):
        pass
    async with orchestrator.job_workspace(None, top_level=True):
        pass
    assert seen == [] and box.ctl.taken == 0


async def test_a_job_on_a_project_a_chat_already_holds_does_not_push_again(box, rpcs):
    seen, _ = rpcs
    assert gt.acquire_workspace("alpha")            # a live chat owns the copy
    async with orchestrator.job_workspace("alpha", top_level=True):
        assert seen == []
    assert gt._ws_holds.get("alpha") == 1 and box.ctl.pins == 0
    assert ("pull", "p-alpha") not in seen          # the chat brings the buffer home


async def test_the_pinned_box_is_not_given_away_while_the_job_boots_it(box, rpcs, monkeypatch):
    """A box is idle by the numbers until acquire returns; another project's turn
    looking for room must not destroy it under the job."""
    gate, entered = asyncio.Event(), asyncio.Event()

    async def slow():
        entered.set()
        await gate.wait()
        box.ctl.pins += 1
    box.ctl.acquire = slow

    async def job():
        async with orchestrator.job_workspace("alpha", top_level=True):
            pass
    t = asyncio.create_task(job())
    await asyncio.wait_for(entered.wait(), 5)
    assert boxes.idle_project_box() is None
    gate.set()
    await asyncio.wait_for(t, 5)
    assert boxes.idle_project_box() is box


async def test_a_funnel_whose_box_will_not_start_ends_with_an_error(box, rpcs, monkeypatch):
    """run_job over HTTP: the SSE tail waits for job_final and the head row for a
    rollup, whatever happened."""
    from backend import bus
    from backend.db import get_db, init_db
    await init_db()
    box.ctl.fail = boxes.BoxError("docker daemon unavailable")
    said = []
    monkeypatch.setattr(bus, "publish", lambda chan, ev: said.append(ev))
    monkeypatch.setattr(bus, "close_job", lambda j: said.append({"type": "closed"}))
    out = await orchestrator.run_job("job-x", "build it", "alpha", title="t")
    assert "docker daemon unavailable" in out["rollup"]
    kinds = [e["type"] for e in said]
    assert "error" in kinds and kinds[-2:] == ["job_final", "closed"]
    db = await get_db()
    try:
        async with db.execute("SELECT rollup FROM conversations WHERE id = ?",
                              (out["root_id"],)) as cur:
            assert "docker daemon unavailable" in (await cur.fetchone())["rollup"]
    finally:
        await db.close()
