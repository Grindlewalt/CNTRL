"""A provider that refuses calls for a while (429, 529, a 503 before any text) is
waited out on the host, not a dead turn: Retry-After is honored, the waits grow, the
total is capped, every agent on the same model waits together, and a stop still
cancels at once. No network and no real sleeping (a virtual clock)."""
import asyncio
import heapq
import json
import time
from email.utils import format_datetime
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from backend import providers
from backend.agent import adapters, budget as budget_mod
from backend.agent.budget import Budget
from backend.agent.model import ModelClient, ModelError, ModelGateway
from backend.config import settings
from backend.db import get_db, init_db

DONE = "data: [DONE]\n\n"
OK_BODY = ("data: " + json.dumps({"choices": [{"delta": {"content": "hi"},
                                               "finish_reason": "stop"}]}) + "\n\n" + DONE)


def ok():
    return httpx.Response(200, content=OK_BODY.encode(),
                          headers={"content-type": "text/event-stream"})


def refuse(status=429, body=None, **headers):
    return httpx.Response(status, json=body or {"error": {"message": "slow down"}},
                          headers={k.replace("_", "-"): str(v) for k, v in headers.items()})


class Clock:
    """Virtual time: asyncio.sleep returns when every earlier sleeper has run."""
    def __init__(self):
        self.t, self.sleeps, self.heap = 1000.0, [], []
        self.real = asyncio.sleep

    async def sleep(self, d, result=None):
        if d <= 0:
            return await self.real(0)
        self.sleeps.append(d)
        item = (self.t + d, len(self.sleeps))
        heapq.heappush(self.heap, item)
        settled = 0                      # what the last wake started runs on first
        while settled < 20:
            await self.real(0)
            settled = settled + 1 if self.heap[0] == item else 0
        heapq.heappop(self.heap)
        self.t = max(self.t, item[0])


@pytest.fixture(autouse=True)
def fresh_pauses():
    adapters.forget_pauses()
    yield
    adapters.forget_pauses()


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(adapters, "_now", lambda: c.t)
    monkeypatch.setattr(adapters.asyncio, "sleep", c.sleep)
    monkeypatch.setattr(settings, "model_busy_wait_seconds", 600)
    monkeypatch.setattr(settings, "model_busy_backoff_seconds", 2.0)
    return c


def serve(monkeypatch, handler):
    calls = []

    def h(request):
        calls.append(request)
        return handler(len(calls))
    monkeypatch.setattr(adapters, "HTTP_TRANSPORT", httpx.MockTransport(h))
    return calls


async def ask(**kw):
    return [e async for e in ModelClient(api_key="k").complete(
        [{"role": "user", "content": "x"}], **kw)]


async def test_a_429_is_waited_out_and_retry_after_is_honored(monkeypatch, clock):
    calls = serve(monkeypatch, lambda n: refuse(retry_after=12) if n == 1 else ok())
    out = await ask()
    assert out[-1]["content"] == "hi" and len(calls) == 2
    assert clock.t - 1000 >= 12
    ev = out[0]
    assert ev["type"] == "retry" and ev["kind"] == "busy" and ev["wait_s"] == 12
    assert "429" in ev["reason"] and "12 s" in ev["reason"]


@pytest.mark.parametrize("status", [429, 529, 503])
async def test_a_busy_provider_outlasts_the_quick_retries_with_growing_waits(
        monkeypatch, clock, status):
    monkeypatch.setattr(settings, "model_retries", 2)
    calls = serve(monkeypatch, lambda n: refuse(status) if n < 7 else ok())
    out = await ask()
    assert out[-1]["content"] == "hi" and len(calls) == 7
    waits = [e["wait_s"] for e in out if e["type"] == "retry"]
    assert waits[0] <= 3 and max(waits) >= 30       # 2, 4, 8, 16, 32, 60


async def test_the_total_wait_is_capped_and_the_error_says_so(monkeypatch, clock):
    monkeypatch.setattr(settings, "model_busy_wait_seconds", 90)
    calls = serve(monkeypatch, lambda n: refuse())
    with pytest.raises(ModelError, match="429") as ei:
        await ask()
    assert ei.value.status == 429 and "refus" in str(ei.value)
    assert 60 <= clock.t - 1000 <= 110 and len(calls) >= 4


async def test_no_waiting_when_it_is_switched_off(monkeypatch, clock):
    monkeypatch.setattr(settings, "model_busy_wait_seconds", 0)
    calls = serve(monkeypatch, lambda n: refuse())
    with pytest.raises(ModelError, match="429"):
        await ask()
    assert len(calls) == 1 and clock.sleeps == []


async def test_a_wait_longer_than_the_cap_fails_at_once(monkeypatch, clock):
    calls = serve(monkeypatch, lambda n: refuse(retry_after=86400))
    with pytest.raises(ModelError, match="429") as ei:
        await ask()
    assert len(calls) == 1 and clock.sleeps == []
    assert "86400" in str(ei.value)
    # and it does not hold the other agents for a day
    assert adapters._pause_for("deepseek/" + settings.model_name).left() == 0


async def test_an_exhausted_quota_is_not_waited_for(monkeypatch, clock):
    calls = serve(monkeypatch, lambda n: refuse(body={"error": {
        "code": "insufficient_quota", "message": "You exceeded your current quota"}}))
    with pytest.raises(ModelError, match="insufficient_quota"):
        await ask()
    assert len(calls) == 1


def test_retry_after_forms():
    ra = adapters.retry_after
    assert ra({"retry-after": "7"}) == 7
    assert ra({"retry-after-ms": "1500", "retry-after": "2"}) == 1.5
    when = datetime.now(timezone.utc) + timedelta(seconds=40)
    assert 35 <= ra({"retry-after": format_datetime(when, usegmt=True)}) <= 41
    past = datetime.now(timezone.utc) - timedelta(seconds=40)
    assert ra({"retry-after": format_datetime(past, usegmt=True)}) == 0
    assert ra({}, '{"error": {"details": [{"retryDelay": "34.5s"}]}}') == 34.5   # Gemini
    assert ra({}) is None and ra({"retry-after": "soon"}) is None


async def test_a_long_wait_keeps_saying_so(monkeypatch, clock):
    """A plan's stall clock and the terminal's watchdog both read events: a wait of
    minutes must not look like a hung turn."""
    serve(monkeypatch, lambda n: refuse(retry_after=180) if n == 1 else ok())
    out = await ask()
    waits = [e["wait_s"] for e in out if e["type"] == "retry"]
    assert len(waits) >= 8 and waits == sorted(waits, reverse=True)
    assert max(clock.sleeps) <= 30


async def test_a_429_after_text_drops_the_text(monkeypatch, clock):
    err = 'data: {"error": {"message": "slow down", "code": 429}}\n\n'
    part = "data: " + json.dumps({"choices": [{"delta": {"content": "par"}}]}) + "\n\n"
    serve(monkeypatch, lambda n: httpx.Response(200, content=(part + err).encode())
          if n == 1 else ok())
    out = await ask()
    assert [e["type"] for e in out] == ["token", "retry", "token", "message"]


async def test_fifty_agents_wait_together(monkeypatch, clock):
    """One refusal holds every agent on that model: the ones that start meanwhile do
    not call at all, and nobody calls again before the pause is over."""
    at = []

    def handler(n):
        at.append(clock.t)
        return refuse(retry_after=30) if clock.t < 1030 else ok()
    serve(monkeypatch, handler)

    async def agent(i):
        if i >= 10:
            await clock.sleep(5)           # 40 of them start 5 s in
        return await ask()
    outs = await asyncio.gather(*(agent(i) for i in range(50)))
    assert all(o[-1]["content"] == "hi" for o in outs)
    assert len([t for t in at if t < 1030]) <= 10       # only the first ones were refused
    assert len(at) <= 60                                # then everyone got through
    late = sorted(t for t in at if t >= 1030)
    assert late[-1] - late[0] >= 1                      # and they come back spread out
    assert all(any(e.get("kind") == "busy" for e in o) for o in outs)


async def test_another_model_is_not_held(monkeypatch, clock):
    serve(monkeypatch, lambda n: refuse(retry_after=30) if n == 1 else ok())
    await ask(model_name="a")
    t = clock.t
    adapters._pause_for("deepseek/a").refused(429, 500)
    await ask(model_name="b")
    assert clock.t == t


async def test_a_stop_cancels_the_wait_at_once(monkeypatch):
    calls = serve(monkeypatch, lambda n: refuse(retry_after=60))
    seen = asyncio.Event()

    async def turn():
        async for ev in ModelClient(api_key="k").complete([{"role": "user", "content": "x"}]):
            if ev["type"] == "retry":
                seen.set()
    task = asyncio.create_task(turn())
    await asyncio.wait_for(seen.wait(), 5)
    t0 = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - t0 < 1 and len(calls) == 1


# --- the gateway: a refused call costs nothing --------------------------------

async def _rows():
    db = await get_db()
    try:
        async with db.execute("SELECT input_tokens FROM model_calls") as cur:
            return [r["input_tokens"] for r in await cur.fetchall()]
    finally:
        await db.close()


async def test_waiting_spends_no_budget_and_leaves_no_ledger_row(tmp_env, monkeypatch, clock):
    await init_db()
    serve(monkeypatch, lambda n: refuse() if n < 4 else ok())
    b = Budget(max_input=10**9, max_output=10**9)
    tok = budget_mod.active_budget.set(b)
    try:
        out = [e async for e in ModelGateway(api_key="k").complete(
            [{"role": "user", "content": "x" * 4000}], model_name="deepseek/deepseek-flash")]
    finally:
        budget_mod.active_budget.reset(tok)
    assert out[-1]["content"] == "hi"
    assert b.input_tokens == 0                  # the fake reply reported no usage
    assert await _rows() == [0]                 # one row: the call that ran


async def test_a_call_stopped_while_waiting_costs_nothing(tmp_env, monkeypatch):
    await init_db()
    serve(monkeypatch, lambda n: refuse(retry_after=60))
    seen = asyncio.Event()

    async def turn():
        async for ev in ModelGateway(api_key="k").complete(
                [{"role": "user", "content": "x" * 4000}], model_name="deepseek/deepseek-flash"):
            if ev["type"] == "retry":
                seen.set()
    task = asyncio.create_task(turn())
    await asyncio.wait_for(seen.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _rows() == []


async def test_anthropic_overload_is_waited_out(tmp_env, monkeypatch, clock):
    await init_db()
    providers.set_key("anthropic", "sk-ant-test-0123456789")
    over = ('data: {"type": "error", "error": {"type": "overloaded_error", '
            '"message": "Overloaded"}}\n\n')
    limited = ('data: {"type": "error", "error": {"type": "rate_limit_error", '
               '"message": "Limited"}}\n\n')
    good = "".join(f"data: {json.dumps(e)}\n\n" for e in (
        {"type": "message_start", "message": {"usage": {}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hi"}},
        {"type": "message_stop"}))
    bodies = [over] * 4 + [limited] * 2 + [good]
    calls = serve(monkeypatch, lambda n: httpx.Response(200, content=bodies[n - 1].encode()))
    out = [e async for e in ModelGateway().complete(
        [{"role": "user", "content": "x"}], model_name="anthropic/claude-sonnet-5")]
    assert out[-1]["content"] == "hi" and len(calls) == 7


def test_only_the_host_retries():
    """The guest's client relays the host's events and never asks again itself, so
    the waits do not multiply."""
    src = (settings.base_dir / "guest" / "backend" / "agent" / "model.py").read_text()
    assert "retrying" not in src and "model_retries" not in src
