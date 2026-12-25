import heapq

from backend.codeindex import narrow, project_files
from backend.config import settings
from backend.agent.tools.toolctx import files_dir as _files_dir
from backend.agent.tools.toolctx import require_files as require_project

NOTE_ROOM = 600         # chars kept free under the loop's cap for the notes around the list
FOLDED_CHARS = 6_000    # what the folded view of a big project may take


def _row(rel: str, p, status: str) -> str:
    # in-guest: files this turn wrote that haven't synced back to the host yet;
    # host-side writes apply immediately, so nothing is marked there
    mark = {"new": " (new this turn)", "modified": " (edited this turn)"}.get(status, "")
    try:
        return f"{rel}  [{p.stat().st_size}B]{mark}"
    except OSError:                     # a dangling link: name it, there is no size
        return f"{rel}  [broken link]"


def _size(rows: list[str]) -> int:
    return sum(len(r) + 1 for r in rows)


def _folded(files: dict, top: str) -> list[str]:
    """Rows for a project too big to name file by file: every folder under `top`
    is there, with its number of files, and the small ones are opened as far as
    the room goes. The shape of the whole, instead of its first few folders."""
    inside: dict[str, list[str]] = {}       # folder -> the files directly in it
    subs: dict[str, list[str]] = {}         # folder -> the folders directly in it
    count: dict[str, int] = {}
    skip = len(top.split("/")) if top else 0
    for rel, (p, status) in files.items():
        parts, parent = rel.split("/"), top
        for k in range(skip + 1, len(parts)):
            folder = "/".join(parts[:k])
            if folder not in count:
                subs.setdefault(parent, []).append(folder)
            count[folder] = count.get(folder, 0) + 1
            parent = folder
        inside.setdefault(parent, []).append(_row(rel, p, status))

    def closed(folder: str) -> str:
        return f"{folder}/  ({count[folder]} file{'s' * (count[folder] != 1)})"

    def cost(folder: str) -> int:
        return _size(inside.get(folder, [])) + _size([closed(d) for d in subs.get(folder, [])])

    opened, room = {top}, FOLDED_CHARS - cost(top)
    queue = [(count[d], d) for d in subs.get(top, [])]
    heapq.heapify(queue)
    while queue:
        _, d = heapq.heappop(queue)
        if cost(d) <= room:
            room -= cost(d)
            opened.add(d)
            for sub in subs.get(d, []):
                heapq.heappush(queue, (count[sub], sub))
    rows: list[str] = []
    todo = [top]
    while todo:
        d = todo.pop()
        if d in opened:
            rows += inside.get(d, [])
            todo += reversed(subs.get(d, []))
        else:
            rows.append(closed(d))
    return rows


async def run(path: str | None = None, glob: str | None = None) -> str:
    slug = await require_project()
    base = _files_dir(slug)
    everything = project_files(slug, base)
    if not everything:
        return f"project {slug} has no files"
    try:
        files = narrow(everything, base, path, glob)
    except ValueError as e:
        if "escapes base" in str(e):
            raise                       # the dispatcher says what a path must look like
        return f"error: {e}"
    under = "/".join(p for p in (path or "").strip().split("/") if p and p != ".")
    if not files:
        if under and not narrow(everything, base, path, None):
            tops = sorted({rel.split("/")[0] + "/" for rel in everything if "/" in rel})
            return (f"error: no file or folder '{under}' in project '{slug}'."
                    + (f" At the top: {', '.join(tops[:20])}" if tops else ""))
        return (f"no matches: none of the {len(everything):,} files in the project "
                f"match '{glob}'" + (f" under {under}/" if under else "")
                + ". A pattern with a slash starts at the project root: **/ in front "
                "matches at any depth.")

    room = settings.tool_result_max_chars - NOTE_ROOM
    rows = [_row(rel, p, status) for rel, (p, status) in files.items()]
    folded = _size(rows) > room
    if folded:
        rows = _folded(files, under)
    left = 0
    while _size(rows) > room:           # one folder with thousands of files in it
        cut = max(1, len(rows) // 10)
        rows, left = rows[:-cut], left + cut
    out = [f"project: {slug}", *rows]
    if left:
        out.append(f"... and {left:,} more here")
    if folded:
        out.append(f"({len(files):,} files, too many to name each: a folder with a number was "
                   "not opened. Look into one with path, or pick files with glob, e.g. "
                   "glob=\"*.py\")")
    return "\n".join(out)
