"""Deterministic codebase indexer + search. No LLM calls.

build_index walks an uploaded repo and writes notes/codebase/ — INDEX.md plus
one detail file per top-level directory. These notes are DERIVED data written
canonically (not staged): the index is a pure function of files already in the
project, so there is nothing for the operator to review.

project_files is the project as the running turn sees it: in the guest a write
waits in `.staging/` until the turn ends, so the files on disk alone are missing
everything the turn just wrote. Search, the listing and the index all start
from it.
"""
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

from .config import settings
from .fsutil import CACHE_HIDDEN, HARNESS_HIDDEN, LIST_SKIP_DIRS, SKIP_DIRS, safe_join

MAX_FILE_BYTES = 512 * 1024             # the index leaves bigger files out
SEARCH_MAX_BYTES = 2 * 1024 * 1024      # a search does not: real sources pass 512 KB
INDEX_MAX_ENTRIES = 1500
NOTES_SUBDIR = "notes/codebase"

_PY = re.compile(r"^(?:async\s+)?(def|class)\s+(\w+)")
_JS = re.compile(r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?"
                 r"(?:(function|class)\s+(\w+)|const\s+(\w+)\s*=)")
_GO = re.compile(r"^(func|type)\s+(?:\([^)]*\)\s*)?(\w+)")
_COMMENT = re.compile(r"^\s*(?:#|//|/\*+|\*|--|\"\"\"|''')\s*(.+)")

_JS_EXTS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}


def _symbols(suffix: str, text: str) -> list[str]:
    out = []
    for line in text.splitlines():
        if suffix == ".py":
            m = _PY.match(line)
            if m:
                out.append(f"{m.group(1)} {m.group(2)}")
        elif suffix in _JS_EXTS:
            m = _JS.match(line)
            if m:
                if m.group(1):
                    out.append(f"{m.group(1)} {m.group(2)}")
                elif line.lstrip().startswith("export"):
                    out.append(f"const {m.group(3)}")
        elif suffix == ".go":
            m = _GO.match(line)
            if m:
                out.append(f"{m.group(1)} {m.group(2)}")
    if not out:  # generic fallback: first comment/docstring line
        for line in text.splitlines()[:10]:
            m = _COMMENT.match(line)
            if m and m.group(1).strip("*/- "):
                out.append(m.group(1).strip("*/- ")[:80])
                break
    return out


# --- which files ---------------------------------------------------------------

def _hidden(part: str, skip: set, dotfiles: bool) -> bool:
    if part in skip:
        return True
    if dotfiles:
        return part in HARNESS_HIDDEN or part in CACHE_HIDDEN
    return part.startswith(".") and part != ".gitkeep"


def _tree(base: Path, skip: set, dotfiles: bool) -> Iterator[tuple[str, Path]]:
    """(path relative to base, file) for the files under base. A skipped folder
    is never walked into: an `npm install` leaves tens of thousands of files."""
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if not _hidden(d, skip, dotfiles)]
        for fn in filenames:
            if not _hidden(fn, skip, dotfiles):
                p = Path(dirpath, fn)
                yield p.relative_to(base).as_posix(), p


def project_files(slug: str, base: Path | None = None, *, skip: set = LIST_SKIP_DIRS,
                  dotfiles: bool | None = None) -> dict[str, tuple[Path, str]]:
    """The project's files as this turn sees them, in path order:
    {path: (the file to read, "" | "new" | "modified")}. A file the turn wrote and
    that has not synced home yet (the guest's `.staging/`) stands in for the copy
    on disk, or joins it when there is none; a file the turn's shell removed is
    gone from both. The host applies a write at once, so there it is the disk.
    Dotfiles show in the guest and stay hidden on the host, as in fsutil.list_tree."""
    from . import writes
    base = base or settings.projects_dir / slug
    if dotfiles is None:
        dotfiles = bool(getattr(settings, "in_guest", False))
    out = {rel: (p, "") for rel, p in _tree(base, skip, dotfiles)}
    for rel, status in writes.pending_paths(slug).items():
        if any(_hidden(part, skip, dotfiles) for part in rel.split("/")):
            continue
        p = writes.resolve(slug, rel)
        if p is not None:
            out[rel] = (p, status)
    return dict(sorted(out.items(), key=lambda kv: kv[0].split("/")))


def _is_text(p: Path) -> bool:
    """A regular, readable, non-binary file. Never a link: it can point anywhere."""
    if p.is_symlink() or not p.is_file():
        return False
    with p.open("rb") as fh:                # sniff 8 KB, don't slurp the file
        return b"\x00" not in fh.read(8192)


def _walk(root: Path) -> list[Path]:
    """Text files under root, skipping junk/dot dirs, binaries and huge files."""
    if not root.is_dir():
        return []
    return [p for _, p in sorted(_tree(root, SKIP_DIRS, False), key=lambda f: f[1])
            if not p.name.startswith(".") and _is_text(p)
            and p.stat().st_size <= MAX_FILE_BYTES]


def text_lines(text: str) -> list[str]:
    """The lines of a file as an editor or grep counts them. Not splitlines():
    that also breaks at form feeds and other odd characters, so line numbers
    drifted and the joined lines were no longer the file's text."""
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


# --- globs ------------------------------------------------------------------------

_BRACE = re.compile(r"\{([^{}]*)\}")
_GLOB_MAX = 100


def _alternatives(pattern: str) -> list[str]:
    """`*.{js,ts}` -> [`*.js`, `*.ts`]; `*.js,*.ts` -> the same two."""
    todo = [pattern] if "{" in pattern else pattern.split(",")
    out: list[str] = []
    while todo:
        p = todo.pop(0)
        m = _BRACE.search(p)
        if m:
            todo += [p[:m.start()] + alt + p[m.end():] for alt in m[1].split(",")]
        elif p.strip():
            out.append(p.strip())
        if len(todo) + len(out) > _GLOB_MAX:
            raise ValueError(f"bad glob {pattern!r}: too many alternatives")
    return out


def _glob_regex(p: str) -> str:
    out, i = "", 0
    while i < len(p):
        if p.startswith("**/", i):
            out, i = out + "(?:[^/]+/)*", i + 3
        elif p.startswith("**", i):
            out, i = out + ".*", i + 2
        elif p[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif p[i] == "?":
            out, i = out + "[^/]", i + 1
        elif p[i] == "[":
            end = p.find("]", i + 2)
            if end < 0:
                raise ValueError(f"bad glob {p!r}: the [ is never closed")
            body = p[i + 1:end].replace("\\", "\\\\")
            out += "[" + ("^" + body[1:] if body[0] in "!^" else body) + "]"
            i = end + 1
        else:
            out, i = out + re.escape(p[i]), i + 1
    return out


def glob_filter(pattern: str) -> Callable[[str], bool]:
    """A test for project-relative paths. A pattern with no slash is about the
    file's name at any depth (`*.py`); one with a slash is about the whole path
    (`src/**/*.ts`), and a trailing slash means everything below it."""
    names, paths = [], []
    for p in _alternatives(pattern):
        p = p.removeprefix("./").lstrip("/")
        p += "**" if p.endswith("/") else ""
        (paths if "/" in p else names).append(_glob_regex(p))
    try:
        name_re = re.compile("|".join(names)) if names else None
        path_re = re.compile("|".join(paths)) if paths else None
    except re.error as e:
        raise ValueError(f"bad glob {pattern!r}: {e}")
    return lambda rel: bool(name_re and name_re.fullmatch(rel.rsplit("/", 1)[-1])
                            or path_re and path_re.fullmatch(rel))


def narrow(files: dict, base: Path, path: str | None, glob: str | None) -> dict:
    """The entries of project_files() at or under `path` that match `glob`. A
    glob with a slash may start at the project root or at `path`. ValueError (or
    fsutil's 400 on the host) for a path outside the project or a broken glob."""
    under = ""
    if path and path.strip():
        root = safe_join(base, path.strip().replace("\\", "/"))
        root.is_dir()                   # an impossible name (too long) fails here, plainly
        under = root.relative_to(base.resolve()).as_posix()
        under = "" if under == "." else under
    if under:
        files = {rel: f for rel, f in files.items()
                 if rel == under or rel.startswith(under + "/")}
    if glob and glob.strip():
        match = glob_filter(glob)
        files = {rel: f for rel, f in files.items()
                 if match(rel) or (under and match(rel[len(under) + 1:]))}
    return files


def build_index(slug: str, subdir: str = "code") -> dict:
    base = settings.projects_dir / slug
    # the turn's own unsynced writes included, or the map misses what it just wrote
    files = narrow(project_files(slug, base, skip=SKIP_DIRS, dotfiles=False),
                   base, subdir, None)
    under = safe_join(base, subdir).relative_to(base.resolve()).as_posix() if subdir else "."
    notes_dir = base / NOTES_SUBDIR
    notes_dir.mkdir(parents=True, exist_ok=True)

    entries = []  # (relpath, lines, size, symbols)
    total = 0
    for rel, (p, _) in files.items():
        rel = rel if under == "." else rel[len(under) + 1:] or p.name
        try:
            size = p.stat().st_size
            if p.name.startswith(".") or size > MAX_FILE_BYTES or not _is_text(p):
                continue
            text = _text_of(p)
        except OSError:
            continue
        total += size
        entries.append((rel, len(text.splitlines()), size,
                        _symbols(p.suffix, text)))

    by_dir: dict[str, list] = {}
    for e in entries:
        by_dir.setdefault(str(Path(e[0]).parent), []).append(e)
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    lines = ["# Codebase index", "",
             f"built: {when}", f"root: {subdir or '.'}",
             f"files: {len(entries)}  dirs: {len(by_dir)}  total: {total} bytes", ""]
    shown = 0
    for d in sorted(by_dir):
        lines.append(f"## {d}/" if d != "." else "## (root)")
        for rel, n_lines, _size, syms in by_dir[d]:
            if shown >= INDEX_MAX_ENTRIES:
                break
            head = ", ".join(syms[:3])
            lines.append(f"{rel} ({n_lines} lines)" + (f" — {head}" if head else ""))
            shown += 1
        lines.append("")
        if shown >= INDEX_MAX_ENTRIES:
            lines.append(f"...(truncated at {INDEX_MAX_ENTRIES} files)")
            break
    (notes_dir / "INDEX.md").write_text("\n".join(lines) + "\n")

    # per-top-level-dir detail, so each note stays individually small
    by_top: dict[str, list] = {}
    for e in entries:
        parts = Path(e[0]).parts
        top = parts[0] if len(parts) > 1 else "_root"
        by_top.setdefault(top, []).append(e)
    for top, group in by_top.items():
        out = [f"# {subdir or '.'}/{top}" if top != "_root" else f"# {subdir or '.'} (root files)", ""]
        for rel, n_lines, size, syms in group:
            out.append(f"## {rel} ({n_lines} lines, {size} B)")
            out += [f"- {s}" for s in syms] or ["- (no symbols found)"]
            out.append("")
        (notes_dir / f"{top}.md").write_text("\n".join(out) + "\n")

    return {"files": len(entries), "dirs": len(by_dir), "bytes": total,
            "notes": [f"{NOTES_SUBDIR}/INDEX.md"]
                     + sorted(f"{NOTES_SUBDIR}/{t}.md" for t in by_top)}


# --- search -----------------------------------------------------------------------

LINE_MAX = 240          # what is shown of one line


def _finder(query: str, regex: bool) -> Callable[[str], int]:
    """line -> where the match starts, or -1. Case-insensitive."""
    if regex:
        try:
            pat = re.compile(query, re.I)
        except re.error as e:
            raise ValueError(f"bad regex: {e}")

        def find(line: str) -> int:
            m = pat.search(line)
            return m.start() if m else -1
        return find
    needle = query.lower()
    return lambda line: line.lower().find(needle)


def _clip(line: str, at: int = 0) -> str:
    """One line for a result: whole, indentation and all, unless it is very long;
    then the stretch around `at`, with what was cut said."""
    if len(line) <= LINE_MAX:
        return line
    start = 0 if at < LINE_MAX - 60 else at - 60
    end = start + LINE_MAX
    return (("…" if start else "") + line[start:end]
            + (f"… [line has {len(line):,} chars]" if end < len(line) or start else ""))


def _text_of(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace")


def search_code(slug: str, query: str, subdir: str | None = None,
                regex: bool = False, glob: str | None = None) -> dict:
    """Case-insensitive scan, line by line, of the project as the turn sees it
    (project_files). Returns {"counts": {path: matching lines}, "too_big": [paths
    not searched], "hits": hits(path, n, context=1)}; `hits` gives the first n
    matches of a file, each a list of (line number, is the match, text) rows with
    `context` lines around it: a bare match line usually forces a full-file read,
    a line of context usually doesn't."""
    find = _finder(query, regex)
    base = settings.projects_dir / slug
    files = project_files(slug, base, skip=SKIP_DIRS)
    chosen = narrow(files, base, subdir, glob)
    if subdir:                      # the notes (the codebase index) are always in scope
        chosen = {**chosen, **narrow(files, base, "notes", glob)}
    counts: dict[str, int] = {}
    too_big: list[str] = []
    needle = None if regex else query.lower()
    for rel, (p, _) in chosen.items():
        try:
            if not _is_text(p):
                continue
            if p.stat().st_size > SEARCH_MAX_BYTES:
                too_big.append(rel)
                continue
            text = _text_of(p)
        except OSError:             # went away, or unreadable: not a reason to fail the search
            continue
        if needle is not None and needle not in text.lower():
            continue
        n = sum(find(line) >= 0 for line in text_lines(text))
        if n:
            counts[rel] = n

    def hits(rel: str, n: int, context: int = 1) -> list[list[tuple[int, bool, str]]]:
        lines = text_lines(_text_of(chosen[rel][0]))
        out = []
        for i, line in enumerate(lines):
            at = find(line)
            if at < 0:
                continue
            out.append([(j + 1, j == i, _clip(lines[j], at if j == i else 0))
                        for j in range(max(0, i - context), min(len(lines), i + context + 1))])
            if len(out) >= n:
                break
        return out
    return {"counts": counts, "too_big": too_big, "hits": hits}


def index_stale(slug: str, subdir: str = "code") -> int:
    """How many indexed-scope files changed since notes/codebase/ was built.
    0 = fresh, or no index exists yet (nothing to be stale)."""
    base = settings.projects_dir / slug
    # resolve via writes so an index built earlier THIS guest turn (sitting in
    # the .staging overlay) counts; on the host resolve() is a plain file check
    from . import writes
    index = writes.resolve(slug, f"{NOTES_SUBDIR}/INDEX.md")
    if index is None:
        return 0
    built = index.stat().st_mtime
    try:
        root = safe_join(base, subdir) if subdir else base
    except ValueError:
        return 0
    return sum(1 for p in _walk(root) if p.stat().st_mtime > built)
