"""Research when something goes wrong (backend/research.py): a reader that dies, a
page that will not load, a rate limit, a write-up that drops its links.

Each test failed before the fix: a dead reader or page was dropped without a
word, a group with nothing read still went to the write-up, one refused call
threw the whole run away, only the first 6,000 characters of a page were read,
and the source links were whatever the writing model chose to keep.
"""
import asyncio

import pytest

from backend import bus, orchestrator, research, webtools
from backend.agent.budget import BudgetExceeded
from backend.agent.model import ModelError
from backend.config import settings
from backend.db import get_db, init_db

REAL_FILTER = research._filter_and_assign      # the fixture puts a fixed one in its place

GROUPS = [{"theme": "speed", "urls": ["https://a.test/1", "https://a.test/2"]},
          {"theme": "price", "urls": ["https://b.test/1"]}]


async def _rows(sql, args=()):
    db = await get_db()
    try:
        async with db.execute(sql, args) as cur:
            return [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()


class World:
    """One scripted research run: what pages say and what the model answers."""
    def __init__(self):
        self.pages: dict = {}          # url -> text (default: "page text of <url>")
        self.model: dict = {}          # step -> answer, exception, or f(system, user, n)
        self.calls: list = []

    async def read(self, url, session=None):
        out = self.pages.get(url, f"page text of {url}")
        if isinstance(out, BaseException):
            raise out
        return out

    async def complete(self, system, user, *a, **kw):
        step = ("queries" if system.startswith("Generate up to") else
                "page" if system.startswith("Summarize what this page") else "write")
        self.calls.append((step, system, user))
        out = self.model.get(step, {"queries": "q one", "page": "- a fact",
                                    "write": "The body."}[step])
        if callable(out):
            out = out(system, user, sum(1 for c in self.calls if c[0] == step))
        if isinstance(out, BaseException):
            raise out
        return out


@pytest.fixture
async def world(tmp_env, monkeypatch):
    await init_db()
    (settings.projects_dir / "demo").mkdir(parents=True)
    w = World()

    async def search(q, limit=6):
        return [{"url": u, "title": u, "snippet": ""} for g in GROUPS for u in g["urls"]]

    async def groups(topic, results, n):
        return GROUPS
    monkeypatch.setattr(webtools, "search_results", search)
    monkeypatch.setattr(webtools, "read", w.read)
    monkeypatch.setattr(research, "complete_text", w.complete)
    monkeypatch.setattr(research, "_filter_and_assign", groups)
    monkeypatch.setattr(research, "SEARCH_STAGGER_S", 0)
    monkeypatch.setattr(research, "standing_rules_tail", lambda: "")
    monkeypatch.setattr(orchestrator, "RETRY_WAIT_S", 0, raising=False)
    return w


async def test_a_reader_that_dies_is_failed_and_named(world, monkeypatch):
    real = research._summarize_page

    async def summarize(topic, theme, url, text):
        if theme == "price":
            raise RuntimeError("no such model")
        return await real(topic, theme, url, text)
    monkeypatch.setattr(research, "_summarize_page", summarize)
    q = bus.subscribe("job-1")
    r = await research.run_research("pi", "demo", job_id="job-1")
    bus.unsubscribe("job-1", q)
    # in the document, in what the tool tells the model, and on the head
    for text in (r["doc"], await research.result_text("demo", r),
                 (await _rows("SELECT rollup FROM conversations WHERE kind = 'head'"))[0]["rollup"]):
        assert "price" in text and "no such model" in text
    reader = (await _rows("SELECT id, rollup FROM conversations WHERE kind = 'reader' "
                          "AND summary LIKE '%price%'"))[0]
    assert reader["rollup"].startswith("error: ") and "no such model" in reader["rollup"]
    evs = []
    while not q.empty():
        evs.append(q.get_nowait())
    assert any(e["type"] == "error" and e["node_id"] == reader["id"] for e in evs)
    write = [c for c in world.calls if c[0] == "write"][0]
    assert "speed" in write[2] and "https://a.test/1" in write[2]     # the rest is written up


async def test_a_page_that_will_not_load_is_named(world):
    world.pages["https://a.test/2"] = "error: fetch failed: 403 Forbidden"
    r = await research.run_research("pi", "demo", job_id="job-2")
    assert "https://a.test/2" in r["doc"] and "403" in r["doc"]
    assert "https://a.test/2" in await research.result_text("demo", r)


async def test_nothing_read_is_a_failure_not_a_document(world):
    for g in GROUPS:
        for u in g["urls"]:
            world.pages[u] = "error: fetch failed: timed out"
    with pytest.raises(RuntimeError, match="timed out"):
        await research.run_research("pi", "demo", job_id="job-3")
    assert [c for c in world.calls if c[0] == "write"] == []          # nothing to write from
    rollups = await _rows("SELECT kind, rollup FROM conversations WHERE job_id = 'job-3'")
    assert all(r["rollup"] for r in rollups)                          # no node left running
    assert next(r for r in rollups if r["kind"] == "head")["rollup"].startswith("error:")


async def test_a_rate_limit_is_tried_once_more_at_every_step(world):
    limit = ModelError("model API 429: slow down", status=429)
    world.model = {"queries": lambda s, u, n: limit if n == 1 else "q one",
                   "page": lambda s, u, n: limit if n == 1 else "- a fact",
                   "write": lambda s, u, n: limit if n == 1 else "The body."}
    r = await research.run_research("pi", "demo", job_id="job-4")
    steps = [c[0] for c in world.calls]
    assert (steps.count("queries"), steps.count("page"), steps.count("write")) == (2, 4, 2)
    assert "The body." in r["doc"] and "Not covered" not in r["doc"]


async def test_a_rate_limit_on_the_source_filter_is_tried_once_more(world):
    limit = ModelError("model API 429: slow down", status=429)
    world.model["write"] = lambda s, u, n: (
        limit if n == 1 else '[{"theme": "a", "urls": ["https://a.test/1"]}]')
    groups = await REAL_FILTER("pi", [{"url": "https://a.test/1", "title": "", "snippet": ""}], 2)
    assert groups == [{"theme": "a", "urls": ["https://a.test/1"]}]


def test_reading_groups_that_are_not_groups_are_skipped_and_no_page_is_given_twice():
    text = ('[["https://a.test/1"], {"theme": 5, "urls": ["https://a.test/1"]}, '
            '{"theme": "again", "urls": ["https://a.test/1", "https://b.test/1"]}]')
    assert research._parse_groups(text, {"https://a.test/1", "https://b.test/1"}) == [
        {"theme": "5", "urls": ["https://a.test/1"]},
        {"theme": "again", "urls": ["https://b.test/1"]}]


async def test_a_write_up_that_fails_keeps_what_was_read(world):
    world.model["page"] = "- the Pi 5 has a fan header"
    world.model["write"] = BudgetExceeded("token budget spent")
    r = await research.run_research("pi", "demo", job_id="job-5")
    assert "the Pi 5 has a fan header" in r["doc"] and "https://b.test/1" in r["doc"]
    assert "token budget spent" in r["doc"]
    head = (await _rows("SELECT rollup FROM conversations WHERE kind = 'head'"))[0]
    assert "token budget spent" in head["rollup"]


async def test_the_source_links_survive_the_write_up_and_the_rules_pass(world, monkeypatch):
    world.model["write"] = "The body, with [one source](https://a.test/1)."
    r = await research.run_research("pi", "demo", job_id="job-6")
    for g in GROUPS:
        for u in g["urls"]:
            assert r["doc"].count(u) == 1, u                          # each once, none twice

    async def rewrite(doc, rules, conversation_id=None):
        return "All links gone."
    monkeypatch.setattr(research, "standing_rules_tail", lambda: "a rule")
    monkeypatch.setattr(research, "_enforce_rules", rewrite)
    r = await research.run_research("pi", "demo", job_id="job-7")
    assert "All links gone." in r["doc"] and "## Sources" in r["doc"]
    assert all(u in r["doc"] for g in GROUPS for u in g["urls"])


def test_a_longer_link_does_not_stand_in_for_a_shorter_one():
    out = research._with_sources("See https://a.test/1/deep and (https://b.test/x/).",
                                 ["https://a.test/1", "https://b.test/x"])
    assert "- https://a.test/1\n" in out + "\n" and "- https://b.test/x" not in out


async def test_a_late_source_is_still_in_the_readers_rollup(world):
    world.model["page"] = lambda s, u, n: f"- fact about {u.split()[1]} " + "word " * 800
    await research.run_research("pi", "demo", job_id="job-8")
    rollup = (await _rows("SELECT rollup FROM conversations WHERE kind = 'reader' "
                          "AND summary LIKE '%speed%'"))[0]["rollup"]
    assert "fact about https://a.test/1" in rollup and "fact about https://a.test/2" in rollup


async def test_a_long_page_is_read_past_its_first_part(world):
    u = "https://b.test/1"
    world.pages[u] = f"first part\n\n(cut at 6,000 of 14,000 characters: read on with {u}#part=2, or ask)"
    world.pages[u + "#part=2"] = f"second part (part 2 of 3: read on with {u}#part=3)"
    world.pages[u + "#part=3"] = "THE ANSWER IS HERE (end: part 3 of 3)"
    await research.run_research("pi", "demo", job_id="job-9")
    seen = [c[2] for c in world.calls if c[0] == "page" and u in c[2]]
    assert len(seen) == 1                                 # one call, whatever the length
    assert "first part" in seen[0] and "THE ANSWER IS HERE" in seen[0]


async def test_a_planner_that_names_no_query_searches_for_the_topic(world, monkeypatch):
    world.model["queries"] = "  \n"
    asked = []

    async def search(q, limit=6):
        asked.append(q)
        return [{"url": "https://a.test/1", "title": "A", "snippet": ""}]
    monkeypatch.setattr(webtools, "search_results", search)
    await research.run_research("pi 5 cooling", "demo", job_id="job-10")
    assert asked == ["pi 5 cooling"]


async def test_pages_in_flight_are_limited_across_runs(world, monkeypatch):
    monkeypatch.setattr(research, "MAX_PAGES_AT_ONCE", 2, raising=False)
    now = {"n": 0, "max": 0}

    async def read(url, session=None):
        now["n"] += 1
        now["max"] = max(now["max"], now["n"])
        await asyncio.sleep(0.02)
        now["n"] -= 1
        return "text"
    monkeypatch.setattr(webtools, "read", read)
    await asyncio.wait_for(asyncio.gather(
        *[research.run_research(f"topic {i}", "demo", job_id=f"job-p{i}") for i in range(3)]), 20)
    assert now["max"] == 2


async def test_a_stop_leaves_no_node_running(world, monkeypatch):
    gate = asyncio.Event()

    async def read(url, session=None):
        gate.set()
        await asyncio.sleep(30)
    monkeypatch.setattr(webtools, "read", read)
    t = asyncio.create_task(research.run_research("pi", "demo", job_id="job-11"))
    await asyncio.wait_for(gate.wait(), 10)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    rows = await _rows("SELECT kind, rollup FROM conversations WHERE job_id = 'job-11'")
    assert {r["rollup"] for r in rows if r["kind"] in ("head", "reader")} == {"stopped"}
