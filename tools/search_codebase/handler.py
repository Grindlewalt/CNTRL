import asyncio

from backend.codeindex import index_stale, search_code
from backend.config import settings
from backend.agent.tools.toolctx import require_project

CAP = 50            # matches shown
TAIL_ROOM = 1500    # chars kept free under the loop's cap for the notes at the end


def _share(found: dict, ranked: list[tuple[str, int]]) -> dict[str, list]:
    """Which matches to show: one from every file in turn, then a second from
    each, until CAP matches or the room is used up. Taking them in file order
    let one busy file push every other file out of the answer."""
    room = settings.tool_result_max_chars - TAIL_ROOM
    hits = {rel: found["hits"](rel, CAP) for rel, _ in ranked[:CAP]}
    shown: dict[str, list] = {}
    taken = 0
    for nth in range(CAP):
        for rel, hs in hits.items():
            if nth >= len(hs):
                continue
            room -= sum(len(text) + 10 for _, _, text in hs[nth]) + (
                0 if rel in shown else len(rel) + 20)
            if taken and (taken >= CAP or room < 0):
                return shown
            shown.setdefault(rel, []).append(hs[nth])
            taken += 1
    return shown


def _left_out(counts: dict[str, int], shown: dict[str, list]) -> str:
    total, taken = sum(counts.values()), sum(map(len, shown.values()))
    if taken >= total:
        return ""
    rest = sorted(((n - len(shown.get(rel, ())), rel) for rel, n in counts.items()),
                  key=lambda r: (-r[0], r[1]))
    rest = [(n, rel) for n, rel in rest if n]
    named = ", ".join(f"{rel} {n:,}" for n, rel in rest[:10] if len(rel) <= 100)
    more = f" and {len(rest) - 10} more files" if len(rest) > 10 else ""
    return (f"(showing first {taken} matches of {total:,}, in {len(shown)} of {len(counts)} "
            f"files. Left out: {named}{more}. Narrow it with glob, subdir or a longer query)")


async def run(query: str, subdir: str | None = None, regex: bool = False,
              glob: str | None = None) -> str:
    slug = await require_project()
    try:
        # off the loop: it reads the whole project, and other turns share this one
        found = await asyncio.to_thread(search_code, slug, query, subdir=subdir,
                                        regex=regex, glob=glob)
    except ValueError as e:
        if "escapes base" in str(e):
            raise               # the dispatcher says what a path must look like
        return f"error: {e}"
    counts = found["counts"]
    big = found["too_big"]
    unread = (f"(not searched, over 2 MB: {', '.join(big[:5])}"
              + (f" and {len(big) - 5} more" if len(big) > 5 else "")
              + "; use grep in run_code)" if big else "")
    if not counts:
        out = (f"no matches for '{query}'" + (f" in files matching '{glob}'" if glob else "")
               + ". Try a shorter or broader term, drop subdir "
               + ("and glob " if glob else "")
               + "to search the whole project, or set regex=true for patterns.")
        if "\n" in query and not regex:
            out += " The search is line by line: look for one line of that text."
        return out + (f"\n{unread}" if unread else "")

    # rank files by hit count, so "where does this concept live" is answered by
    # the ordering instead of 50 path-sorted stray lines
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    shown = _share(found, ranked)
    out: list[str] = []
    for rel, n in ranked:
        if rel not in shown:
            continue
        out.append(f"{rel} ({n} match{'es' if n > 1 else ''})")
        # merge hits + context into one line map; a line that is both context
        # for one hit and a hit itself keeps the ':' match marker. The text after
        # the marker's space is the line as it is in the file, indentation
        # included: edit_file wants exactly that
        rows: dict[int, tuple[bool, str]] = {}
        for hit in shown[rel]:
            for no, is_match, text in hit:
                if is_match or no not in rows:
                    rows[no] = (is_match, text)
        out += [f"  {no}{':' if m else '-'} {text}" for no, (m, text) in sorted(rows.items())]
    out += [note for note in (_left_out(counts, shown), unread) if note]
    # appended LAST: a result STARTING with "note:" reads as a failure to the
    # loop's dead-end heuristic and a permanently-stale index would rack up a
    # bogus error streak on every successful search
    stale = index_stale(slug)
    if stale:
        out.append(f"(the codebase index is stale — {stale} files changed since "
                   "it was built; re-run crawl_codebase if the overview matters)")
    return "\n".join(out)
