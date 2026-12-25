"""The fixed shape of a child's result (backend/agentresults.py): the schema subset,
the closing block, and the record read from the calls instead of the claims."""
import json

import pytest

from backend import agentresults as ar
from backend.db import get_db, init_db, open_conversation

SHORT = {"path": "string", "lines": ["integer"], "note?": "string"}


def _ok(schema):
    s, err = ar.normalize_schema(schema)
    assert err is None, err
    return s


def test_the_short_form_is_a_schema():
    s = _ok(SHORT)
    assert s["required"] == ["path", "lines"]
    assert ar.errors({"path": "a.py", "lines": [1, 2]}, s) == []
    assert ar.errors({"path": "a.py", "lines": [1, "x"]}, s) == [
        "result.lines[1]: expected integer, got string"]
    assert ar.errors({"lines": []}, s) == ["result.path: missing"]


def test_fields_named_like_keywords_are_fields():
    s = _ok({"title": "string", "type": "string", "path": "string"})
    assert set(s["properties"]) == {"title", "type", "path"}
    assert _ok({"title": "string"})["properties"]["title"] == {"type": "string"}


@pytest.mark.parametrize("bad,why", [
    ({"type": "object", "properties": {"a": {"type": "string", "pattern": "^x"}}}, "pattern"),
    ({"type": "object", "properties": {}, "$ref": "#/x"}, "$ref"),
    ({"a": "str"}, "unknown type"),
    ({"a": ["string", "integer"]}, "one type"),
    ({"type": "object", "properties": {"a": {"type": "text"}}}, "unknown type"),
    ({"type": "array", "items": {"type": "string"}, "minItems": "2"}, "must be a number"),
    ([], "object"), ("string", "object"), ({}, "object")])
def test_a_schema_we_cannot_check_is_refused(bad, why):
    s, err = ar.normalize_schema(bad)
    assert s is None and why in err


@pytest.mark.parametrize("value,schema,n", [
    (True, {"type": "integer"}, 1),               # a bool is not a number
    (3.0, {"type": "integer"}, 0),
    (None, {"type": ["string", "null"]}, 0),
    ("c", {"enum": ["a", "b"]}, 1),
    ({"a": 1, "b": 2}, {"type": "object", "properties": {"a": {}},
                        "additionalProperties": False}, 1),
    ([1], {"type": "array", "minItems": 2}, 1),
    (5, {"type": "number", "maximum": 4}, 1),
    ("x", {"anyOf": [{"type": "integer"}, {"type": "string"}]}, 0),
    ([], {"anyOf": [{"type": "integer"}, {"type": "string"}]}, 1)])
def test_values(value, schema, n):
    assert ar.normalize_schema(schema)[1] is None
    assert len(ar.errors(value, schema)) == n


def _answer(block, prose="I looked around."):
    return f"{prose}\n\n```json\n{json.dumps(block)}\n```"


def test_the_closing_block():
    s = _ok({"n": "integer"})
    c = ar.claims(_answer({"summary": "three", "open_problems": ["docs"], "result": {"n": 3}}), s)
    assert c == {"summary": "three", "open_problems": ["docs"], "result": {"n": 3}}
    # an example block earlier in the answer is not the closing one
    two = "```json\n{\"summary\": \"old\"}\n```\n" + _answer({"summary": "new", "result": {"n": 1}})
    assert ar.claims(two, s)["summary"] == "new"
    # the bare value, and a whole answer that is only JSON
    assert ar.claims(_answer({"n": 4}), s)["result"] == {"n": 4}
    assert ar.claims('{"summary": "x", "result": {"n": 5}}', s)["result"] == {"n": 5}


def test_an_answer_without_a_block_still_has_a_summary():
    c = ar.claims("Fixed the parser.\nTests pass.", None)
    assert c == {"summary": "Fixed the parser. Tests pass.", "open_problems": []}
    c = ar.claims("prose only", _ok({"n": "integer"}))
    assert "result" not in c and "no `result`" in c["errors"][0]


def test_the_repair_note_and_the_repaired_answer():
    s = _ok({"n": "integer"})
    first = _answer({"summary": "three", "result": {"n": "3"}}, "A long report.")
    note = ar.checker(s)(first)
    assert "result.n: expected integer, got string" in note
    fixed = ar.with_block(first, 'Here:\n```json\n{"summary": "three", "result": {"n": 3}}\n```')
    assert fixed.startswith("A long report.") and ar.checker(s)(fixed) is None
    assert fixed.count("```json") == 1
    assert ar.with_block(first, "sorry") == first       # nothing better came back
    assert ar.checker(None) is None


async def _call(db, cid, tool, args, result):
    await db.execute("INSERT INTO tool_calls (conversation_id, tool, args, result) "
                     "VALUES (?, ?, ?, ?)", (cid, tool, json.dumps(args), result))


async def test_the_record_comes_from_the_calls(tmp_env):
    await init_db()
    db = await get_db()
    try:
        cid = await open_conversation(db, project=None, title="t", kind="agent")
        kid = await open_conversation(db, project=None, title="t2", kind="agent", parent=cid)
        await _call(db, cid, "write_file", {"path": "./a.py"}, "wrote ./a.py (10 chars)")
        await _call(db, cid, "write_file", {"path": "b.py"}, "error: write refused")
        await _call(db, cid, "edit_file", {"path": "a.py"}, "edited a.py (1 replacement)")
        await _call(db, cid, "run_code", {"command": "npm test"}, "exit 1 · 2.10s\n--- stdout ---\nx")
        await _call(db, cid, "run_code", {"command": "npm run build"},
                    "exit 0 · 9.00s\n(no output)\nkept 2 changed file(s): dist/x.js, dist/y.js")
        await _call(db, cid, "run_code", {"code": "print(1)"},
                    "exit None · 60.00s · KILLED after 60s timeout")
        await _call(db, kid, "write_file", {"path": "kid.md"}, "wrote kid.md (3 chars)")
        await db.commit()
        rec = await ar.recorded(db, cid)
    finally:
        await db.close()
    assert rec["files_changed"] == ["a.py", "dist/x.js", "dist/y.js", "kid.md"]
    assert rec["commands"] == [
        {"cmd": "npm test", "exit": 1}, {"cmd": "npm run build", "exit": 0},
        {"cmd": "python: print(1)", "exit": None, "timed_out": True}]
    assert rec["tool_calls"] == 7


def _result(i, **claimed):
    return {"id": i, "name": f"agent {i}", "status": "done", "why": None,
            "recorded": {"files_changed": [f"src/{i}/{n}.py" for n in range(30)],
                         "commands": [{"cmd": f"pytest {n}", "exit": int(n % 5 == 0)}
                                      for n in range(15)], "tool_calls": 40},
            "claimed": {"summary": "words " * 200, "open_problems": ["p"] * 9, **claimed}}


def test_fifty_results_fit_and_each_keeps_its_outcome():
    text = ar.render([_result(i) for i in range(50)], 11_000)
    rows = [json.loads(x) for x in text.splitlines()]
    assert len(text) <= 11_000 and [r["id"] for r in rows] == list(range(50))
    assert all(r["status"] == "done" and r["claimed"]["summary"] for r in rows)
    assert rows[0]["recorded"] == {"files_changed": 30, "commands": 15, "failed": 3}
    few = [json.loads(x) for x in ar.render([_result(i) for i in range(12)], 11_000).splitlines()]
    assert all(r["recorded"]["more_files"] and r["recorded"]["more_commands"] for r in few)
    one = json.loads(ar.render([_result(1)], 11_000))
    assert len(one["recorded"]["files_changed"]) == 30       # room enough: nothing cut


def test_a_checked_value_is_whole_or_not_there():
    big = {"rows": ["x" * 50] * 100}
    text = ar.render([_result(1, result=big), _result(2, result={"n": 1})], 3000)
    a, b = (json.loads(x) for x in text.splitlines())
    assert 'action="read", id=1' in a["claimed"]["result"]
    assert b["claimed"]["result"] == {"n": 1}
