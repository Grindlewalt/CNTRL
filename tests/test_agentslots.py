"""The server-wide limit on agents working at once (backend/agentslots.py): the
size, the fair queue, and the rule that a waiting agent holds no slot."""
import asyncio

import pytest

from backend import agentslots as slots
from backend.config import settings


@pytest.fixture(autouse=True)
def clean():
    slots.reset_for_tests()
    yield
    slots.reset_for_tests()


@pytest.fixture
def two(monkeypatch):
    monkeypatch.setattr(settings, "agents_max_working", 2)


@pytest.mark.parametrize("cpus,ram,want", [
    (4, 3_800, 4),          # a 4 GB Pi, as its kernel counts
    (4, 8_000, 8),
    (8, 32_000, 24),        # the CPUs bound it
    (2, 64_000, 6),
    (64, 256_000, 32),      # never more than 32 without being asked
    (1, 512, 3)])           # never fewer than 3: a parent, a child and one more
def test_the_default_follows_the_host(cpus, ram, want):
    assert slots.auto_limit(cpus, ram) == want


def test_the_setting_wins(monkeypatch):
    monkeypatch.setattr(settings, "agents_max_working", 7)
    assert slots.limit() == 7
    monkeypatch.setattr(settings, "agents_max_working", 0)
    assert slots.limit() == slots.auto_limit()


async def test_no_more_than_the_limit_and_the_reason_is_said(two):
    a, b, c = (slots.enter(op, "p") for op in "abc")
    assert a.granted.is_set() and b.granted.is_set() and not c.granted.is_set()
    assert "2 agents working" in slots.queued("c") and slots.queued("a") is None
    slots.leave("a")
    assert await c.wait(1)
    assert slots.snapshot() == {"limit": 2, "working": 2, "queued": 0}


async def test_a_parent_of_two_is_not_behind_a_parent_of_fifty(two):
    for i in range(50):
        slots.enter(f"big{i}", "big")
    small = [slots.enter(f"small{i}", "small") for i in range(2)]
    slots.leave("big0")
    assert small[0].granted.is_set()        # the first free slot, past 48 that asked earlier
    slots.leave("big1")
    # one each now: the one served longest ago is next, and it is `big`
    assert slots._held["big2"] == "big" and not small[1].granted.is_set()


async def test_within_one_parent_it_is_first_come(two):
    ts = [slots.enter(f"a{i}", "p") for i in range(5)]
    for i in range(3):
        slots.leave(f"a{i}")
    assert [t.granted.is_set() for t in ts] == [True] * 5


async def test_a_waiting_parent_holds_no_slot_and_comes_back_first(two):
    slots.enter("parent", "chat")
    slots.enter("other", "x")
    child = slots.enter("child", "parent")
    late = slots.enter("late", "y")
    assert not child.granted.is_set()
    async with slots.parked("parent"):
        assert child.granted.is_set()       # the parent's slot
        slots.leave("child")
        assert late.granted.is_set()
        back = asyncio.create_task(asyncio.sleep(0))
        await back
        waiting = asyncio.create_task(_leave_soon("late"))
    # it had to wait for `late`, and nothing that queued meanwhile went before it
    await waiting
    assert "parent" in slots._held


async def _leave_soon(op):
    slots.enter("newcomer", "z")
    await asyncio.sleep(0.02)
    slots.leave(op)


async def test_nested_waits_give_the_slot_back_once(two):
    slots.enter("p", "chat")
    async with slots.parked("p"):
        async with slots.parked("p"):
            assert "p" not in slots._held
        assert "p" not in slots._held
    assert "p" in slots._held and not slots._parked


async def test_a_cancelled_wait_leaves_nothing_behind(two):
    slots.enter("p", "chat")

    async def wait():
        async with slots.parked("p"):
            await asyncio.sleep(30)
    t = asyncio.create_task(wait())
    await asyncio.sleep(0)
    t.cancel()
    await asyncio.gather(t, return_exceptions=True)
    slots.leave("p")
    # ...in the other order too: the turn is over before its call is unwound
    slots.enter("q", "chat")
    t = asyncio.create_task(_park_forever("q"))
    await asyncio.sleep(0)
    slots.leave("q")
    t.cancel()
    await asyncio.gather(t, return_exceptions=True)
    assert slots.snapshot()["working"] == 0 and not slots._waiting


async def _park_forever(op):
    async with slots.parked(op):
        await asyncio.sleep(30)


async def test_a_turn_that_ends_while_it_queues_to_come_back_is_let_go(two):
    slots.enter("p", "chat")

    async def wait():
        async with slots.parked("p"):
            slots.enter("a", "p")
            slots.enter("b", "p")
    t = asyncio.create_task(wait())
    await asyncio.sleep(0.01)
    assert not t.done()
    slots.leave("p")
    await asyncio.wait_for(t, 1)


async def test_a_chat_has_no_slot_to_give_up(two):
    async with slots.parked("chat:1"):
        pass
    assert slots.snapshot()["working"] == 0
