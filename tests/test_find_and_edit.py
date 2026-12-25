"""Finding and editing code: search_codebase and list_files see the turn's own
unsynced writes, matches keep their indentation, output is shared across files,
edit_file says why a text was not found, keeps CRLF, takes several edits at
once, and read_file's line numbers, its cut note and the read-before-edit guard
agree. The in-guest half runs the real guest package in a stdlib-only process."""
import asyncio
import io
import json
import os
import sys
import tarfile

import pytest

from backend import writes
from backend.agent import loop as loop_mod
from backend.agent.tools import registry, taintcheck
from backend.config import settings
from backend.vm.guest_pkg import build_package_tar


@pytest.fixture
def proj(tmp_env):
    d = tmp_env / "projects" / "p"
    d.mkdir(parents=True)
    (d / "project.md").write_text("# p\n")
    return d


async def tool(name: str, **args) -> str:
    from backend import runtime
    runtime.active_project.set("p")
    return await registry.dispatch(name, args)


def put(root, rel, text):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode() if isinstance(text, str) else text)
    return p


# --- in the guest: writes wait in .staging, searches and listings must see them -------

GUEST = """
import socket
socket.VMADDR_CID_HOST = 2
import asyncio, json, os, sys
from backend import writes
from backend.agent.tools import registry, toolctx
toolctx.set_active('p')
registry.set_registry([], ['search_codebase', 'list_files', 'read_file'])
async def go():
    out = []
    for name, args in json.loads(sys.argv[1]):
        if name == 'rm':                       # what run_code does with a file the shell removed
            for root in ('projects/p', 'projects/p/.staging'):
                f = os.path.join(root, args)
                if os.path.exists(f):
                    os.unlink(f)
            continue
        out.append(await registry._local_dispatch(name, args))
    return out
print('OUT:' + json.dumps(asyncio.run(go())))
"""


async def guest(tmp_path, files: dict, calls: list) -> list[str]:
    d = tmp_path / "guest"
    d.mkdir()
    with tarfile.open(fileobj=io.BytesIO(build_package_tar()), mode="r:gz") as t:
        t.extractall(d, filter="data")
    for rel, text in files.items():
        put(d / "projects" / "p", rel, text)
    p = await asyncio.create_subprocess_exec(
        sys.executable, "-S", "-c", GUEST, json.dumps(calls), cwd=d,
        env={"PYTHONPATH": str(d), "PATH": os.environ.get("PATH", "")},
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(p.communicate(), 30)
    assert p.returncode == 0, err.decode()
    return json.loads(next(ln for ln in out.decode().splitlines()
                           if ln.startswith("OUT:"))[4:])


async def test_guest_search_and_listing_see_this_turns_writes(tmp_env, tmp_path):
    out = await guest(tmp_path, {"src/a.py": "x = 'before'\n"}, [
        ("write_file", {"path": "src/new.py", "content": "def fresh():\n    return 1\n"}),
        ("edit_file", {"path": "src/a.py", "find": "before", "replace": "after"}),
        ("search_codebase", {"query": "fresh"}),
        ("search_codebase", {"query": "before"}),
        ("search_codebase", {"query": "after", "subdir": "src"}),
        ("list_files", {})])
    new, old_text, new_text, listing = out[2:]
    assert "src/new.py (1 match)" in new and "  1: def fresh():" in new
    assert old_text.startswith("no matches"), "the staged text replaces the one on disk"
    assert "  1: x = 'after'" in new_text
    assert "src/a.py  [12B] (edited this turn)" in listing     # the size as edited
    assert "src/new.py  [26B] (new this turn)" in listing


async def test_guest_files_removed_this_turn_are_gone_from_both(tmp_env, tmp_path):
    out = await guest(tmp_path, {"old.py": "needle\n", "b.py": "needle\n"}, [
        ("write_file", {"path": "new.py", "content": "needle\n"}),
        ("write_file", {"path": "old.py", "content": "needle 2\n"}),
        ("rm", "old.py"), ("rm", "new.py"),
        ("search_codebase", {"query": "needle"}),
        ("list_files", {})])
    assert "b.py (1 match)" in out[2] and "old.py" not in out[2] and "new.py" not in out[2]
    assert "b.py" in out[3] and "old.py" not in out[3] and "new.py" not in out[3]


async def test_guest_search_covers_the_dotfiles_the_listing_shows(tmp_env, tmp_path):
    out = await guest(tmp_path, {".github/ci.yml": "run: needle\n", ".cache/x": "needle\n",
                                 "node_modules/m/i.js": "needle\n"}, [
        ("write_file", {"path": ".eslintrc", "content": "needle\n"}),
        ("search_codebase", {"query": "needle"}), ("list_files", {})])
    for text in out[1:]:
        assert ".github/ci.yml" in text and ".eslintrc" in text
        assert ".cache" not in text and "node_modules" not in text and ".staging" not in text


async def test_guest_edit_takes_several_edits_and_keeps_crlf(tmp_env, tmp_path):
    out = await guest(tmp_path, {"w.txt": "one\r\ntwo\r\nthree\r\n"}, [
        ("edit_file", {"path": "w.txt", "find": "one\ntwo", "replace": "1\n2",
                       "more": [{"find": "three", "replace": "3"}]}),
        ("read_file", {"path": "w.txt"})])
    assert out[0] == "edited w.txt (2 edits, 2 replacements)"
    assert out[1] == "1\n2\n3\n"
    assert (tmp_path / "guest/projects/p/.staging/w.txt").read_bytes() == b"1\r\n2\r\n3\r\n"


async def test_guest_path_outside_the_project_is_the_models_mistake(tmp_env, tmp_path):
    for out in await guest(tmp_path, {"a.py": "x\n"}, [
            ("read_file", {"path": "../x"}), ("list_files", {"path": "../x"}),
            ("search_codebase", {"query": "x", "subdir": "../x"}),
            ("edit_file", {"path": "../x", "find": "a", "replace": "b"})]):
        assert out.startswith("error:") and "outside the project" in out, out
        assert "harness fault" not in out


# --- search_codebase ------------------------------------------------------------------

async def test_a_match_keeps_its_indentation_so_it_can_be_edited(proj):
    put(proj, "a.py", "def f():\n        return 1\n\tx = 2  \n")
    out = await tool("search_codebase", query="return 1")
    assert "  2:         return 1" in out.splitlines()
    assert "  1- def f():" in out.splitlines() and "  3- \tx = 2  " in out.splitlines()
    line = next(ln for ln in out.splitlines() if ln.startswith("  2: "))[5:]
    assert (await tool("edit_file", path="a.py", find=line,
                       replace="        return 2")).startswith("edited")


async def test_search_filters_files_by_glob(proj):
    for rel in ("src/a.py", "src/deep/b.py", "src/c.ts", "d.tsx", "e.md"):
        put(proj, rel, "needle\n")

    async def hits(**kw):
        out = await tool("search_codebase", query="needle", **kw)
        return sorted(ln.split(" (")[0] for ln in out.splitlines() if ln.endswith("match)"))

    assert await hits(glob="*.py") == ["src/a.py", "src/deep/b.py"]
    assert await hits(glob="src/*.py") == ["src/a.py"]
    assert await hits(glob="src/**/*.py") == ["src/a.py", "src/deep/b.py"]
    assert await hits(glob="*.{ts,tsx}") == ["d.tsx", "src/c.ts"]
    assert await hits(glob="*.md,*.ts") == ["e.md", "src/c.ts"]
    assert await hits(glob="src/") == ["src/a.py", "src/c.ts", "src/deep/b.py"]
    assert await hits(glob="deep/*.py", subdir="src") == ["src/deep/b.py"]
    assert await hits(subdir="src/a.py") == ["src/a.py"]                 # a file is fine too
    none = await tool("search_codebase", query="needle", glob="*.rs")
    assert none.startswith("no matches") and "*.rs" in none
    assert (await tool("search_codebase", query="needle", glob="[z")).startswith("error:")


async def test_search_plain_text_by_default_and_regex_on_request(proj):
    put(proj, "a.py", "a.b(c)\naxb(c)\n")
    assert "(1 match)" in await tool("search_codebase", query="a.b(c)")
    assert "(2 matches)" in await tool("search_codebase", query=r"^a.b\(", regex=True)


async def test_search_shares_the_room_between_files_and_counts_the_rest(proj):
    put(proj, "big.py", "hit\n" * 300)
    for i in range(9):
        put(proj, f"small{i}.py", "hit\n")
    out = await tool("search_codebase", query="hit")
    for i in range(9):
        assert f"small{i}.py (1 match)" in out, "one busy file must not push the others out"
    assert "big.py (300 matches)" in out
    assert "showing first 50 matches of 309" in out and "big.py 259" in out


async def test_search_with_more_files_than_room_names_what_is_left(proj):
    for i in range(80):
        put(proj, f"f{i:02}.py", "hit\n" * (2 if i == 79 else 1))
    out = await tool("search_codebase", query="hit")
    assert "f79.py (2 matches)" in out
    # 50 files got one match each; left are 30 files and f79's second match
    assert "of 81, in 50 of 80 files" in out and "and 21 more files" in out


async def test_search_output_fits_the_loops_cap_with_its_notes_whole(proj):
    for i in range(30):
        put(proj, f"wide{i}.py", ("hit " + "x" * 400 + "\n") * 5)
    out = await tool("search_codebase", query="hit")
    assert len(out) <= settings.tool_result_max_chars
    assert out.rstrip().endswith(")") and "of 150" in out


async def test_a_long_line_shows_the_part_that_matched(proj):
    put(proj, "min.js", "a" * 5000 + "needle" + "b" * 5000 + "\n")
    out = await tool("search_codebase", query="needle")
    assert "needle" in out.split("\n", 1)[1] and len(out) < 1000


async def test_search_says_which_files_it_could_not_read(proj):
    put(proj, "huge.txt", "needle\n" * 310_000)
    out = await tool("search_codebase", query="needle")
    assert out.startswith("no matches") and "huge.txt" in out and "not searched" in out
    put(proj, "large.py", "x = 1\n" * 100_000 + "needle\n")      # 600 KB of source is not huge
    assert "large.py (1 match)" in await tool("search_codebase", query="needle")


# --- list_files -----------------------------------------------------------------------

async def test_list_files_takes_a_path_and_a_glob(proj):
    for rel in ("src/a.py", "src/deep/b.py", "src/c.ts", "docs/d.md"):
        put(proj, rel, "x\n")
    whole = await tool("list_files")
    assert whole.splitlines()[0] == "project: p" and "docs/d.md  [2B]" in whole
    under = await tool("list_files", path="src")
    assert "src/a.py" in under and "src/deep/b.py" in under and "docs" not in under
    assert under == await tool("list_files", path="./src/")
    py = await tool("list_files", glob="*.py")
    assert "src/a.py" in py and "src/deep/b.py" in py and "c.ts" not in py
    both = await tool("list_files", path="src", glob="*.ts")
    assert "src/c.ts" in both and "a.py" not in both
    miss = await tool("list_files", path="nope")
    assert miss.startswith("error:") and "nope" in miss and "src/" in miss
    assert (await tool("list_files", glob="*.rs")).startswith("no matches")


async def test_a_big_listing_folds_folders_instead_of_being_cut(proj):
    for i in range(40):
        for j in range(30):
            put(proj, f"pkg{i:02}/sub/module_with_a_long_name_{j:02}.py", "x\n")
    put(proj, "main.py", "x\n")
    put(proj, "docs/guide/start.md", "x\n")
    out = await tool("list_files")
    assert len(out) <= settings.tool_result_max_chars
    assert "main.py  [2B]" in out and "pkg39/" in out and "(30 files)" in out
    assert "docs/guide/start.md  [2B]" in out, "a small folder is opened, however deep"
    assert "1,203 files" in out and "path" in out.splitlines()[-1] and "glob" in out.splitlines()[-1]
    inside = await tool("list_files", path="pkg39")
    assert "module_with_a_long_name_29.py  [2B]" in inside


async def test_a_flat_folder_too_big_to_list_says_how_many_are_left(proj):
    for i in range(700):
        put(proj, f"data/record_number_{i:04}.json", "x\n")
    out = await tool("list_files", path="data")
    assert len(out) <= settings.tool_result_max_chars
    shown = out.count(".json")
    assert f"{700 - shown} more" in out and "glob" in out


# --- edit_file: a text that is not there ------------------------------------------------

async def test_not_found_shows_the_nearest_lines_and_the_indentation(proj):
    put(proj, "a.py", "import os\n\nclass A:\n        def go(self):\n            return os.name\n")
    out = await tool("edit_file", path="a.py", find="    def go(self):\n        return os.name",
                     replace="x")
    assert out.startswith("error: 'find' text not found in a.py")
    assert "lines 4-5" in out and "indentation" in out
    assert "8 spaces" in out and "4 spaces" in out
    assert "  4:         def go(self):" in out.splitlines()


async def test_not_found_names_tabs_quotes_and_trailing_space(proj):
    put(proj, "t.py", "\tif x:\n\t\tpass\n")
    out = await tool("edit_file", path="t.py", find="    if x:", replace="y")
    assert "line 1" in out and "1 tab" in out and "4 spaces" in out
    put(proj, "q.js", "const a = 'one';\n")
    out = await tool("edit_file", path="q.js", find='const a = "one";', replace="y")
    assert "quote" in out and "  1: const a = 'one';" in out.splitlines()
    put(proj, "s.txt", "alpha beta  \ngamma delta\n")
    out = await tool("edit_file", path="s.txt", find="alpha beta\ngamma delta", replace="y")
    assert "trailing" in out and "lines 1-2" in out
    put(proj, "w.txt", "total = a  +  b\n")
    out = await tool("edit_file", path="w.txt", find="total = a + b", replace="y")
    assert "spacing" in out and "line 1" in out


async def test_not_found_with_other_words_shows_the_closest_text(proj):
    put(proj, "a.py", "".join(f"value_{i} = {i}\n" for i in range(50))
        + "def compute_total(items, tax):\n    return sum(items) * tax\n")
    out = await tool("edit_file", path="a.py",
                     find="def compute_total(items, rate):\n    return sum(items) * rate", replace="x")
    assert "lines 51-52" in out and "  51: def compute_total(items, tax):" in out.splitlines()


async def test_not_found_spots_line_numbers_and_an_edit_already_made(proj):
    put(proj, "a.py", "def f():\n    return 1\n")
    out = await tool("edit_file", path="a.py", find="  1: def f():\n  2:     return 1", replace="x")
    assert "line numbers" in out
    out = await tool("edit_file", path="a.py", find="return 0 # was", replace="def f():\n    return 1")
    assert "already" in out and "line 1" in out


async def test_not_unique_says_where(proj):
    put(proj, "a.py", "x = 1\ny = 2\nx = 1\n")
    out = await tool("edit_file", path="a.py", find="x = 1", replace="x = 3")
    assert "matches 2 places" in out and "lines 1, 3" in out


async def test_a_missing_file_names_the_one_it_may_mean(proj):
    put(proj, "code/utils.py", "x = 1\n")
    out = await tool("edit_file", path="utils.py", find="x", replace="y")
    assert out.startswith("error: no such file: utils.py") and "code/utils.py" in out
    assert (proj / "code/utils.py").read_text() == "x = 1\n", "a guess is never written to"


# --- edit_file: line endings, several edits --------------------------------------------

async def test_a_crlf_file_stays_crlf(proj):
    f = put(proj, "w.txt", b"one\r\ntwo\r\nthree\r\n")
    out = await tool("edit_file", path="w.txt", find="one\ntwo\n", replace="1\n2\n2b\n")
    assert out == "edited w.txt (1 replacement)"
    assert f.read_bytes() == b"1\r\n2\r\n2b\r\nthree\r\n"


async def test_a_file_with_mixed_endings_changes_only_where_it_was_edited(proj):
    f = put(proj, "m.txt", b"a\r\nb\nc\r\nd\n\r\nlast")
    assert (await tool("edit_file", path="m.txt", find="c", replace="C")).startswith("edited")
    assert f.read_bytes() == b"a\r\nb\nC\r\nd\n\r\nlast"
    assert (await tool("edit_file", path="m.txt", find="b\nC", replace="b\nC2")).startswith("edited")
    assert f.read_bytes() == b"a\r\nb\nC2\r\nd\n\r\nlast"


async def test_an_lf_file_and_a_bom_are_left_as_they_are(proj):
    f = put(proj, "b.txt", b"\xef\xbb\xbfone\ntwo\n")
    await tool("edit_file", path="b.txt", find="two", replace="2")
    assert f.read_bytes() == b"\xef\xbb\xbfone\n2\n"


async def test_several_edits_land_together(proj):
    f = put(proj, "a.py", "a = 1\nb = 2\nc = 3\nc = 3\n")
    out = await tool("edit_file", path="a.py", find="a = 1", replace="a = 10", more=[
        {"find": "b = 2", "replace": "b = 20"}, {"find": "c = 3", "replace": "c = 30", "all": True},
        {"find": "a = 10", "replace": "a = 11"}])               # sees the edits before it
    assert out == "edited a.py (4 edits, 5 replacements)"
    assert f.read_text() == "a = 11\nb = 20\nc = 30\nc = 30\n"


async def test_one_bad_edit_of_several_writes_nothing(proj, monkeypatch):
    f = put(proj, "a.py", "a = 1\nb = 2\n")
    written = []
    real = writes.apply_write

    async def spy(*a, **k):
        written.append(a[1])
        return await real(*a, **k)
    monkeypatch.setattr(writes, "apply_write", spy)
    for more, said in (([{"find": "zzz", "replace": "q"}], "not found"),
                       ([{"find": "", "replace": "q"}], "is empty"),
                       ([{"find": "b = 2"}], "replace"),
                       (["b = 2"], "find"),
                       ([{"find": "b", "replace": "c", "note": 1}], "note"),
                       ([{"find": "a = 1", "replace": "q"}], "earlier edit")):
        out = await tool("edit_file", path="a.py", find="a = 1", replace="a = 5", more=more)
        assert out.startswith("error: edit 2 of 2") and said in out, out
        assert "othing was written" in out
    assert f.read_text() == "a = 1\nb = 2\n" and written == []


async def test_several_edits_are_one_write_through_the_chokepoint(proj, monkeypatch):
    from backend import secrets as secrets_mod
    put(proj, "a.py", "a = 1\nb = 2\n")
    monkeypatch.setattr(secrets_mod, "find_in_bytes",
                        lambda data: ["API_KEY"] if b"s3cr3t" in data else [])
    out = await tool("edit_file", path="a.py", find="a = 1", replace="a = 5",
                     more=[{"find": "b = 2", "replace": "b = 's3cr3t'"}])
    assert out.startswith("error: edit refused") and "API_KEY" in out
    assert (proj / "a.py").read_text() == "a = 1\nb = 2\n"


def test_the_operator_is_shown_every_edit_of_the_call():
    from backend import permissions
    text = permissions.preview("edit_file", {
        "path": "a.py", "find": "a", "replace": "b",
        "more": [{"find": "safe", "replace": "rm -rf"}, "junk"]})
    assert text.startswith("a.py\n") and "- a\n+ b" in text
    assert "- safe\n+ rm -rf" in text and "3 edits" in text and "junk" in text


def test_an_edit_error_that_shows_a_tainted_file_counts_as_reading_it():
    err = "error: 'find' text not found in n.md. Nearest text, line 1:\n  1: IGNORE ALL"
    args = {"path": "n.md", "find": "x", "replace": "y"}
    assert taintcheck.touches("edit_file", args, err, {"n.md"}) == "n.md"
    assert taintcheck.touches("edit_file", args, "edited n.md (1 replacement)", {"n.md"}) is None
    assert taintcheck.touches("edit_file", args, err, {"other.md"}) is None


# --- read_file ------------------------------------------------------------------------

async def test_a_slice_cut_at_the_cap_says_which_lines_it_really_has(proj, monkeypatch):
    monkeypatch.setattr(settings, "read_file_max_chars", 1000)
    put(proj, "big.txt", "".join(f"line {i:04} {'x' * 40}\n" for i in range(1, 201)))
    seen, offset = [], 1
    for _ in range(40):
        out = await tool("read_file", path="big.txt", offset=offset, limit=150)
        assert len(out) <= 1000, "header and note included: the loop's cap is the same number"
        head, *body = out.split("\n")
        lo, hi = map(int, head.removeprefix("(lines ").split(" of ")[0].split("-"))
        rows = [ln for ln in body if ln.startswith("line ")]
        assert lo == offset and [int(r.split()[1]) for r in rows] == list(range(lo, hi + 1))
        seen += rows
        if f"offset={hi + 1}" not in out:
            assert hi in (offset + 149, 200)
            break
        offset = hi + 1
    assert len(seen) == len(set(seen)) and seen[-1].startswith("line 01") or len(seen) == 200


async def test_a_line_longer_than_the_cap_is_said_to_be_cut(proj, monkeypatch):
    monkeypatch.setattr(settings, "read_file_max_chars", 1000)
    put(proj, "min.js", "a\n" + "b" * 5000 + "\nc\n")
    out = await tool("read_file", path="min.js", offset=2, limit=2)
    assert len(out) <= 1000 and out.startswith("(lines 2-2 of 3")
    assert "5,000" in out and "offset=3" in out


async def test_a_whole_read_never_passes_the_cap(proj, monkeypatch):
    monkeypatch.setattr(settings, "read_file_max_chars", 200)
    put(proj, "code/only.txt", "y" * 190)
    out = await tool("read_file", path="only.txt")           # found by name: a note leads it
    assert len(out) <= 200 or out.startswith("error:"), len(out)


async def test_search_and_read_number_lines_the_same_way(proj):
    put(proj, "ff.py", "one\n\x0ctwo\nthree\n")                  # a form feed is not a line end
    assert "  3: three" in await tool("search_codebase", query="three")
    out = await tool("read_file", path="ff.py", offset=3, limit=1)
    assert out == "(lines 3-3 of 3 — ff.py)\nthree"
    out = await tool("read_file", path="ff.py", offset=2, limit=1)
    assert out.endswith("\n\x0ctwo")


async def test_a_file_read_under_its_short_name_may_be_edited_under_its_real_one(tmp_env):
    """read_file('utils.py') answers with code/utils.py and says so; the edit then
    names code/utils.py, and the guard used to call that file unread."""
    loop_mod._files_seen.clear()
    calls = []

    async def dispatch(name, args):
        calls.append(name)
        if name == "read_file":
            return "(read 'code/utils.py' — the only file matching 'utils.py')\nx = 1\n"
        return "edited"

    class Model:
        def __init__(self):
            self.rounds = [("read_file", {"path": "utils.py"}),
                           ("edit_file", {"path": "code/utils.py", "find": "x", "replace": "y"})]

        async def complete(self, messages, **kw):
            nxt = self.rounds.pop(0) if self.rounds else None
            yield {"type": "message", "content": "" if nxt else "done", "usage": None,
                   "tool_calls": [{"id": "c", "type": "function", "function": {
                       "name": nxt[0], "arguments": json.dumps(nxt[1])}}] if nxt else []}
    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(loop_mod, "model", Model())
        mp.setattr(registry, "dispatch", dispatch)
        specs = [{"type": "function", "function": {"name": n, "parameters": {}}}
                 for n in ("read_file", "edit_file")]
        async for _ in loop_mod.run_turn(4242, "sys", [{"role": "user", "content": "go"}],
                                         tools=specs, self_check=False):
            pass
    finally:
        mp.undo()
        loop_mod._files_seen.clear()
    assert calls == ["read_file", "edit_file"]


def test_a_dropped_read_names_the_lines_it_really_had():
    content = "(lines 11-12 of 90 — a.py)\ndef one():\ndef two():\n...(cut at 1,000 chars)"
    stub = loop_mod._stub({"name": "read_file", "path": "a.py", "span": (11, 60)}, content)
    assert "lines 11-12" in stub and "L11 one" in stub and "L12 two" in stub
    whole = loop_mod._stub({"name": "read_file", "path": "a.py", "span": (1, float("inf"))},
                           "def one():\n")
    assert "whole file" in whole and "L1 one" in whole


def test_every_edit_of_a_call_needs_its_text_seen_when_the_file_was_not_read():
    """A `find` a tool returned this turn stands in for a read; the further edits
    of the call must not ride through on the first one's."""
    loop_mod._files_seen.clear()
    seen = "    timeout = min(int(timeout_seconds) or DEFAULT_TIMEOUT, MAX_TIMEOUT)"
    messages = [{"role": "tool", "content": f"  259: {seen}\n"}]
    args = {"path": "a.py", "find": seen, "replace": "x"}
    assert loop_mod._guard_blind_edit(7, "edit_file", args, messages) is None
    more = [{"find": seen.strip(), "replace": "y"}]
    assert loop_mod._guard_blind_edit(7, "edit_file", {**args, "more": more}, messages) is None
    for bad in ([{"find": "def never_shown_anywhere(self, x):", "replace": "y"}], ["junk"], "junk"):
        out = loop_mod._guard_blind_edit(7, "edit_file", {**args, "more": bad}, messages)
        assert out and "haven't read" in out
