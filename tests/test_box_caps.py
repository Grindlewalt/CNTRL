"""How many boxes, and how big (config.box_defaults), and what a turn does when there is
no room (boxes.turn_box): it waits, says why, and gives up after a while."""
import asyncio
import types

import pytest

from backend.config import Settings, box_defaults, settings
from backend.vm import boxes, guest_turn

PI = {"vm_guest_ram_budget_mb": 2400, "vm_max_project_boxes": 1, "vm_max_boxes": 4,
      "docker_box_mem_mb": 512, "docker_chat_box_mem_mb": 512, "docker_box_pids": 256,
      "docker_box_cpus": 1.0, "docker_tmpfs_mb": 256}


# --- the numbers ----------------------------------------------------------------------

@pytest.mark.parametrize("ram,cpus", [(3791, 4), (None, None), (1900, 4)])
def test_a_pi_keeps_the_numbers_measured_for_it(ram, cpus):
    assert box_defaults(ram, cpus) == PI
    assert PI == {k: Settings.model_fields[k].default for k in PI}


def test_a_pi_without_kvm_runs_more_boxes_in_the_same_ram():
    d = box_defaults(3791, 4, docker_only=True)
    assert d["vm_guest_ram_budget_mb"] == 2400 and d["vm_max_project_boxes"] == 4


@pytest.mark.parametrize("ram,cpus", [(7900, 4), (15900, 8), (47000, 24), (128000, 64)])
@pytest.mark.parametrize("docker_only", [True, False])
def test_a_bigger_machine_runs_more_and_leaves_room_for_the_rest(ram, cpus, docker_only):
    d = box_defaults(ram, cpus, docker_only)
    assert ram - d["vm_guest_ram_budget_mb"] >= ram * 0.39          # other programs, this app
    assert d["docker_box_cpus"] <= cpus / 2
    assert d["vm_max_project_boxes"] > 1
    assert d["vm_guest_ram_budget_mb"] // d["docker_box_mem_mb"] >= 7   # busy projects at once


def test_the_46_gb_server():
    d = box_defaults(47000, 24, docker_only=True)
    assert (d["vm_guest_ram_budget_mb"], d["docker_box_mem_mb"], d["docker_chat_box_mem_mb"],
            d["docker_box_pids"], d["docker_box_cpus"], d["vm_max_project_boxes"]) == (
        28200, 3840, 1024, 1920, 8.0, 40)


def test_an_explicit_setting_wins(monkeypatch):
    import backend.config as c
    monkeypatch.setattr(c, "host_ram_mb", lambda: 47000)
    monkeypatch.setenv("CNTRL_DOCKER_BOX_MEM_MB", "900")
    monkeypatch.setenv("CNTRL_VM_MAX_PROJECT_BOXES", "2")
    s = Settings(_env_file=None)
    assert (s.docker_box_mem_mb, s.vm_max_project_boxes) == (900, 2)
    assert s.vm_guest_ram_budget_mb == 28200
    # what this derived is not mistaken for the operator's choice
    assert "docker_box_mem_mb" in s.model_fields_set
    assert "vm_guest_ram_budget_mb" not in s.model_fields_set


def test_a_service_does_not_take_the_size_of_a_projects_box(monkeypatch):
    import backend.config as c
    boxes.registry.reset()
    monkeypatch.setattr(c, "host_ram_mb", lambda: 47000)
    s = Settings(_env_file=None, docker_enabled=True, vm_boxes_enabled=True)
    monkeypatch.setattr(boxes, "settings", s)
    try:
        assert boxes.allocate("service", project="a", runtime="docker").mem_mb == 1024
        assert boxes.allocate("project", project="a", runtime="docker").mem_mb == 3840
    finally:
        boxes.registry.reset()


# --- waiting --------------------------------------------------------------------------

@pytest.fixture
def one_box(tmp_env, monkeypatch):
    """Room for one project box at a time."""
    monkeypatch.setattr(settings, "vm_boxes_enabled", True)
    monkeypatch.setattr(settings, "vm_max_project_boxes", 1)
    monkeypatch.setattr(settings, "vm_guest_ram_budget_mb", 10**6)
    monkeypatch.setattr(settings, "vm_box_wait_seconds", 5)
    monkeypatch.setattr(boxes, "WAIT_POLL_SECONDS", 0.01)
    boxes.registry.reset()

    async def prof(slug):
        return {"separate_box": 1, "box_image": "main", "box_runtime": "kvm"}
    monkeypatch.setattr(boxes, "project_profile", prof)

    async def destroy(box, delete_data=False):
        boxes.registry.release(box.id)
    monkeypatch.setattr(boxes, "destroy", destroy)
    yield
    boxes.registry.reset()


async def take(slug, op, log):
    """A turn of `slug`: its box, bound."""
    async for what, got in boxes.turn_box(slug):
        if what == "box":
            boxes.bind_op(op, got, slug)
            log.append(slug)
        else:
            log.append((slug, got))


async def test_a_turn_waits_for_a_box_and_says_why(one_box):
    log = []
    await take("alpha", "op-a", log)
    t = asyncio.create_task(take("beta", "op-b", log))
    await asyncio.sleep(0.1)
    (slug, why) = log[1]
    assert slug == "beta" and "project box cap reached (1/1)" in why and len(log) == 2
    assert boxes.budget()["waiting"] == 1
    boxes.unbind_op("op-a")                         # alpha's turn ends: its box is idle
    await asyncio.wait_for(t, 2)
    assert log[-1] == "beta" and boxes.budget()["waiting"] == 0
    assert boxes.op_box("op-b") == "p-beta"


async def test_first_come_first_served(one_box):
    log = []
    await take("alpha", "op-a", log)
    ts = []
    for s in ("beta", "gamma"):
        ts.append(asyncio.create_task(take(s, f"op-{s}", log)))
        await asyncio.sleep(0.03)
    boxes.unbind_op("op-a")
    # a newcomer at the very moment there is room does not take it
    ts.append(asyncio.create_task(take("delta", "op-delta", log)))
    for s in ("beta", "gamma", "delta"):
        for _ in range(200):
            if s in log:
                break
            await asyncio.sleep(0.01)
        assert [x for x in log if isinstance(x, str)][-1] == s
        boxes.unbind_op(f"op-{s}")
    await asyncio.gather(*ts)


async def test_a_reason_that_keeps_changing_is_not_repeated_every_poll(one_box, monkeypatch):
    log, n = [], iter(range(10**6))
    await take("alpha", "op-a", log)

    async def full(slug):
        raise boxes.BoxCapError(f"no room {next(n)}")
    monkeypatch.setattr(boxes, "for_project", full)
    t = asyncio.create_task(take("beta", "op-b", log))
    await asyncio.sleep(0.2)
    t.cancel()
    await asyncio.gather(t, return_exceptions=True)
    assert next(n) > 3 and len(log) == 2


async def test_the_wait_ends(one_box, monkeypatch):
    monkeypatch.setattr(settings, "vm_box_wait_seconds", 0.1)
    log = []
    await take("alpha", "op-a", log)
    with pytest.raises(boxes.BoxCapError, match="no box became free.*project box cap"):
        await asyncio.wait_for(take("beta", "op-b", log), 2)
    assert not boxes._waiting


async def test_what_can_never_fit_does_not_wait(one_box, monkeypatch):
    monkeypatch.setattr(settings, "vm_guest_ram_budget_mb", 100)
    with pytest.raises(boxes.BoxCapError, match="RAM budget"):
        await asyncio.wait_for(take("alpha", "op-a", []), 1)


async def test_a_stopped_turn_leaves_the_queue(one_box):
    log = []
    await take("alpha", "op-a", log)
    gen = guest_turn.guest_turn(5, "s", [], active_slug="beta", op_id="op-b")
    first, second = await gen.__anext__(), await gen.__anext__()
    assert first["type"] == "waiting" and "waiting for a box" in first["reason"]
    # a client that does not know the event still shows a line
    assert second["type"] == "think" and "waiting for a box" in second["text"]
    assert len(boxes._waiting) == 1
    await gen.aclose()
    assert not boxes._waiting and boxes.op_box("op-b") is None


# --- one box, many agents -------------------------------------------------------------

def test_a_containers_limits_follow_its_size(tmp_env, monkeypatch):
    from backend.vm import docker_runtime as dr
    monkeypatch.setattr(settings, "vm_boxes_enabled", True)
    monkeypatch.setattr(settings, "docker_enabled", True)
    monkeypatch.setattr(settings, "vm_guest_ram_budget_mb", 10**6)
    monkeypatch.setattr(settings, "docker_tmpfs_mb", 480)
    boxes.registry.reset()

    def spec(mem, slug):
        b = boxes.allocate("project", project=slug, runtime="docker", mem_mb=mem)
        argv = dr.run_spec(b, types.SimpleNamespace(oci_runtime=None, apparmor=False))
        dr.validate_spec(argv, b)
        return {t.split(":")[0]: int(t.split("size=")[1].split("m")[0])
                for i, t in enumerate(argv) if argv[i - 1] == "--tmpfs"}
    monkeypatch.setattr(settings, "vm_max_project_boxes", 9)
    monkeypatch.setattr(settings, "vm_max_boxes", 9)
    try:
        assert spec(512, "pi")["/opt/jarvis"] == 256        # as measured on the Pi
        big = spec(3840, "big")
        assert big["/opt/jarvis"] == 2560 and big["/tmp"] == 480
    finally:
        boxes.registry.reset()
