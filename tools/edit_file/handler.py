import difflib
import re

from backend.codeindex import text_lines
from backend.fsutil import find_file
from backend.writes import SecretLeakError, apply_write, resolve
from backend.agent.tools.toolctx import files_dir as _files_dir
from backend.agent.tools.toolctx import require_files as require_project

SHOWN_LINES = 12        # of the nearest text, when `find` is not in the file
SHOWN_CHARS = 200       # of one of them
SCAN_LINES = 20_000     # how far into a file the nearest text is looked for

# --- the edit itself --------------------------------------------------------------

# read_file shows every line ending as \n, so that is what `find` holds: in the file
# it stands for whichever ending is there
_EOL = r"(?:\r\n|\n|\r(?!\n))"


def _spans(text: str, find: str) -> list[tuple[int, int]]:
    pattern = _EOL.join(re.escape(part) for part in find.split("\n"))
    return [m.span() for m in re.finditer(pattern, text)]


def _eol(text: str) -> str:
    """The line ending most of the text uses."""
    crlf = text.count("\r\n")
    if crlf * 2 > text.count("\n"):
        return "\r\n"
    return "\r" if "\r" in text and "\n" not in text else "\n"


def _splice(text: str, spans: list[tuple[int, int]], replace: str) -> str:
    """`replace` in place of each span; nothing outside them changes, line endings
    included. New lines get the ending of the text they replace, else the file's."""
    out, last, usual = [], 0, _eol(text)
    for a, b in spans:
        old = re.search(_EOL, text[a:b])
        new = replace
        if "\r" in text:
            new = replace.replace("\r\n", "\n").replace("\n", old[0] if old else usual)
        out += [text[last:a], new]
        last = b
    return "".join(out) + text[last:]


def _lf(text: str) -> str:
    return re.sub(r"\r\n?", "\n", text)


# --- why a text was not found --------------------------------------------------------

_QUOTES = str.maketrans({c: '"' for c in "'`\u2018\u2019\u201a\u201c\u201d\u201e"})
_NUMBERED = re.compile(r"\s*\d+(?:[:\-|] ?|\t)")


def _spaces(line: str) -> str:
    lead = line[:len(line) - len(line.lstrip())]
    tabs, spaces = lead.count("\t"), lead.count(" ")
    said = [f"{n} {what}{'s' * (n != 1)}" for n, what in ((tabs, "tab"), (spaces, "space")) if n]
    return " and ".join(said) or "no indentation"


def _collapsed(line: str) -> str:
    return " ".join(line.split())


# each way of looking at a line forgives one more thing than the one before it: the
# first under which the texts agree names what is different
_LOOKS = (
    ("trailing spaces differ", str.rstrip),
    ("indentation differs", str.strip),
    ("spacing inside the line differs", _collapsed),
    ("spacing inside the line differs", lambda s: "".join(s.split())),
    ("the quote characters differ", lambda s: _collapsed(s).translate(_QUOTES)),
    ("upper and lower case differ", lambda s: _collapsed(s).translate(_QUOTES).casefold()),
)


def _same_but(lines: list[str], want: list[str]) -> tuple[int, str] | None:
    """(where, what is different) for the first place where `want` fits line for line
    but for spacing, quotes or case."""
    for what, look in _LOOKS:
        have, need = [look(ln) for ln in lines], [look(w) for w in want]
        for i in range(len(have) - len(need) + 1):
            if have[i] == need[0] and have[i:i + len(need)] == need:
                if what == "indentation differs":
                    k = next(k for k, w in enumerate(want)
                             if _spaces(w) != _spaces(lines[i + k]) or k == len(want) - 1)
                    what += f": {_spaces(lines[i + k])} in the file, {_spaces(want[k])} in 'find'"
                return i, what
    return None


def _closest(lines: list[str], want: list[str]) -> int | None:
    """Where the most telling line of `want` has its best look-alike, as the start of
    the whole text; None when nothing comes near."""
    k = max(range(len(want)), key=lambda i: len(want[i].strip()))
    m = difflib.SequenceMatcher(autojunk=False)
    m.set_seq2(want[k].strip()[:300])
    best, at = 0.6, None
    for i, line in enumerate(lines[:SCAN_LINES]):
        m.set_seq1(line.strip()[:300])
        if m.real_quick_ratio() > best and m.quick_ratio() > best and m.ratio() > best:
            best, at = m.ratio(), i
    return None if at is None else max(0, at - k)


def _why_missing(text: str, find: str, replace: str) -> str:
    """What to say after "not found": what is nearest in the file, with its line
    numbers, and what is different about it. "" when nothing is near."""
    text = _lf(text)
    lines, want = text_lines(text), _lf(find).split("\n")
    while want and not want[0].strip():
        want.pop(0)
    while want and not want[-1].strip():
        want.pop()
    if not want:
        return ""
    done = _lf(replace).strip("\n")
    if len(done.strip()) >= 12 and done in text:
        line = text[:text.index(done)].count("\n") + 1
        return (f"But the text in 'replace' is already there, at line {line}: "
                "this edit may be done already.")
    if all(_NUMBERED.match(w) for w in want if w.strip()):
        bare = "\n".join(_NUMBERED.sub("", w, count=1) for w in want)
        if bare in text:
            return ("'find' has the line numbers a tool printed in front of its lines: "
                    "leave them out and it matches.")
    hit = _same_but(lines, want)
    start, what = hit if hit else (_closest(lines, want), "")
    if start is None:
        return ""
    end = min(len(lines), start + len(want))
    where = f"line {start + 1}" if end == start + 1 else f"lines {start + 1}-{end}"
    rows = [f"  {n}: {ln[:SHOWN_CHARS]}{'…' * (len(ln) > SHOWN_CHARS)}"
            for n, ln in enumerate(lines[start:end][:SHOWN_LINES], start + 1)]
    if end - start > SHOWN_LINES:
        rows.append(f"  ... {end - start - SHOWN_LINES} more lines")
    return (f"The nearest text is {where}" + (f" ({what})" if what else "") + ":\n"
            + "\n".join(rows) + "\nCopy it exactly, without the line numbers.")


# --- the tool ---------------------------------------------------------------------

def _checked(edits: list) -> tuple[int, str] | None:
    """(which edit, what is wrong with it) for the first one that is not usable."""
    for i, e in enumerate(edits):
        if not isinstance(e, dict):
            return i, "must be an object with find and replace."
        extra = sorted(set(e) - {"find", "replace", "all"})
        if extra:
            return i, f"has no parameter {', '.join(map(repr, extra))}: it takes find, replace, all?."
        for k in ("find", "replace"):
            if not isinstance(e.get(k), str):
                return i, f"needs {k}, as text."
        if not isinstance(e.get("all", False), bool):
            return i, "needs all to be true or false."
        if not e["find"]:
            return i, ("'find' is empty — pass the exact text to replace (to create or "
                       "overwrite a whole file use write_file).")
        if e["find"] == e["replace"]:
            return i, "find and replace are identical — no change to make."
    return None


async def run(path: str, find: str, replace: str, all: bool = False,
              more: list | None = None) -> str:
    slug = await require_project()
    edits = [{"find": find, "replace": replace, "all": all}, *(more or [])]

    def fail(i: int, why: str) -> str:
        if len(edits) == 1:
            return f"error: {why}"
        return f"error: edit {i + 1} of {len(edits)}: {why}\nNothing was written, the other edits included."

    bad = _checked(edits)
    if bad:
        return fail(*bad)
    p = resolve(slug, path)
    if p is None:
        # named, never written to: which file an edit lands in is not for this
        # tool to guess (the approval the operator gave was for `path`)
        found, _ = find_file(_files_dir(slug), path)
        return f"error: no such file: {path}" + (f". Did you mean {found}?" if found else "")
    try:
        original = text = p.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return f"error: {path} is binary — edit_file only edits text files."
    done = 0
    for i, e in enumerate(edits):
        want = _lf(e["find"])
        spans = _spans(text, want)
        if not spans:
            if i and _spans(original, want):
                return fail(i, "an earlier edit in this call changed the text 'find' looks for. "
                               "Each edit sees the ones before it.")
            why = _why_missing(original, e["find"], e["replace"])
            return fail(i, f"'find' text not found in {path}. " + (why or (
                "Read the file with read_file and copy the exact text, including "
                "whitespace and indentation.")))
        if len(spans) > 1 and not e.get("all"):
            at = sorted({_lf(text[:a]).count("\n") + 1 for a, _ in spans})
            lines = (f" (lines {', '.join(map(str, at[:10]))}{', ...' * (len(at) > 10)})"
                     if len(at) > 1 else "")
            return fail(i, f"'find' matches {len(spans)} places in {path}{lines}. Set all=true to "
                           "replace every occurrence, or extend 'find' with surrounding lines "
                           "to make it unique.")
        text = _splice(text, spans, e["replace"])
        done += len(spans)
    if text == original:
        return ("error: the file would stay as it is — no change to make. (Line endings are "
                "kept as they are; convert them with run_code.)")
    try:
        # all the edits in one write: the host's checks see the file as it will be
        await apply_write(slug, path, text.encode())
    except SecretLeakError as e:
        return (f"error: edit refused — the result would contain the literal value "
                f"of secret(s): {', '.join(e.names)}. Reference secrets as "
                "{{secret:NAME}} placeholders; never paste their values into files.")
    except ValueError as e:        # a protected path (.git, .staging)
        return f"error: edit refused — {e}."
    n = f"{done} replacement{'s' if done != 1 else ''}"
    return f"edited {path} ({f'{len(edits)} edits, ' if len(edits) > 1 else ''}{n})"
