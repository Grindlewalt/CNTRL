"""What keeps a long turn alive and honest: results cut with their end kept and a way
to the rest, failures counted by round, calls that may be repeated, a command that
keeps failing the same way, blank answers, unchecked edits, the rules pass on the
chat's own model, and a full context. No DB, no network: the model and the registry
are scripted stand-ins."""
import json

import pytest

from backend.agent import loop as loop_mod
from backend.agent.tools import registry
from backend.config import settings


def tool(name, *params):
    return {"type": "function", "function": {
        "name": name, "parameters": {"type": "object",
                                     "properties": {p: {"type": "string"} for p in params}}}}


def msg(content="", calls=None, **extra):
    return {"type": "message", "content": content, "usage": None, "tool_calls": [
        {"id": f"c{j}", "type": "function",
         "function": {"name": n, "arguments": json.dumps(a)}}
        for j, (n, a) in enumerate(calls or [])], **extra}


class Model:
    """Each reply is a list of calls, a text, an exception to raise, or a list of
    events. The last one repeats. Snapshots what every call was shown."""
    def __init__(self, *replies):
        self.replies, self.n = list(replies), 0
        self.seen, self.tools, self.kw = [], [], []

    async def complete(self, messages, tools=None, **kw):
        self.seen.append([dict(m) for m in messages])
        self.tools.append([t["function"]["name"] for t in (tools or [])])
        self.kw.append(kw)
        r = self.replies[min(self.n, len(self.replies) - 1)]
        self.n += 1
        if isinstance(r, Exception):
            raise r
        if isinstance(r, str):
            yield msg(r)
        elif isinstance(r, dict):
            yield r
        else:
            yield msg("", r)

    def last(self, k=-1, role=None):
        """The text of the last message (of `role`) call k was shown."""
        return next(m["content"] for m in reversed(self.seen[k])
                    if role is None or m["role"] == role)


async def run(monkeypatch, model, dispatch, tools=(), read_only=(), max_iterations=None,
              history=None, **kw):
    monkeypatch.setattr(loop_mod, "model", model)
    monkeypatch.setattr(registry, "dispatch", dispatch)
    monkeypatch.setattr(registry, "read_only_names", lambda: frozenset(read_only))
    loop_mod._files_seen.clear()
    return [ev async for ev in loop_mod.run_turn(
        1, "system", history or [{"role": "user", "content": "go"}], tools=list(tools),
        max_iterations=max_iterations, **{"self_check": False, **kw})]


def answers(result):
    async def dispatch(name, args):
        return result(name, args) if callable(result) else result
    return dispatch


# --- result caps ----------------------------------------------------------------

async def test_a_whole_read_reaches_the_model_up_to_read_files_own_cap(monkeypatch):
    text = "".join(f"line {i}\n" for i in range(5_000))[:45_000]
    m = Model([("read_file", {"path": "a.py"})], "done")
    await run(monkeypatch, m, answers(text), [tool("read_file", "path", "offset", "limit")],
              read_only=("read_file",))
    assert m.last(1, "tool") == text


async def test_a_long_result_keeps_its_head_and_its_tail(monkeypatch):
    text = "FIRST" + "x" * 40_000 + "LAST"
    m = Model([("git_diff", {})], "done")
    await run(monkeypatch, m, answers(text), [tool("git_diff", "path")], read_only=("git_diff",))
    got = m.last(1, "tool")
    assert got.startswith("FIRST") and got.endswith("LAST")
    assert len(got) <= settings.tool_result_max_chars + 400
    assert "truncated: 40,009 chars total" in got and "path" in got


async def test_run_code_never_loses_the_end_of_stderr_or_its_notes(monkeypatch):
    """What the handler returns at most: two capped streams, then its notes. The old
    head-only 12k cut dropped exactly the notes."""
    result = ("exit None · 60.00s · KILLED after 60s timeout\n--- stdout ---\n" + "o" * 6_100
              + "\n--- stderr ---\n" + "e" * 6_100 + "\nValueError: the real error\n"
              "[timed out: this call's limit is 60s]\n[network blocked: pypi.org]")
    m = Model([("run_code", {"command": "make"})], "done")
    await run(monkeypatch, m, answers(result), [tool("run_code", "command")])
    got = m.last(1, "tool")
    for part in ("KILLED after 60s", "ValueError: the real error", "timed out", "pypi.org"):
        assert part in got
    m = Model([("run_code", {"command": "make"})], "done")
    await run(monkeypatch, m, answers("exit 1 · 1s\n" + "o" * 90_000 + result[-150:]),
              [tool("run_code", "command")])
    got = m.last(1, "tool")
    assert got.startswith("exit 1") and "ValueError: the real error" in got
    assert "/tmp/out.txt" in got                 # how to get the middle


@pytest.mark.parametrize("spec,wants,never", [
    (tool("read_file", "path", "offset", "limit"), "offset and limit", None),
    (tool("search_codebase", "query", "subdir"), "query or subdir", "offset"),
    (tool("list_files"), "run_code", "offset"),
    (tool("service_logs", "name", "lines"), "fewer lines", "offset"),
    (tool("mystery"), "no way to page", "Call mystery again"),
])
def test_the_truncation_note_names_only_what_the_tool_can_do(spec, wants, never):
    name = spec["function"]["name"]
    out = loop_mod._cap_result(name, "y" * 200_000, spec, {"run_code", name})
    assert wants in out
    assert never is None or never not in out


# --- failure streaks count rounds ------------------------------------------------

async def test_parallel_empty_searches_are_one_failed_round(monkeypatch):
    first = [("search_codebase", {"query": f"q{i}"}) for i in range(8)]
    m = Model(first, "nothing there")
    events = await run(monkeypatch, m, answers("no matches for that"),
                       [tool("search_codebase", "query")], read_only=("search_codebase",))
    assert m.tools[1] == ["search_codebase"]           # still offered
    assert events[-1]["content"] == "nothing there"


async def test_one_hit_in_a_round_is_not_a_dead_end(monkeypatch):
    def result(name, args):
        return "found it" if args["q"].endswith("0") else "no matches"
    rounds = [[("probe", {"q": f"{r}-{i}"}) for i in range(3)] for r in range(12)]
    m = Model(*rounds, "done")
    await run(monkeypatch, m, answers(result), [tool("probe", "q")], max_iterations=20)
    assert all(t == ["probe"] for t in m.tools[:13])


async def test_the_model_is_warned_before_its_tools_go(monkeypatch):
    monkeypatch.setattr(settings, "dead_end_error_streak", 3)
    monkeypatch.setattr(settings, "dead_end_force_answer", 3)     # a config that skips the warning
    m = Model(*[[("probe", {"q": str(i)})] for i in range(3)], "gave up")
    await run(monkeypatch, m, answers("error: no"), [tool("probe", "q")], max_iterations=20)
    assert m.tools[2] == ["probe"] and m.tools[3] == []
    assert "withdrawn" in m.last(2, "tool") and "disabled" not in m.last(2, "tool")


# --- duplicate calls --------------------------------------------------------------

async def test_a_failed_read_may_be_repeated(monkeypatch):
    got = iter(["error: timed out after 15 s", "the page"])
    m = Model([("web_read", {"url": "u"})], [("web_read", {"url": "u"})],
              [("web_read", {"url": "u"})], "done")
    ran = []

    def result(name, args):
        ran.append(name)
        return next(got)
    events = await run(monkeypatch, m, answers(result), [tool("web_read", "url")],
                       read_only=("web_read",))
    results = [e["result"] for e in events if e["type"] == "tool_result"]
    assert results[1] == "the page"
    assert results[2].startswith("duplicate call:") and len(ran) == 2    # it worked: once is enough


@pytest.mark.parametrize("name", ["service_logs", "service_status", "plan_status", "git_status"])
async def test_a_live_answer_may_be_asked_for_again(monkeypatch, name):
    n = iter(range(9))
    m = Model([(name, {})], [(name, {})], "done")
    events = await run(monkeypatch, m, answers(lambda *_: f"state {next(n)}"), [tool(name)],
                       read_only=(name,))
    assert [e["result"] for e in events if e["type"] == "tool_result"] == ["state 0", "state 1"]


async def test_no_matches_is_an_answer_not_a_failure(monkeypatch):
    m = Model([("search_codebase", {"query": "q"})], [("search_codebase", {"query": "q"})], "done")
    events = await run(monkeypatch, m, answers("no matches for 'q'"),
                       [tool("search_codebase", "query")], read_only=("search_codebase",))
    assert [e["result"][:9] for e in events if e["type"] == "tool_result"] == [
        "no matche", "duplicate"]


# --- the same command failing the same way ------------------------------------------

def fails(name, args):
    if name != "run_code":
        return "edited"
    fails.n += 1
    return f"exit 1 · {fails.n}.42s\n--- stderr ---\nAssertionError: 2 != 3"


async def test_the_same_failing_command_is_pointed_out_and_ends(monkeypatch):
    fails.n = 0
    m = Model([("run_code", {"command": "pytest"})])
    m.replies.append(m.replies[0])
    events = await run(monkeypatch, m, answers(fails), [tool("run_code", "command")],
                       max_iterations=40)
    notes = [s[-1]["content"] for s in m.seen[1:]]
    assert "failed the same way" not in notes[1]
    assert "3 times" in notes[2] and "failed the same way" in notes[2]
    assert next(e for e in events if e["type"] == "turn_stats")["rounds"] < 20


async def test_an_edit_test_cycle_keeps_its_tools(monkeypatch):
    fails.n = 0
    rounds = []
    for i in range(15):
        rounds += [[("write_file", {"path": "a.py", "content": str(i)})],
                   [("run_code", {"command": "pytest"})]]
    m = Model(*rounds, "still red")
    await run(monkeypatch, m, answers(fails),
              [tool("run_code", "command"), tool("write_file", "path", "content")],
              max_iterations=40)
    assert len(m.seen) == 31 and all(m.tools)
    assert "failed the same way 5 times" in m.last(10, "tool")
    assert "changes" in m.last(10, "tool")


async def test_other_work_between_two_failures_is_not_a_dead_end(monkeypatch):
    """The same check failing while other commands run (a server coming up, a build)
    is told to the model, but only bare repeats count towards losing the tools."""
    def result(name, args):
        return "exit 1 · 0.1s\nrefused" if args["command"] == "curl x" else "exit 0 · 1s"
    rounds = [[("run_code", {"command": "curl x"})], [("run_code", {"command": "make"})]] * 12
    m = Model(*rounds, "never came up")
    await run(monkeypatch, m, answers(result), [tool("run_code", "command")], max_iterations=40)
    assert m.n == 25 and all(m.tools)
    assert "failed the same way" in m.last(5, "tool")
    assert "editing" not in m.last(5, "tool")            # nothing was edited


async def test_a_new_error_starts_the_count_again(monkeypatch):
    errors = iter(["a", "a", "b", "b", "a"])
    m = Model(*[[("run_code", {"command": "pytest"})]] * 5, "done")
    await run(monkeypatch, m, answers(lambda *_: f"exit 1 · 1s\n{next(errors)}"),
              [tool("run_code", "command")])
    assert not any("failed the same way" in str(x["content"]) for x in m.seen[-1])


# --- blank answers ------------------------------------------------------------------

async def test_a_blank_answer_is_asked_for_once_more(monkeypatch):
    m = Model([("probe", {})], "  ", "here it is")
    events = await run(monkeypatch, m, answers("ok"), [tool("probe")])
    assert events[-1]["content"] == "here it is" and m.n == 3
    assert "empty" in m.last(2) and m.seen[2][-1]["role"] == "user"
    assert not any(x["role"] == "assistant" and not x["content"] and not x.get("tool_calls")
                   for x in m.seen[2])


async def test_two_blank_answers_end_with_an_honest_message(monkeypatch):
    m = Model("")
    events = await run(monkeypatch, m, answers("ok"), [tool("probe")])
    assert m.n == 2 and "empty reply" in events[-1]["content"]


async def test_a_blank_reply_after_the_plan_report_is_the_end(monkeypatch):
    m = Model([("plan_report", {"status": "done"})], "")
    events = await run(monkeypatch, m, answers("recorded"), [tool("plan_report", "status")])
    assert m.n == 2 and "plan report" in events[-1]["content"]


@pytest.mark.parametrize("replies,calls", [
    (("",), 2), (([("plan_report", {"status": "done"})], ""), 2)])
async def test_the_harness_own_words_get_no_rules_pass(monkeypatch, replies, calls):
    monkeypatch.setattr(loop_mod, "standing_rules_tail", lambda: "no em dashes")
    m = Model(*replies)
    await run(monkeypatch, m, answers("recorded"), [tool("plan_report", "status")],
              self_check=True)
    assert m.n == calls


# --- edited, never run --------------------------------------------------------------

EDIT = [("write_file", {"path": "src/a.py", "content": "x"})]
RUN = [("run_code", {"command": "pytest"})]
CODER = [tool("write_file", "path", "content"), tool("run_code", "command")]


async def test_an_unchecked_edit_gets_one_nudge(monkeypatch):
    m = Model(EDIT, "done", RUN, "done, tests pass")
    events = await run(monkeypatch, m, answers("exit 0"), CODER)
    assert "src/a.py" in m.last(2) and "run_code" in m.last(2)
    assert events[-1]["content"] == "done, tests pass"
    assert any(e["type"] == "retry" and e["kind"] == "check" for e in events)   # the draft is void
    m = Model(EDIT, "done", "cannot be run here", "never asked")
    events = await run(monkeypatch, m, answers("ok"), CODER)
    assert events[-1]["content"] == "cannot be run here" and m.n == 3


async def test_a_changed_page_is_checked_in_a_browser(monkeypatch):
    m = Model([("write_file", {"path": "i.html", "content": "x"})], "done")
    await run(monkeypatch, m, answers("ok"), [*CODER, tool("headless_browser", "url")])
    assert "with headless_browser" in m.last(2)


@pytest.mark.parametrize("why,replies,tools,kw", [
    ("its service was looked at", (EDIT, [("service_logs", {})], "done"),
     [*CODER, tool("service_logs")], {}),
    ("it was tried on the desktop", (EDIT, [("desk_screenshot", {})], "done"),
     [*CODER, tool("desk_screenshot")], {}),
    ("it was run", (EDIT, RUN, "done"), CODER, {}),
    ("nothing to run it with", (EDIT, "done"), CODER[:1], {}),
    ("not code", ([("write_file", {"path": "notes.md", "content": "x"})], "done"), CODER, {}),
    ("no browser", ([("write_file", {"path": "i.html", "content": "x"})], "done"), CODER, {}),
    ("the last rounds", (EDIT, "done"), CODER, {"max_iterations": 4}),
    ("spoken already", (EDIT, "done"), CODER, {"rewrite_rules": False}),
])
async def test_no_nudge_when(monkeypatch, why, replies, tools, kw):
    m = Model(*replies)
    events = await run(monkeypatch, m, answers("ok"), tools, **kw)
    assert m.n == len(replies) and events[-1]["content"] == "done", why


# --- the rules pass -------------------------------------------------------------------

async def test_the_rules_pass_runs_on_the_chats_model(monkeypatch):
    monkeypatch.setattr(loop_mod, "standing_rules_tail", lambda: "no em dashes")
    m = Model("an answer", "a fixed answer")
    events = await run(monkeypatch, m, answers("ok"), [tool("probe")], self_check=True,
                       model_name="anthropic/claude-x", base_url="http://b")
    assert events[-1]["content"] == "a fixed answer"
    assert m.kw[1]["model_name"] == "anthropic/claude-x" and m.kw[1]["base_url"] == "http://b"


async def test_the_rules_pass_does_not_wait_minutes_for_a_busy_provider(monkeypatch):
    class Busy:
        async def complete(self, messages, **kw):
            yield {"type": "retry", "kind": "busy", "wait_s": 60}
            raise AssertionError("waited")
    monkeypatch.setattr(loop_mod, "model", Busy())
    assert await loop_mod._enforce_rules("the answer", "rules") == "the answer"


# --- a full context -------------------------------------------------------------------

FULL = RuntimeError("ModelError: model API 400: This model's maximum context length is "
                    "131072 tokens. However, you requested 140000 tokens")


def size(messages):
    return sum(len(str(m.get("content") or "")) + sum(
        len(c["function"]["arguments"]) for c in m.get("tool_calls") or ()) for m in messages)


async def test_a_full_context_is_shrunk_and_the_round_goes_on(monkeypatch):
    reads = [[("read_file", {"path": f"f{i}.py"})] for i in range(4)]
    m = Model(*reads, FULL, "done")
    events = await run(monkeypatch, m, answers("z" * 30_000),
                       [tool("read_file", "path", "offset", "limit")], read_only=("read_file",))
    assert events[-1]["content"] == "done"
    assert size(m.seen[5]) < size(m.seen[4]) * 0.6
    assert m.seen[5][-1]["content"] == "z" * 30_000             # the newest read is whole
    assert any(e["type"] == "retry" and e["kind"] == "context" for e in events)
    assert next(e for e in events if e["type"] == "turn_stats")["evictions"] >= 2


async def test_commands_and_written_files_shrink_too(monkeypatch):
    """run_code results and write_file arguments are never evicted: on their own they
    fill a 200k window."""
    rounds = [[("run_code", {"command": f"make {i}"})] for i in range(5)]
    rounds += [[("write_file", {"path": f"f{i}.py", "content": "w" * 20_000})] for i in range(5)]
    m = Model(*rounds, FULL, "done", "done")
    await run(monkeypatch, m, answers("exit 0 · 1s\n" + "z" * 12_000 + "\nTHE END"), CODER)
    assert size(m.seen[11]) < size(m.seen[10]) * 0.6
    for x in m.seen[11]:
        for c in x.get("tool_calls") or ():
            json.loads(c["function"]["arguments"])               # still valid JSON
    assert any("THE END" in str(x["content"]) for x in m.seen[11])


async def test_a_long_history_gives_way_before_the_work_in_hand(monkeypatch):
    history = [{"role": r, "content": f"{r} {i} " + "h" * 10_000}
               for i in range(10) for r in ("user", "assistant")]
    history.append({"role": "user", "content": "the task"})
    m = Model([("read_file", {"path": "a.py"})], FULL, [("read_file", {"path": "b.py"})], "done")
    events = await run(monkeypatch, m, answers("the file"),
                       [tool("read_file", "path", "offset", "limit")], read_only=("read_file",),
                       history=history)
    assert events[-1]["content"] == "done"
    shown = m.seen[2]
    assert size(shown) < size(m.seen[1]) * 0.6
    assert shown[0]["role"] == "system" and shown[1]["role"] == "user"
    assert "dropped" in shown[1]["content"]
    assert any(x["content"] == "the task" for x in shown)
    # every tool result still follows its call, and later bookkeeping still lines up
    assert [x["role"] for x in m.seen[3][-4:]] == ["assistant", "tool", "assistant", "tool"]


async def test_ten_files_read_at_once_share_the_room_and_can_be_read_again(monkeypatch):
    ten = [("read_file", {"path": f"f{i}.py"}) for i in range(10)]
    m = Model(ten, FULL, ten[:1], "done")
    events = await run(monkeypatch, m, answers("z" * 40_000),
                       [tool("read_file", "path", "offset", "limit")], read_only=("read_file",))
    assert events[-1]["content"] == "done"
    assert size(m.seen[2]) < size(m.seen[1]) * 0.6
    assert "Call read_file again" in m.seen[2][-1]["content"]
    assert m.seen[3][-1]["content"] == "z" * 40_000             # not "duplicate call"


async def test_a_context_that_cannot_shrink_is_the_error_it_was(monkeypatch):
    m = Model(FULL)
    with pytest.raises(RuntimeError, match="maximum context length"):
        await run(monkeypatch, m, answers("ok"), [tool("probe")])
    assert m.n == 1
    big = [{"role": "user", "content": "a" * 50_000}, {"role": "assistant", "content": "b"},
           {"role": "user", "content": "go"}]
    m = Model(FULL)                                             # full again after shrinking
    with pytest.raises(RuntimeError, match="maximum context length"):
        await run(monkeypatch, m, answers("ok"), [tool("probe")], history=big)
    assert m.n == 2


@pytest.mark.parametrize("text,full", [
    ("model API 400: {'error': {'code': 'context_length_exceeded'}}", True),
    ("anthropic API 400: prompt is too long: 208310 tokens > 200000 maximum", True),
    ("anthropic API 400: input length and `max_tokens` exceed context limit: 1 + 2 > 3", True),
    ("gemini API 400: The input token count (1200000) exceeds the maximum number of tokens "
     "allowed (1048576).", True),
    ("model API 400: the request exceeds the available context size", True),
    ("anthropic API 400: prompt is too long: 429312 tokens > 200000 maximum", True),
    ("model API 429: rate limit: too many tokens per minute", False),
    ("model API 429: your organization's context window tokens are used up", False),
    ("model API 400: max_tokens is too large", False),
])
def test_what_counts_as_a_full_context(text, full):
    assert loop_mod._context_full(Exception(text)) is full


# --- the time a wait takes is not the reply's ------------------------------------------

async def test_waiting_does_not_count_as_generation_time(monkeypatch):
    class Waited(Model):
        async def complete(self, messages, tools=None, **kw):
            clock["t"] += 100
            yield {"type": "retry", "kind": "busy", "wait_s": 100}
            clock["t"] += 102
            yield {**msg("hi"), "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
    clock = {"t": 0.0}
    monkeypatch.setattr(loop_mod.time, "monotonic", lambda: clock["t"])
    events = await run(monkeypatch, Waited("x"), answers("ok"), [tool("probe")])
    assert next(e for e in events if e["type"] == "usage")["ms"] <= 3_000


# --- the note under a delegated result ----------------------------------------------------------

async def test_a_delegated_result_is_built_on_and_spot_checked(monkeypatch):
    m = Model([("research", {"q": "x"})], "done")
    await run(monkeypatch, m, answers("X is 42."), [tool("research", "q")])
    assert m.last(1, "tool") == (
        "X is 42.\n\n[system note: this is a delegated result. Build on it rather than redoing "
        "it: don't re-fetch its sources one by one. Before you rely on it, check the one or two "
        "claims that matter most (run the test, open the changed file, follow a cited source). If "
        "it is partial or leaves a gap, name the gap and delegate that, or say what is missing.]")


# --- a lead whose team is still at work ------------------------------------------

TEAM = [tool("orchestrate", "items"), tool("plan_status", "wait_seconds", "until"),
        tool("plan_fix", "action"), tool("read_file", "path")]


def _plan(running, status="running"):
    from backend import plan as plan_mod
    return plan_mod._status_text(
        {"title": "Shapes — v2", "status": status, "root_id": 7, "items": [
            {"id": "i1", "title": "area", "status": "done"},
            {"id": "i2", "title": "volume", "status": "running" if running else "done"}]},
        running, None, "x")


def _team(*states):
    """A dispatcher whose plan is in states[k] at the k-th look; the last one repeats."""
    looks = []

    async def dispatch(name, args):
        if name != "plan_status":
            return "Plan 'Shapes' — 2 items, saved"
        looks.append(args)
        return states[min(len(looks), len(states)) - 1]
    return dispatch, looks


async def test_a_lead_cannot_leave_while_its_team_works(monkeypatch):
    dispatch, looks = _team(_plan(True), _plan(False), _plan(False))
    m = Model([("orchestrate", {"items": "2"})], "OK", "All done: area, volume.")
    evs = await run(monkeypatch, m, dispatch, TEAM)
    assert [e["content"] for e in evs if e["type"] == "final"] == ["All done: area, volume."]
    # the harness itself waited, for trouble or the end, and showed what came of it
    assert looks[1] == {"wait_seconds": 300, "until": "problem"}
    assert "your team was at work" in m.last(2) and "not running" in m.last(2)
    assert any(e["type"] == "retry" and "team is still working" in e["reason"] for e in evs)


@pytest.mark.parametrize("state", [_plan(False), _plan(True, "paused"), "error: no plan"])
async def test_a_lead_may_finish_when_nothing_is_left_to_wait_for(monkeypatch, state):
    dispatch, looks = _team(state)
    m = Model([("orchestrate", {"items": "2"})], "Report.")
    evs = await run(monkeypatch, m, dispatch, TEAM)
    assert evs[-1]["content"] == "Report." and looks == [{}] and m.n == 2


async def test_a_lead_that_only_answers_a_question_is_not_held(monkeypatch):
    dispatch, looks = _team(_plan(True))
    evs = await run(monkeypatch, Model([("read_file", {"path": "a"})], "Two of five are done."),
                    dispatch, TEAM)
    assert evs[-1]["content"] == "Two of five are done." and not looks


async def test_a_chat_that_cannot_watch_its_plan_is_not_held(monkeypatch):
    dispatch, looks = _team(_plan(True))
    evs = await run(monkeypatch, Model([("orchestrate", {"items": "2"})], "It is running."),
                    dispatch, TEAM[:1])
    assert evs[-1]["content"] == "It is running." and not looks


async def test_a_lead_that_never_waits_is_let_go_in_the_end(monkeypatch):
    dispatch, looks = _team(_plan(True))
    m = Model([("orchestrate", {"items": "2"})], "OK")
    evs = await run(monkeypatch, m, dispatch, TEAM, max_iterations=60)
    assert evs[-1]["content"] == "OK" and len(looks) == 2 * loop_mod._TEAM_WAITS
