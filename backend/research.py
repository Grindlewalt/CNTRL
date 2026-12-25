"""Search-and-divide research — a deterministic pipeline, not a free-looping
ReAct agent (that was what burned 5M tokens re-sending a snowballing context).

  1. Scout  — generate a batch of queries, run them all, collect one
              deduplicated result list (snippets only; cheap), then filter it
              down to the good, diverse sources and split them into groups.
  2. Readers — one per group, in parallel. Each fetches its assigned pages and
               SUMMARIZES each immediately (compaction), so it carries tight
               summaries, never raw pages. Nothing snowballs; no page is read
               twice (the list was pre-deduped and assignments are disjoint).
  3. Synthesize — the summaries become one cited document written to the project.

What could not be read is said, never smoothed over: the document, the head's
rollup and the tool's answer name every page and reader that failed. The source
links are checked in code, not left to the writing model.

Every phase publishes bus events so the whole thing streams live on the Runs
tab (head -> scout -> readers). Token cost is bounded and predictable.
"""
import asyncio
import contextlib
import json
import re
import uuid
from datetime import date
from urllib.parse import urlparse

from . import bus, webtools
from .agent import budget as budget_mod
from .agent.loop import _enforce_rules
from .agent.model import billed_to, complete_text
from .config import settings
from .db import get_db, launcher, open_conversation
from .memory import standing_rules_tail
from .orchestrator import STOPPED, billed as _billed_to, clip, once_more, reason_of
from .writes import apply_write, apply_write_gated

MAX_QUERIES = 8
RESULTS_PER_QUERY = 6
MAX_SOURCES_TO_FILTER = 40
MAX_URLS_PER_READER = 4
# fewer on-topic sources than this, after search showed trouble, and no readers run
MIN_ONTOPIC_SOURCES = 3


# pages being fetched and summarized at once, over every research run. Not
# orchestrator.agent_slot: a worker that calls research holds a place there
# while it waits here
MAX_PAGES_AT_ONCE = 12
PAGE_PARTS = 3              # slices of a long page that go into its one summary call
ROLLUP_CHARS = 3_000        # of a reader's notes on its node; the file has them all

_gate: tuple | None = None      # (event loop, limit, Semaphore)


@contextlib.asynccontextmanager
async def _page_slot():
    global _gate
    loop = asyncio.get_running_loop()
    if _gate is None or _gate[0] is not loop or _gate[1] != MAX_PAGES_AT_ONCE:
        _gate = (loop, MAX_PAGES_AT_ONCE, asyncio.Semaphore(MAX_PAGES_AT_ONCE))
    async with _gate[2]:
        yield


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:50] or "topic"


def _dom(u: str) -> str:
    try:
        return urlparse(u).netloc.replace("www.", "") or u
    except Exception:
        return u


async def _write_doc(project: str, doc_path: str, doc: str) -> str:
    """Write the FINAL research document straight to the project (the staging
    queue is gone; writes are live and advisory-scanned in apply_write). The
    document is built from web pages, so it counts as a tainted write: over a
    file the operator listed as always loaded it waits for approval instead."""
    _, held = await apply_write_gated(project, doc_path, doc.encode(), tainted=True)
    return "held for approval" if held else "canonical"


# How much of the document the research tool's result carries (about 1.2K tokens).
DOC_HEAD_CHARS = 5000


def _doc_head(doc: str, limit: int = DOC_HEAD_CHARS) -> str:
    """The top of the document, cut at a line end when there is one near the limit."""
    if len(doc) <= limit:
        return doc
    cut = doc[:limit]
    nl = cut.rfind("\n")
    return (cut[:nl] if nl > limit // 2 else cut).rstrip()


async def result_text(project: str, r: dict) -> str:
    """What the `research` tool tells the model. The document is written on the
    HOST, but a guest turn's copy of the project was built at turn start, so the
    next read_file said "no such file" and agents went on without the research
    (benchmark-game, 2026-10-01). So the file is also put into the turn's live
    workspace, and the head of it rides in this result either way."""
    path, doc = r["doc_path"], r.get("doc") or ""
    held = r.get("doc_status") != "canonical"
    lead = f"Researched '{r['topic']}' (job {r['job_id']})."
    if r.get("failed"):       # here too: the document says it at its end, past the cut
        lead += f"\nMissing from it:\n{_lines_of(r['failed'])}"
    if not doc:
        return f"{lead}\nDocument written to {path}. Read it with read_file for the details."
    if held:
        where = (f"The document is held for the operator's approval, so {path} is not in "
                 "the project yet. The start of it is below.")
    else:
        from .vm import guest_turn
        pushed = await guest_turn.push_files(project, {path: doc.encode()})
        if pushed is False:
            where = (f"Document written to {path}, but it could not be copied into this "
                     "turn's workspace: read_file may say it does not exist until the next "
                     "turn. The start of it is below.")
        else:   # in the guest's copy now, or a host-run turn that reads the project itself
            where = f"Document written to {path}; read_file {path} for all of it."
    head = _doc_head(doc)
    more = f"\n[cut here: {len(doc) - len(head):,} more chars]" if len(head) < len(doc) else ""
    return (f"{lead}\n{where}\n\n--- start of {path} ({len(doc):,} chars; "
            f"full document at {path}) ---\n{head}{more}")


def _lines_of(failed: list[dict]) -> str:
    return "\n".join(f"- {f['title']}: {f['reason']}" for f in failed)


async def _node(project, parent, job_id, kind, title) -> int:
    db = await get_db()
    try:
        return await open_conversation(db, project=project, title=f"[{kind}] {title[:60]}",
                                       kind=kind, parent=parent, job_id=job_id)
    finally:
        await db.close()


async def _save_rollup(cid: int, rollup: str) -> None:
    db = await get_db()
    try:
        await db.execute("UPDATE conversations SET rollup = ? WHERE id = ?", (rollup, cid))
        await db.commit()
    finally:
        await db.close()


async def _settle_nodes(job_id: str, rollup: str) -> list[int]:
    """The run is over: every node of it still without a rollup gets this one, or
    a chat reload shows it running for good (ROBUST-22). Best-effort."""
    try:
        db = await get_db()
        try:
            async with db.execute("SELECT id FROM conversations WHERE job_id = ? "
                                  "AND rollup IS NULL", (job_id,)) as cur:
                ids = [r["id"] for r in await cur.fetchall()]
            await db.execute("UPDATE conversations SET rollup = ? WHERE job_id = ? "
                             "AND rollup IS NULL", (rollup, job_id))
            await db.commit()
            return ids
        finally:
            await db.close()
    except Exception:  # noqa: BLE001 — teardown persistence is best-effort
        return []


# --- phase 1: scout ----------------------------------------------------------

async def _gen_queries(topic: str) -> list[str]:
    text = await once_more(lambda: complete_text(
        f"Generate up to {MAX_QUERIES} diverse web search queries that together "
        "cover this research topic well (different angles, not rephrasings). One "
        "query per line, no numbering, no preamble.", f"Topic: {topic}"))
    qs = [ln.strip("-*0123456789. ").strip() for ln in text.splitlines()]
    return [q for q in qs if q][:MAX_QUERIES] or [topic]


async def _batch_search(queries: list[str], notes: dict | None = None) -> list[dict]:
    # a transient SearXNG hiccup would otherwise yield 0 sources and a silently
    # empty research, so retry the whole batch once before giving up. `notes`
    # collects what search saw (health lines, off-topic results dropped).
    tok = webtools.search_notes.set(notes)
    try:
        return await _batch_search_once(queries, notes)
    finally:
        webtools.search_notes.reset(tok)


SEARCH_AT_ONCE = 2          # searches in flight together: 8 at once read as a bot
SEARCH_STAGGER_S = 0.6      # between one search starting and the next


async def _spaced(queries: list[str]) -> list:
    """search_results for every query, a couple at a time and staggered: the
    engines behind SearXNG blocked (or answered junk to) the scout's burst of
    eight parallel searches from one home address (2026-11-03)."""
    gate = asyncio.Semaphore(SEARCH_AT_ONCE)

    async def one(i: int, q: str):
        await asyncio.sleep(i * SEARCH_STAGGER_S)
        async with gate:
            return await webtools.search_results(q, limit=RESULTS_PER_QUERY)
    return await asyncio.gather(*[one(i, q) for i, q in enumerate(queries)],
                                return_exceptions=True)


async def _batch_search_once(queries: list[str], notes: dict | None) -> list[dict]:
    for attempt in range(2):
        if notes is not None:
            notes["dropped"] = 0     # count the final attempt only
        lists = await _spaced(queries)
        seen, out = set(), []
        for lst in lists:
            if not isinstance(lst, list):
                continue
            for r in lst:
                if r["url"] not in seen:
                    seen.add(r["url"])
                    out.append(r)
        if out or attempt == 1:
            return out[:MAX_SOURCES_TO_FILTER]
        await asyncio.sleep(1.5)
    return []


def _parse_groups(text: str, valid_urls: set) -> list[dict]:
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    groups, given = [], set()
    for g in data if isinstance(data, list) else []:
        if not isinstance(g, dict) or not isinstance(g.get("urls"), list):
            continue
        # a page belongs to one reader: the second would find it claimed
        urls = [u for u in dict.fromkeys(x for x in g["urls"] if isinstance(x, str))
                if u in valid_urls and u not in given][:MAX_URLS_PER_READER]
        if urls:
            given.update(urls)
            groups.append({"theme": str(g.get("theme") or "sources")[:80], "urls": urls})
    return groups


def _is_empty_reply(text: str) -> bool:
    m = re.search(r"\[.*\]", text, re.S)
    try:
        return bool(m) and json.loads(m.group(0)) == []
    except json.JSONDecodeError:
        return False


async def _filter_and_assign(topic: str, results: list[dict], n_groups: int) -> list[dict]:
    if not results:
        return []
    listing = "\n".join(
        f"{i}. {r['title']} — {r['url']}\n   {r['snippet']}" for i, r in enumerate(results))
    text = await once_more(lambda: complete_text(
        f"From the search results below for the topic '{topic}', pick the most "
        f"relevant and DIVERSE sources worth reading (about {n_groups * 3} total). "
        "Discard duplicates, low-quality, and off-topic results: leave out anything "
        "that is not about the topic itself, and never pad a group with background "
        f"pages. Group the kept URLs into up to {n_groups} themed reading groups "
        "(fewer is fine). If nothing fits, reply []. Reply ONLY with JSON: "
        '[{"theme": "...", "urls": ["...", "..."]}]', listing, temperature=0.2))
    valid = {r["url"] for r in results}
    groups = _parse_groups(text, valid)
    if not groups and not _is_empty_reply(text):
        # the reply was not usable JSON: split the top results evenly. (An
        # explicit [] means the model found nothing on topic: believe it.)
        top = [r["url"] for r in results[:n_groups * 3]]
        groups = [{"theme": topic, "urls": top[i::n_groups]} for i in range(n_groups)]
        groups = [g for g in groups if g["urls"]]
    return groups


# --- phase 2: readers (compaction) -------------------------------------------

async def _summarize_page(topic: str, theme: str, url: str, text: str) -> str:
    return await complete_text(
        f"Summarize what this page says that is relevant to '{theme}' (overall "
        f"topic: {topic}) in 3-5 tight bullet points. Only facts stated on the "
        "page. No preamble.", f"URL: {url}\n\n{text}")


async def _read_page(url: str, session: str) -> str:
    """The page's text, a long one's first PAGE_PARTS slices together: the answer
    is often past the first. Raises with the reason when there is none."""
    text = await webtools.read(url, session)
    if text.startswith(("error", "note")):
        raise RuntimeError(re.sub(r"^(error|note):\s*", "", text).split("\n")[0])
    parts = [text]
    for n in range(2, PAGE_PARTS + 1):
        # web_read's own note says whether there is more, and how to get it
        if f"{url}#part={n}" not in parts[-1][-600:]:
            break
        more = await webtools.read(f"{url}#part={n}", session)
        if more.startswith(("error", "note")):
            break
        parts.append(more)
    # a PDF's slice is far longer than a page's; one summary call reads no more
    # than PAGE_PARTS page slices either way (and their notes)
    return clip("\n\n".join(parts), PAGE_PARTS * (settings.web_max_chars + 500))


async def _reader(project, parent, job_id, group, topic, session,
                  notes: dict | None = None) -> str:
    """Read one group's pages. Returns the findings; `notes` collects the URLs that
    were `read` and the pages that `failed`. Raises when no page could be used."""
    notes = {} if notes is None else notes
    cid = await _node(project, parent, job_id, "reader", group["theme"])
    bus.publish(job_id, {"type": "node_spawned", "node_id": cid, "parent_id": parent,
                         "kind": "reader", "title": group["theme"], "depth": 1})
    bus.publish(job_id, {"type": "node_status", "node_id": cid, "status": "running"})
    async def _one(url: str) -> str:
        async with _page_slot():
            bus.publish(job_id, {"type": "tool", "node_id": cid, "name": f"read {_dom(url)}"})
            text = await _read_page(url, session)
            summary = await once_more(                                        # compaction
                lambda: _summarize_page(topic, group["theme"], url, text))
        return f"Source: {url}\n{summary}"

    # pages within a group are independent — fetch+summarize them concurrently
    # (the readers themselves already run in parallel; this was the last serial
    # leg of the pipeline)
    with _billed_to(cid):
        results = await asyncio.gather(*[_one(u) for u in group["urls"]],
                                       return_exceptions=True)
    summaries = [r for r in results if isinstance(r, str)]
    lost = [{"title": u, "reason": reason_of(r)} for u, r in zip(group["urls"], results)
            if not isinstance(r, str)]
    if not summaries:
        why = "none of its pages could be used: " + "; ".join(
            f"{f['title']}: {f['reason']}" for f in lost)
        await _save_rollup(cid, f"error: {why}")
        bus.publish(job_id, {"type": "error", "node_id": cid, "message": why})
        raise RuntimeError(why)
    notes.setdefault("read", []).extend(
        u for u, r in zip(group["urls"], results) if isinstance(r, str))
    notes.setdefault("failed", []).extend(lost)
    findings = f"## {group['theme']}\n\n" + "\n\n".join(summaries)
    bus.publish(job_id, {"type": "node_status", "node_id": cid, "status": "summarizing"})
    # an equal share for each page, so the last one is not the one that is cut
    share = ROLLUP_CHARS // len(summaries)
    rollup = f"## {group['theme']}\n\n" + "\n\n".join(clip(x, share) for x in summaries)
    if lost:
        rollup += f"\n\nCould not be used:\n{_lines_of(lost)}"
    await _save_rollup(cid, rollup)
    await apply_write(project, f"runs/{job_id}/{cid}-reader.md", findings.encode())
    bus.publish(job_id, {"type": "node_done", "node_id": cid, "rollup": rollup})
    return findings


# --- phase 3: synthesize -----------------------------------------------------

def _title_of(topic: str) -> str:
    return (f"# Research: {topic}\n\n*Compiled {date.today().isoformat()} by CNTRL "
            "research agents.*\n\n")


async def _synthesize(topic: str, findings: list[str]) -> str:
    joined = "\n\n".join(findings)
    body = await once_more(lambda: complete_text(
        "Synthesize the research findings below into one clean, well-structured "
        "markdown document: a short intro, clear sections, and a final 'Sources' "
        "list of the URLs cited. Use only what the findings support. No preamble.",
        f"Topic: {topic}\n\nFindings:\n\n{joined}"))
    if not body.strip():
        raise RuntimeError("the model returned an empty document")
    doc = _title_of(topic) + body
    rules = standing_rules_tail()
    return await _enforce_rules(doc, rules, conversation_id=billed_to.get()) if rules else doc


def _with_sources(doc: str, urls: list[str]) -> str:
    """The document plus the pages that were read and that it does not link: the
    writing model, and the rules pass after it, both drop links."""
    def linked(url: str) -> bool:
        # the whole link, not the start of a longer one; a last slash is the same page
        return bool(re.search(re.escape(url.rstrip("/")) + r"/?(?![\w/%?#&=~+@-]|[.,:;]\w)", doc))
    missing = [u for u in urls if not linked(u)]
    if not missing:
        return doc
    head = "Sources" if len(missing) == len(urls) else "Also read"
    return f"{doc.rstrip()}\n\n## {head}\n\n" + "\n".join(f"- {u}" for u in missing) + "\n"


# --- the pipeline ------------------------------------------------------------

async def run_research(topic: str, project: str, n_angles: int = 3,
                       job_id: str | None = None) -> dict:
    n_groups = max(2, min(4, n_angles))
    job_id = job_id or uuid.uuid4().hex
    doc_path = f"research/{_slugify(topic)}.md"

    optok = None
    head = None
    b = budget_mod.current()
    if b is None:
        b = budget_mod.Budget(settings.max_op_input_tokens, settings.max_op_output_tokens)
        budget_mod.register(job_id, b)
        optok = budget_mod.active_op_id.set(job_id)
    try:
        # parent = the turn that asked for this research (durable chat-to-job
        # link); owner = the agent it works for, labelling the events only —
        # scout/reader nodes are not that agent and are not stamped as it
        db = await get_db()
        try:
            launched_by, owner = await launcher(db)
        finally:
            await db.close()
        head = await _node(project, launched_by, job_id, "head", f"Research: {topic}")
        bus.publish(job_id, {"type": "job_start", "job_id": job_id, "root_id": head,
                             "agent_slug": owner})
        bus.announce_job(job_id, head, f"Research: {topic}")
        bus.publish(job_id, {"type": "node_spawned", "node_id": head, "parent_id": None,
                             "kind": "head", "title": f"Research: {topic}", "depth": 0,
                             "agent_slug": owner})

        # phase 1: scout
        scout = await _node(project, head, job_id, "scout", "search & filter")
        bus.publish(job_id, {"type": "node_spawned", "node_id": scout, "parent_id": head,
                             "kind": "scout", "title": "search & filter", "depth": 1})
        bus.publish(job_id, {"type": "node_status", "node_id": scout, "status": "running"})
        with _billed_to(scout):
            queries = await _gen_queries(topic)
        for q in queries:
            bus.publish(job_id, {"type": "tool", "node_id": scout, "name": f"search: {q}"})
        notes: dict = {}
        results = await _batch_search(queries, notes)
        health = "\n".join(sorted(notes.get("health") or ()))
        # junk thrown out, or engines down: then a thin list of sources is not
        # worth reading (a healthy search with two good hits still is)
        trouble = bool(health) or bool(notes.get("dropped"))
        bus.publish(job_id, {"type": "node_status", "node_id": scout, "status": "summarizing"})
        with _billed_to(scout):
            groups = await _filter_and_assign(topic, results, n_groups)
        kept = sum(len(g["urls"]) for g in groups)
        thin = not groups or (trouble and kept < MIN_ONTOPIC_SOURCES)
        scout_rollup = (f"Ran {len(queries)} searches, found {len(results)} unique "
                        f"sources, kept {kept} across {len(groups)} reading groups.")
        await _save_rollup(scout, scout_rollup)
        await apply_write(project, f"runs/{job_id}/{scout}-scout.md", scout_rollup.encode())
        bus.publish(job_id, {"type": "node_done", "node_id": scout, "rollup": scout_rollup})

        if thin:
            # no (or too few) on-topic sources -> say so plainly instead of
            # synthesizing from nothing
            if trouble:
                doc = (f"# Research: {topic}\n\nSearch found nothing relevant to this "
                       f"topic ({kept} on-topic sources kept, "
                       f"{notes.get('dropped', 0)} unrelated results thrown out), so no "
                       "pages were read.\n\n"
                       + (health + "\n\n" if health else "")
                       + "What to do: try again later, give known URLs to read "
                       "directly with web_read, or ask the operator to fix search "
                       "(`python -m backend.cli doctor` checks it).")
                note = ("search found nothing relevant, no pages read"
                        + (f" — {health.splitlines()[0]}" if health else ""))
            else:
                doc = (f"# Research: {topic}\n\nThe search backend returned no usable "
                       "sources for this topic (it may have been momentarily "
                       "unavailable). Please try again.")
                note = "no sources retrieved — search returned nothing"
            doc_status = await _write_doc(project, doc_path, doc)
            await _save_rollup(head, note)
            bus.publish(job_id, {"type": "job_final", "job_id": job_id, "root_id": head,
                                 "status": "done", "doc_path": doc_path, "rollup": note,
                                 "usage": b.summary()})
            return {"topic": topic, "job_id": job_id, "root_id": head, "status": "done",
                    "failed": [], "doc_path": doc_path, "doc_status": doc_status, "doc": doc}

        # phase 2: readers in parallel (session = job_id so reads are fresh per
        # run). One crashed reader must not sink the job: write up what the
        # others found, and say what is missing.
        seen: dict = {"read": [], "failed": []}
        results = await asyncio.gather(
            *[_reader(project, head, job_id, g, topic, job_id, seen) for g in groups],
            return_exceptions=True)
        findings = [f for f in results if isinstance(f, str)]
        failed = [{"title": g["theme"], "reason": reason_of(r)}
                  for g, r in zip(groups, results) if not isinstance(r, str)] + seen["failed"]
        if not findings:
            raise RuntimeError(f"every reader subagent failed\n{_lines_of(failed)}")

        # phase 3: synthesize
        unwritten = ""
        try:
            with _billed_to(head):
                doc = await _synthesize(topic, findings)
        except Exception as e:  # noqa: BLE001 — the pages are read and paid for: keep them
            unwritten = reason_of(e)
            doc = (_title_of(topic) + f"The write-up failed ({unwritten}), so these are the "
                   "readers' notes as they came.\n\n" + "\n\n".join(findings))
        doc = _with_sources(doc, seen["read"])
        if failed:
            doc = (f"{doc.rstrip()}\n\n## Not covered\n\nThese could not be read, so nothing "
                   f"above draws on them:\n\n{_lines_of(failed)}\n")
        doc_status = await _write_doc(project, doc_path, doc)
        head_rollup = f"Researched '{topic}' via {len(groups)} reader groups. {b.summary()}"
        if unwritten:
            head_rollup += (f"\n\nThe write-up failed ({unwritten}): the document holds the "
                            "readers' notes instead.")
        if failed:
            head_rollup += f"\n\nNot covered:\n{_lines_of(failed)}"
        await _save_rollup(head, head_rollup)
        await apply_write(project, f"runs/{job_id}/{head}-head.md", head_rollup.encode())

        bus.publish(job_id, {"type": "job_final", "job_id": job_id, "root_id": head,
                             "status": "done", "doc_path": doc_path, "rollup": head_rollup,
                             "usage": b.summary()})
        return {"topic": topic, "job_id": job_id, "root_id": head, "status": "done",
                "failed": failed, "doc_path": doc_path, "doc_status": doc_status, "doc": doc}
    except asyncio.CancelledError:
        await _settle_nodes(job_id, STOPPED)
        bus.publish(job_id, {"type": "job_final", "job_id": job_id, "root_id": head,
                             "status": "stopped", "doc_path": None, "rollup": STOPPED,
                             "usage": b.summary()})
        raise
    except Exception as e:
        # without a terminal event every SSE tail on this job hangs forever and
        # the Runs list shows it "running" until restart — fail LOUDLY
        note = f"error: {type(e).__name__}: {e}"
        for cid in await _settle_nodes(job_id, note):
            if cid != head:
                bus.publish(job_id, {"type": "error", "node_id": cid, "message": str(e)})
        bus.publish(job_id, {"type": "error", "node_id": head, "message": str(e)})
        bus.publish(job_id, {"type": "job_final", "job_id": job_id, "root_id": head,
                             "status": "failed", "doc_path": None, "rollup": note,
                             "usage": b.summary()})
        raise
    finally:
        bus.close_job(job_id)
        if optok is not None:
            budget_mod.active_op_id.reset(optok)
            budget_mod.release(job_id)
