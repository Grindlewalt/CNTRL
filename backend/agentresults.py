"""What an agent hands back, in one shape its parent can trust.

A report used to be prose: the parent could not tell what the child did from what
it said it did. A result keeps the two apart:

  recorded  CNTRL's own record: the files its write calls changed, the commands it
            ran and how each one exited, the calls, the time, the tokens. Read from
            tool_calls (and from git for a child with its own copy), never from
            the child's words.
  claimed   the child's words: its summary, the problems it says are open and,
            when a schema was given, `result`, checked for shape. Checked for
            shape is all: a well-formed claim is still a claim.

A child is asked to end its answer with one ```json block holding the three
claimed fields (ASK). One that does not still gets a summary, cut from its answer.
"""
from __future__ import annotations

import json
import re

from .agenttree import INTERRUPTED_PREFIX
from .compaction import is_failed_turn

HOW_TO_READ = ("`recorded` is CNTRL's own record of what the agent did; `claimed` is the "
               "agent's own words, unverified.")

ASK = """# How to end
End your final answer with this block, after anything else you want to say:
```json
{"summary": "the outcome in a few sentences", "open_problems": ["what is not done, or not checked"]%s}
```
An empty open_problems list means you checked that nothing is left."""

SUMMARY_CHARS = 1500
MAX_FILES, MAX_COMMANDS, MAX_PROBLEMS = 40, 20, 12
COMMAND_CHARS = 160


def ask(schema: dict | None) -> str:
    """What a child is told about the shape of its answer."""
    if schema is None:
        return ASK % ""
    return (ASK % ', "result": ...' + "\n`result` must match this JSON schema:\n```\n"
            + json.dumps(schema, ensure_ascii=False) + "\n```")


# --- the schema ------------------------------------------------------------------
# A small, closed part of JSON Schema. Anything outside it is refused at the spawn:
# a keyword that is silently ignored is a check the parent thinks it has.

_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool,
          "array": list, "object": dict, "null": type(None)}
_KEYS = {"type", "properties", "required", "items", "enum", "const", "additionalProperties",
         "minItems", "maxItems", "minLength", "maxLength", "minimum", "maximum", "anyOf",
         "oneOf", "allOf"}
_NOTES = {"description", "title", "default", "examples", "format", "$schema"}
MAX_SCHEMA_CHARS, MAX_DEPTH = 6000, 10


def normalize_schema(raw) -> tuple[dict | None, str | None]:
    """(schema, None) or (None, what is wrong with it). Also takes the short form
    {"path": "string", "lines": ["integer"], "note?": "string"}."""
    if not isinstance(raw, dict) or not raw:
        return None, "`result` must be an object: a JSON schema, or {\"field\": \"type\"}"
    if len(json.dumps(raw)) > MAX_SCHEMA_CHARS:
        return None, f"the result schema is over {MAX_SCHEMA_CHARS} characters"
    try:
        schema = raw if _is_schema(raw) else _expand(raw, 0)
        _vet(schema, "result", 0)
    except ValueError as e:
        return None, str(e)
    return schema, None


def _is_schema(d: dict) -> bool:
    if not set(d) <= _KEYS | _NOTES:
        # {"type": "object", "pattern": ...} means a schema with a keyword we do
        # not have, and must be refused as one, not read as a field list
        return d.get("type") == "object" and isinstance(d.get("properties"), dict)
    t = d.get("type")
    return (t is None or isinstance(t, list) or t in _TYPES) and not (
        # {"title": "string"} is a field list, whatever JSON Schema calls "title"
        set(d) <= _NOTES)


def _expand(v, depth: int) -> dict:
    if depth > MAX_DEPTH:
        raise ValueError("the result schema is nested too deep")
    if isinstance(v, str):
        if v not in _TYPES:
            raise ValueError(f"unknown type {v!r} in the result schema "
                             f"(use {', '.join(_TYPES)})")
        return {"type": v}
    if isinstance(v, list):
        if len(v) != 1:
            raise ValueError("a list in the short form holds one type: [\"string\"]")
        return {"type": "array", "items": _expand(v[0], depth + 1)}
    if isinstance(v, dict):
        if depth and _is_schema(v):
            return v
        return {"type": "object",
                "properties": {k.removesuffix("?"): _expand(x, depth + 1) for k, x in v.items()},
                "required": [k for k in v if not k.endswith("?")]}
    raise ValueError(f"the result schema has {v!r} where a type belongs")


def _vet(s, at: str, depth: int) -> None:
    if depth > MAX_DEPTH:
        raise ValueError("the result schema is nested too deep")
    if s is True or s is False:
        return
    if not isinstance(s, dict):
        raise ValueError(f"{at}: a schema must be an object")
    odd = set(s) - _KEYS - _NOTES
    if odd:
        raise ValueError(f"{at}: not supported here: {', '.join(sorted(odd))} "
                         f"(supported: {', '.join(sorted(_KEYS))})")
    types = s.get("type", [])
    for t in types if isinstance(types, list) else [types]:
        if t not in _TYPES:
            raise ValueError(f"{at}: unknown type {t!r}")
    props = s.get("properties", {})
    if not isinstance(props, dict):
        raise ValueError(f"{at}.properties must be an object")
    for k, v in props.items():
        _vet(v, f"{at}.{k}", depth + 1)
    req = s.get("required", [])
    if not isinstance(req, list) or any(not isinstance(k, str) for k in req):
        raise ValueError(f"{at}.required must be a list of names")
    if "enum" in s and not isinstance(s["enum"], list):
        raise ValueError(f"{at}.enum must be a list")
    for k in ("minItems", "maxItems", "minLength", "maxLength", "minimum", "maximum"):
        if k in s and (isinstance(s[k], bool) or not isinstance(s[k], (int, float))):
            raise ValueError(f"{at}.{k} must be a number")
    for k in ("items", "additionalProperties"):
        if k in s:
            _vet(s[k], f"{at}.{k}", depth + 1)
    for k in ("anyOf", "oneOf", "allOf"):
        if k in s:
            if not isinstance(s[k], list) or not s[k]:
                raise ValueError(f"{at}.{k} must be a list of schemas")
            for x in s[k]:
                _vet(x, f"{at}.{k}", depth + 1)


def _is(v, t: str) -> bool:
    if isinstance(v, bool):
        return t == "boolean"
    if t == "integer" and isinstance(v, float):
        return v.is_integer()
    return isinstance(v, _TYPES[t])


def errors(v, s, at: str = "result") -> list[str]:
    """What does not match, one line each; empty when it does."""
    if s is True:
        return []
    if s is False:
        return [f"{at}: not allowed"]
    types = s.get("type")
    if types is not None:
        types = types if isinstance(types, list) else [types]
        if not any(_is(v, t) for t in types):
            got = next(t for t in _TYPES if _is(v, t))
            return [f"{at}: expected {' or '.join(types)}, got {got}"]
    out: list[str] = []
    if "enum" in s and v not in s["enum"]:
        out.append(f"{at}: must be one of {json.dumps(s['enum'], ensure_ascii=False)[:200]}")
    if "const" in s and v != s["const"]:
        out.append(f"{at}: must be {json.dumps(s['const'], ensure_ascii=False)[:100]}")
    if isinstance(v, dict):
        props = s.get("properties") or {}
        out += [f"{at}.{k}: missing" for k in s.get("required") or [] if k not in v]
        extra = s.get("additionalProperties", True)
        for k, x in v.items():
            if k in props:
                out += errors(x, props[k], f"{at}.{k}")
            elif extra is not True:
                out += errors(x, extra, f"{at}.{k}")
    elif isinstance(v, list):
        if len(v) < s.get("minItems", 0):
            out.append(f"{at}: needs at least {s['minItems']} items, has {len(v)}")
        if len(v) > s.get("maxItems", len(v)):
            out.append(f"{at}: at most {s['maxItems']} items, has {len(v)}")
        if "items" in s:
            for i, x in enumerate(v):
                out += errors(x, s["items"], f"{at}[{i}]")
    elif isinstance(v, str):
        if len(v) < s.get("minLength", 0):
            out.append(f"{at}: shorter than {s['minLength']} characters")
        if len(v) > s.get("maxLength", len(v)):
            out.append(f"{at}: longer than {s['maxLength']} characters")
    elif isinstance(v, (int, float)) and not isinstance(v, bool):
        if v < s.get("minimum", v):
            out.append(f"{at}: below {s['minimum']}")
        if v > s.get("maximum", v):
            out.append(f"{at}: above {s['maximum']}")
    for k in ("anyOf", "oneOf"):
        if k in s and all(errors(v, x, at) for x in s[k]):
            out.append(f"{at}: matches none of the {len(s[k])} allowed forms")
    for x in s.get("allOf") or []:
        out += errors(v, x, at)
    return out[:8]


# --- the block at the end of an answer -----------------------------------------------

_BLOCK = re.compile(r"```(?:json)?[ \t]*\n(.*?)\n?[ \t]*```", re.S | re.I)
_FIELDS = {"summary", "open_problems", "result"}


def _find(final: str) -> tuple[dict | None, tuple[int, int] | None]:
    """The last fenced JSON object of an answer and where it stands. An answer that
    is nothing but the object counts too."""
    for m in reversed(list(_BLOCK.finditer(final or ""))):
        try:
            d = json.loads(m.group(1))
        except ValueError:
            continue
        if isinstance(d, dict):
            return d, m.span()
    text = (final or "").strip()
    if text.startswith("{") and text.endswith("}"):
        try:
            d = json.loads(text)
        except ValueError:
            return None, None
        if isinstance(d, dict):
            return d, (0, len(final))
    return None, None


def claims(final: str, schema: dict | None) -> dict:
    """{"summary", "open_problems"[, "result"][, "errors"]} out of an answer."""
    block, span = _find(final)
    own = block is not None and bool(_FIELDS & set(block))
    if block is not None and not own and schema is not None:
        # the bare result, without the wrapper round it: take it for what it is
        block, own = {"result": block}, True
    block = block if own else {}
    prose = final if not own or span is None else final[:span[0]] + final[span[1]:]
    summary = block.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        summary = " ".join(prose.split())
    problems = block.get("open_problems")
    if isinstance(problems, str):
        problems = [problems] if problems.strip() else []
    if not isinstance(problems, list):
        problems = []
    out = {"summary": _cut(summary.strip(), SUMMARY_CHARS),
           "open_problems": [_cut(str(p), 300) for p in problems[:MAX_PROBLEMS]]}
    if schema is not None:
        errs = (errors(block["result"], schema) if "result" in block
                else ["there is no `result` in the closing ```json block"])
        if errs:
            out["errors"] = errs
        else:
            out["result"] = block["result"]
    return out


def checker(schema: dict | None):
    """For _run_headless(check=): an answer -> what to say to the child about it, or
    None when it is fine. No schema, nothing to check."""
    if schema is None:
        return None

    def check(final: str) -> str | None:
        errs = claims(final, schema).get("errors")
        if not errs:
            return None
        return ("Your result does not match the schema you were given:\n"
                + "\n".join(f"- {e}" for e in errs)
                + "\nReply with the corrected ```json block and nothing else. Fix the shape, "
                "not the facts: if you do not know a value, say so in open_problems rather "
                "than making one up.")
    return check


def with_block(final: str, again: str) -> str:
    """The first answer with its closing block replaced by the repaired one, so the
    run's last message is its whole answer and not a lone block."""
    _, new = _find(again)
    if new is None:
        return final
    _, old = _find(final)
    block = again[new[0]:new[1]]
    if not block.lstrip().startswith("```"):
        block = f"```json\n{block.strip()}\n```"
    head = final if old is None else final[:old[0]] + final[old[1]:]
    return f"{head.rstrip()}\n\n{block}".strip()


# --- the record ------------------------------------------------------------------------

_KEPT = re.compile(r"^kept \d+ changed file\(s\): (.*?)(?: …)?$", re.M)
_EXIT = re.compile(r"^exit (-?\d+|None) · [\d.]+s( · KILLED)?")

_SUBTREE = """
WITH RECURSIVE t(id) AS (
    SELECT ? UNION SELECT c.id FROM conversations c JOIN t ON c.parent_conversation_id = t.id)
SELECT tc.tool, tc.args, tc.result FROM tool_calls tc JOIN t ON t.id = tc.conversation_id
ORDER BY tc.id"""


async def recorded(db, cid: int) -> dict:
    """The files and commands of a run and of the agents it started, from the calls
    CNTRL recorded. A call that failed changed nothing and is not a file."""
    files: dict[str, None] = {}
    commands: list[dict] = []
    calls = 0
    async with db.execute(_SUBTREE, (cid,)) as cur:
        async for r in cur:
            calls += 1
            res = r["result"] or ""
            if r["tool"] not in ("write_file", "edit_file", "run_code"):
                continue
            try:
                args = json.loads(r["args"] or "{}")
            except ValueError:
                args = {}
            if r["tool"] != "run_code":
                if res.startswith(("wrote ", "edited ")) and args.get("path"):
                    files[_path(args["path"])] = None
                continue
            m = _EXIT.match(res)
            what = args.get("command") or "python: " + str(args.get("code") or "").strip()
            c = {"cmd": _cut(" ".join(str(what).split()), COMMAND_CHARS)}
            if m is None:
                c["error"] = _cut(res.splitlines()[0] if res else "no output", 120)
            else:
                c["exit"] = int(m.group(1)) if m.group(1) != "None" else None
                if m.group(2):
                    c["timed_out"] = True
            commands.append(c)
            for k in _KEPT.finditer(res):
                files.update((_path(f), None) for f in k.group(1).split(", ") if f.strip())
    return {"files_changed": list(files), "commands": commands, "tool_calls": calls}


def _path(p) -> str:
    return str(p).strip().removeprefix("./")


async def last_words(db, cid: int) -> str:
    """What a run that did not finish got to: its last answer, else the last thing it
    said between two calls. What a child stopped at a limit hands back."""
    async with db.execute(
            "SELECT content FROM messages WHERE conversation_id = ? AND role = 'assistant' "
            "AND content NOT LIKE ? ORDER BY id DESC LIMIT 5",
            (cid, INTERRUPTED_PREFIX + "%")) as cur:
        async for row in cur:           # not the row that says how it died, either
            if (row["content"] or "").strip() and not is_failed_turn(row["content"]):
                return row["content"]
    async with db.execute("SELECT text FROM turn_narration WHERE conversation_id = ? "
                          "ORDER BY id DESC LIMIT 1", (cid,)) as cur:
        row = await cur.fetchone()
    return row["text"] if row else ""


# --- rendering ------------------------------------------------------------------------

def _cut(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n - 2].rstrip() + " …"


def _trim(r: dict, files: int, commands: int, summary: int, problems: int) -> dict:
    """A copy of one result with its lists and its summary cut, saying what was cut.
    `result` is never cut: half a value is a wrong value."""
    out = json.loads(json.dumps(r))
    rec, cl = out.get("recorded") or {}, out.get("claimed") or {}
    f, c = rec.get("files_changed") or [], rec.get("commands") or []
    if len(f) > files:
        rec["files_changed"], rec["more_files"] = f[:files], len(f) - files
    if len(c) > commands:
        # how it ended: the last ones, after the latest that failed before them
        failed = [x for x in c[:-commands] if x.get("exit") != 0]
        rec["commands"] = failed[-max(1, commands // 2):] + c[-commands:]
        rec["more_commands"] = len(c) - len(rec["commands"])
    if cl.get("summary"):
        cl["summary"] = _cut(cl["summary"], summary)
    if len(cl.get("open_problems") or []) > problems:
        n = len(cl["open_problems"]) - problems
        cl["open_problems"] = cl["open_problems"][:problems] + [f"... and {n} more"]
    return out


def _bare(r: dict) -> dict:
    """The outcome and the counts: fifty results at once."""
    rec, cl = r.get("recorded") or {}, r.get("claimed") or {}
    cmds = rec.get("commands") or []
    out = {k: r[k] for k in ("id", "name", "status", "why") if r.get(k) is not None}
    if out.get("why"):
        out["why"] = _cut(out["why"], 80)
    out["recorded"] = {"files_changed": len(rec.get("files_changed") or []),
                       "commands": len(cmds),
                       "failed": sum(1 for c in cmds if c.get("exit") != 0)}
    out["claimed"] = {"summary": _cut(cl.get("summary") or "", 60)}
    if "result" in cl:
        out["claimed"]["result"] = cl["result"]
    return out


# from everything down: (files, commands, summary, problems), then _bare
_SIZES = ((MAX_FILES, MAX_COMMANDS, SUMMARY_CHARS, MAX_PROBLEMS), (15, 6, 700, 6),
          (6, 3, 300, 3), (3, 1, 140, 1))


def render(results: list[dict], room: int) -> str:
    """One line of JSON per result, all of them within `room` characters: every
    agent keeps its outcome, and what does not fit is cut evenly and counted."""
    def fits(rows: list[dict]) -> str | None:
        text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
        return text if len(text) <= room else None

    for size in _SIZES:
        text = fits([_trim(r, *size) for r in results])
        if text is not None:
            return text
    rows = [_bare(r) for r in results]
    # only big `result` values are left to cut: the longest go behind a read first
    for r in sorted(rows, key=lambda r: -len(json.dumps(r))):
        if fits(rows) is not None:
            break
        if "result" in r["claimed"]:
            r["claimed"]["result"] = (f"(too long to show here: agents(action=\"read\", "
                                      f"id={r.get('id')}))")
    return "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
