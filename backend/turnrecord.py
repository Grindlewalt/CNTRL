"""The short record a past turn leaves in the model's history.

A finished turn used to come back as prose only, so the next one reread the same
files and did not know which commands had passed. Now it also leaves which files
it changed, which commands it ran and how each ended, and what failed: a few
hundred tokens, never the output itself.

The record rides on ONE real call of the turn, as that call's (shortened) result.
A made-up "history" tool would be imitated by the model, and tool output has to
stay in a tool message anyway: it is untrusted text (a page, a cloned repo, a
program's stderr), and in a user or system message it would read as an
instruction. What little of it is kept, the last line of a failure, is quoted on
one line, and left out altogether for a turn that used an untrusted tool.
"""
import json
import re

WRITES = ("write_file", "local_write_file")
EDITS = ("edit_file", "local_edit_file")
COMMANDS = ("run_code", "local_shell")
READS = ("read_file", "local_read_file")

ARGS_MAX = 300          # of the call that carries the record
QUOTE_FROM = 600        # a record smaller than this quotes no output
RESULT_STORED = 10_000  # a tool_calls row's result is cut there (loop.db_tool_sink)

_EXIT = re.compile(r"exit (-?\d+)\b[^\n]*")
# run_code's own closing line; the names in it are the program's, not the agent's
_KEPT = re.compile(r"^kept \d+ changed file\(s\): (.+)$", re.M)
_PLAIN_PATH = re.compile(r"[\w.@+~/-]{1,120}")
# what run_code adds below a program's output
_HARNESS_LINE = re.compile(r"kept \d+ changed|NOT kept|\[|\(no |\(background |--- std")
_TELLING = re.compile(r"error|fail|exception|assert|denied|not found|cannot", re.I)


# --- making text fit ------------------------------------------------------------------

def level(sizes: list[int], room: int) -> int:
    """The largest cap L for which sum(min(size, L)) fits `room`: small texts stay
    whole and only the long ones give way."""
    left, todo = max(0, room), sorted(sizes)
    for i, size in enumerate(todo):
        share = left // (len(todo) - i)
        if size > share:
            return share
        left -= size
    return todo[-1] if todo else 0


def elide(text: str, cap: int) -> str:
    """`text` in at most `cap` characters: its start and its end, and between them
    how much was left out."""
    if len(text) <= cap:
        return text

    def mark(n: int) -> str:
        return f"\n[... {n:,} characters left out ...]\n"
    keep = cap - len(mark(len(text)))
    if keep < 20:
        return text[:max(0, cap)]
    head = keep * 2 // 3
    return text[:head] + mark(len(text) - keep) + text[len(text) - (keep - head):]


def _line(text, cap: int) -> str:
    """One line, cut."""
    s = " ".join(str(text).split())
    return s if len(s) <= cap else s[:cap - 1] + "…"


# --- reading the calls ----------------------------------------------------------------

def _args(c) -> dict:
    try:
        args = json.loads(c["args"] or "{}")
    except ValueError:
        return {}
    return args if isinstance(args, dict) else {}


def _failed(c) -> bool:
    result = c["result"] or ""
    if c["tool"] in COMMANDS and (m := _EXIT.match(result)):
        return m[1] != "0"
    return result.startswith("error:")


def _why(c) -> str:
    """The one line of a failed call's output that says most, or ""."""
    result = c["result"] or ""
    if c["tool"] not in COMMANDS or result.startswith("error:"):
        return result.split("\n", 1)[0].removeprefix("error:").strip()
    lines = [ln.strip() for ln in result.split("\n")[1:]
             if ln.strip() and not _HARNESS_LINE.match(ln)]
    return next((ln for ln in reversed(lines) if _TELLING.search(ln)), lines[-1] if lines else "")


def _files(calls) -> list[str]:
    """Files changed, the last touched last: "a.py (2 edits)", "new.py"."""
    edits: dict[str, int] = {}
    for c in calls:
        if _failed(c) and c["tool"] not in COMMANDS:
            continue
        if c["tool"] in WRITES + EDITS:
            path = _line(_args(c).get("path") or "?", 120)
            edits[path] = edits.pop(path, 0) + (c["tool"] in EDITS)
        elif c["tool"] in COMMANDS and len(c["result"] or "") < RESULT_STORED:
            kept = _KEPT.findall(c["result"] or "")
            for path in kept[-1].removesuffix(" …").split(", ") if kept else ():
                if _PLAIN_PATH.fullmatch(path):
                    edits[path] = edits.pop(path, 0)
    return [p + (f" ({n} edit{'s' * (n != 1)})" if n else "") for p, n in edits.items()]


def _commands(calls, quote: bool) -> list[str]:
    """Each distinct command once, with how its last run ended."""
    runs: dict[str, dict] = {}
    for c in calls:
        if c["tool"] not in COMMANDS:
            continue
        args = _args(c)
        shown = _line(args.get("command") or args.get("code") or "?", 120).replace("`", "'")
        was = runs.pop(shown, {"n": 0, "failed": False})
        runs[shown] = {"n": was["n"] + 1, "failed": _failed(c), "before": was["failed"], "call": c}
    out = []
    for shown, r in runs.items():
        first = (r["call"]["result"] or "").split("\n", 1)[0]
        m = _EXIT.match(first)
        how = f"exit {m[1]}" if m else "failed" if r["failed"] else "ran"
        if m and "KILLED" in first:
            how += ", killed at its time limit"
        if r["n"] > 1:
            how += (f" (run {r['n']} times"
                    + (", failed before)" if r["before"] and not r["failed"] else ")"))
        why = _line(_why(r["call"]), 140) if quote and r["failed"] else ""
        out.append(f"`{shown}` {how}" + (f": {json.dumps(why, ensure_ascii=False)}" if why else ""))
    return out


def _failures(calls, quote: bool) -> list[str]:
    """Failed calls that are not commands and that no later call put right."""
    bad: dict[str, dict] = {}
    for c in calls:
        if c["tool"] in COMMANDS:
            continue
        path = _args(c).get("path")
        label = _line(f"{c['tool']} {path}" if isinstance(path, str) else c["tool"], 120)
        was = bad.pop(label, {"n": 0})
        if _failed(c):
            bad[label] = {"n": was["n"] + 1, "call": c}
    out = []
    for label, r in bad.items():
        why = _line(_why(r["call"]), 140) if quote else ""
        out.append(label + (f" ({r['n']} times)" if r["n"] > 1 else "")
                   + (f": {json.dumps(why, ensure_ascii=False)}" if why else ""))
    return out


# --- the record ------------------------------------------------------------------------

def _section(label: str, items: list[str], room: int) -> str:
    """`label: items`, the newest kept when they do not all fit."""
    full = f"{label}: " + "; ".join(items)
    if len(full) <= room:
        return full
    kept: list[str] = []
    room -= len(label) + 2 + len("0,000 earlier; ")
    for item in reversed(items):
        item = item if kept else _line(item, max(20, room))
        if kept and len(item) + 2 > room:
            break
        kept.insert(0, item)
        room -= len(item) + 2
    left = len(items) - len(kept)
    return f"{label}: " + (f"{left:,} earlier; " if left else "") + "; ".join(kept)


def summarize(calls, cap: int, *, how: str = "", quote: bool = True) -> str | None:
    """What a turn's tool calls did, in about `cap` characters, or None when they
    changed nothing, ran nothing and failed nowhere. `how` says the turn did not
    finish. `quote` allows one line of output per failure."""
    quote = quote and cap >= QUOTE_FROM
    sections = [("files changed", _files(calls)), ("commands", _commands(calls, quote)),
                ("failed", _failures(calls, quote))]
    sections = [(label, items) for label, items in sections if items]
    if not sections:
        return None
    head = f"[This turn{f' ({how})' if how else ''}, recorded by the harness; output is not kept."
    room = cap - len(head) - 1
    sizes = [len(label) + 3 + len("; ".join(items)) for label, items in sections]
    each = level(sizes, room)
    lines = [_section(label, items, each) for label, items in sections]
    room -= sum(len(ln) + 1 for ln in lines)
    read = list(dict.fromkeys(_line(_args(c).get("path") or "?", 120) for c in calls
                              if c["tool"] in READS and not _failed(c)))
    if read and room >= 60:
        lines.append(_section("read", read, room))
    return "\n".join([head, *lines]) + "]"


def _shrink(value, cap: int):
    """`value` with every string longer than `cap` cut (and said to be)."""
    if isinstance(value, str):
        return value if len(value) <= cap else f"{value[:cap]}… [+{len(value) - cap} chars]"
    if isinstance(value, list):
        return [_shrink(v, cap) for v in value]
    if isinstance(value, dict):
        return {k: _shrink(v, cap) for k, v in value.items()}
    return value


def trim_args(raw: str | None, cap: int) -> str:
    """A call's arguments with the long strings (a whole file written, a big
    patch) cut, still valid JSON: a provider may parse the history's
    arguments, so the cut is made on the values, never on the text."""
    raw = raw or "{}"
    if len(raw) <= cap:
        return raw
    try:
        return json.dumps(_shrink(json.loads(raw), cap), ensure_ascii=False)
    except ValueError:
        return json.dumps({"arguments": f"{raw[:cap]}… [+{len(raw) - cap} chars]"})


def _carrier_args(c) -> str:
    """The arguments of the call that carries the record, never over ARGS_MAX: the
    cut above is per string, and a call can have any number of them."""
    if len(c["args"] or "") <= ARGS_MAX:
        return c["args"] or "{}"
    args = {k: _shrink(v, ARGS_MAX // 5) for k, v in _args(c).items()
            if not isinstance(v, (list, dict))}
    while len(json.dumps(args, ensure_ascii=False)) > ARGS_MAX:
        args.popitem()
    return json.dumps(args, ensure_ascii=False)


def messages(calls, cap: int, *, how: str = "", quote: bool = True) -> list[dict]:
    """The record as history: one call of the turn and its answer, or [] when there
    is nothing to record. The last command carries it, else the last file written,
    else the last failure."""
    text = summarize(calls, cap, how=how, quote=quote)
    if text is None:
        return []
    c = (next((c for c in reversed(calls) if c["tool"] in COMMANDS), None)
         or next((c for c in reversed(calls) if c["tool"] in WRITES + EDITS and not _failed(c)), None)
         or next(c for c in reversed(calls) if _failed(c)))
    m = _EXIT.match(c["result"] or "") if c["tool"] in COMMANDS else None
    status = _line(m[0], 80) if m else "failed" if _failed(c) else "done"
    return call_messages(c, _carrier_args(c), f"{status}\n{text}")


def call_messages(c, args: str, result: str) -> list[dict]:
    """One tool_calls row as the pair of messages a model reads it as: the
    assistant's call and the tool's answer."""
    call_id = f"h{c['id']}"
    return [{"role": "assistant", "content": None, "tool_calls": [
                {"id": call_id, "type": "function",
                 "function": {"name": c["tool"], "arguments": args}}]},
            {"role": "tool", "tool_call_id": call_id, "content": result}]
