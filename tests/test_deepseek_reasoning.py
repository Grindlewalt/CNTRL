"""DeepSeek wants its reasoning back with every later request that carries tools, and
answers 400 without it (api-docs.deepseek.com/guides/thinking_mode). What goes to it
for each kind of message a history holds, what is kept with a chat to make that
possible, and what every other provider must never see. The wire is a stand-in: what
the real API makes of the harness's note can only be told with a real key."""
import json

import httpx
import pytest

from backend import compaction, providers
from backend.agent import adapters
from backend.agent import loop as loop_mod
from backend.agent import model as model_mod
from backend.agent.model import REASONING_NOTE, ModelError, ModelGateway
from backend.config import settings
from backend.db import get_db, init_db, open_conversation
from backend.memory import estimate_tokens

from tests.test_context_carry import RUN_OK, SMALL
from tests.test_failed_turn_resume import (DIED, _guest, _say, _settle, _turn, _user,  # noqa: F401
                                           client, conv)
from tests.test_loop_finish import Model, answers, msg, run, tool

DEEPSEEK = "deepseek/deepseek-v4-flash"
TOOLS = [tool("run_code", "command")]
MUST = "The `reasoning_content` in the thinking mode must be passed back to the API."


def reply(content="", reasoning=None, call=None, finish="stop"):
    delta = {"content": content}
    if reasoning is not None:
        delta["reasoning_content"] = reasoning
    if call:
        delta["tool_calls"] = [{"index": 0, "id": "c1", "function": {
            "name": call, "arguments": "{}"}}]
    return httpx.Response(200, content=(
        "data: " + json.dumps({"choices": [{"delta": delta, "finish_reason": finish}]})
        + "\n\ndata: [DONE]\n\n").encode())


def refusal(text=MUST):
    return httpx.Response(400, json={"error": {"message": text, "type": "invalid_request_error"}})


@pytest.fixture
def wire(tmp_env, monkeypatch):
    """(replies to give, request bodies sent). The last reply repeats."""
    replies, sent = [], []
    monkeypatch.setattr(settings, "model_retries", 0)

    def handler(request):
        sent.append(json.loads(request.content))
        r = replies.pop(0) if len(replies) > 1 else replies[0]
        return httpx.Response(r.status_code, content=r.content)
    monkeypatch.setattr(adapters, "HTTP_TRANSPORT", httpx.MockTransport(handler))
    return replies, sent


async def ask(messages, tools=TOOLS, model_name=DEEPSEEK, **kw):
    return [ev async for ev in ModelGateway(api_key="k").complete(
        messages, tools=tools, model_name=model_name, **kw)]


def kept(content, reasoning):
    return {"role": "assistant", "content": content,
            "provider_blocks": {"kind": "deepseek", "reasoning_content": reasoning}}


async def _stored(db, cid, ask_text, answer, reasoning=None, calls=()):
    await _user(db, cid, ask_text)
    mid = await _turn(db, cid, answer, calls)
    await db.execute("UPDATE messages SET deepseek_reasoning = ? WHERE id = ?", (reasoning, mid))
    await db.commit()
    return mid


# --- the payload of a later turn ------------------------------------------------------

async def test_the_exact_messages_of_a_second_turn_with_a_turn_record(conv, wire):
    """The record of a past turn is a real tool call and its answer. It stays one:
    its text is untrusted and must not reach the model in the operator's voice."""
    cid, db = conv
    replies, sent = wire
    replies.append(reply("yes"))
    await _stored(db, cid, "run the tests", "All pass.", "They want npm test.",
                  [("run_code", {"command": "npm test"}, RUN_OK)])
    await _user(db, cid, "did they pass?")
    history = await compaction.assemble(db, cid, "sys", turn_trace=1200, model_name=DEEPSEEK)
    record = history[2]["content"]
    assert "`npm test` exit 0" in record
    await ask([{"role": "system", "content": "sys"}, *history])
    call_id = history[1]["tool_calls"][0]["id"]
    assert sent[0]["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "run the tests"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": call_id, "type": "function", "function": {
                "name": "run_code", "arguments": '{"command": "npm test"}'}}],
         "reasoning_content": REASONING_NOTE},
        {"role": "tool", "tool_call_id": call_id, "content": record},
        {"role": "assistant", "content": "All pass.", "reasoning_content": "They want npm test."},
        {"role": "user", "content": "did they pass?"}]
    assert sent[0]["tools"] and "thinking" not in sent[0]       # thinking stays on, its default


async def test_every_other_reply_without_reasoning_carries_the_note(conv, wire):
    """A summary's "continuing", an answer from before it was kept (or another
    provider's), and a dead turn replayed call by call."""
    cid, db = conv
    replies, sent = wire
    replies.append(reply("on it"))
    old = await _stored(db, cid, "q0", "a0")
    await db.execute("UPDATE conversations SET compact_summary = 'S', compact_upto = ? "
                     "WHERE id = ?", (old, cid))
    await _stored(db, cid, "q1", "from another provider")
    await _stored(db, cid, "build it", DIED, None,
                  [("run_code", {"command": "make"}, "exit 0 · 1s")])
    await _user(db, cid, "continue")
    history = await compaction.assemble(db, cid, "sys", failed_trace=600, turn_trace=1200,
                                        model_name=DEEPSEEK)
    await ask(history)
    said = [m for m in sent[0]["messages"] if m["role"] == "assistant"]
    assert len(said) == 4 and all(m["reasoning_content"] == REASONING_NOTE for m in said)
    assert not any("reasoning_content" in m for m in sent[0]["messages"]
                   if m["role"] != "assistant")


HISTORY = [{"role": "user", "content": "q"}, kept("a", "SECRET THOUGHT"),
           {"role": "user", "content": "q2"}]


@pytest.mark.parametrize("model_name", ["groq/llama-3.3-70b-versatile", SMALL,
                                        "google/gemini-2.5-flash"])
async def test_no_other_provider_ever_sees_it(wire, model_name):
    replies, sent = wire
    replies.append(reply("ok"))
    await init_db()
    pid = model_name.split("/")[0]
    providers.set_key(pid, "key-test-0123456789")
    try:
        await ask(HISTORY, model_name=model_name)
    except (ModelError, ValueError):
        pass                          # the stand-in speaks one dialect; the request is the point
    body = json.dumps(sent[0])
    assert '"q2"' in body
    for word in ("SECRET THOUGHT", "reasoning_content", "provider_blocks", "harness:"):
        assert word not in body


@pytest.mark.parametrize("why,kw", [
    ("no tools: the API ignores it", {"tools": None}),
    ("thinking is off", {"extra": {"thinking": {"type": "disabled"}}})])
async def test_it_is_left_out_when_deepseek_does_not_want_it(wire, why, kw):
    replies, sent = wire
    replies.append(reply("ok"))
    await init_db()
    await ask(HISTORY, **kw)
    assert sent[0]["messages"] == [{"role": "user", "content": "q"},
                                   {"role": "assistant", "content": "a"},
                                   {"role": "user", "content": "q2"}], why


# --- a 400 all the same ----------------------------------------------------------------

async def _turn_on(monkeypatch, **kw):
    return await run(monkeypatch, ModelGateway(api_key="k"), answers("exit 0 · 1s"), TOOLS,
                     model_name=DEEPSEEK, history=list(HISTORY), **kw)


async def test_a_400_about_reasoning_is_asked_again_once_with_thinking_off(wire, monkeypatch):
    replies, sent = wire
    replies += [refusal(), reply("", call="run_code"), reply("done")]
    await init_db()
    events = await _turn_on(monkeypatch)
    assert events[-1]["content"] == "done"
    assert "reasoning_content" in json.dumps(sent[0]) and "thinking" not in sent[0]
    for body in sent[1:]:              # the rest of the turn does not run into it again
        assert body["thinking"] == {"type": "disabled"} and body["tools"]
        assert "reasoning_content" not in json.dumps(body["messages"])
    assert len(sent) == 3
    said = [e for e in events if e["type"] == "retry"]
    assert len(said) == 1 and said[0]["kind"] == "reasoning" and "thinking off" in said[0]["reason"]
    db = await get_db()
    try:
        async with db.execute("SELECT COUNT(*) AS n FROM model_calls") as cur:
            assert (await cur.fetchone())["n"] == 2          # a refused request is not billed
    finally:
        await db.close()


async def test_it_recovers_once_and_from_nothing_else(wire, monkeypatch):
    replies, sent = wire
    await init_db()
    replies[:] = [refusal()]
    with pytest.raises(ModelError, match="must be passed back"):
        await ask(HISTORY)
    assert len(sent) == 2
    sent.clear()
    replies[:] = [refusal("max_tokens is too large")]
    with pytest.raises(ModelError, match="max_tokens"):
        await ask(HISTORY)
    assert len(sent) == 1


# --- within a turn, and what a turn hands on ----------------------------------------------

@pytest.mark.parametrize("model_name,back", [(DEEPSEEK, True), ("groq/llama-x", False)])
async def test_a_turn_sends_its_own_reasoning_back_and_hands_on_the_last(
        wire, monkeypatch, model_name, back):
    replies, sent = wire
    await init_db()
    providers.set_key("groq", "gsk-test-0123456789")
    replies += [reply("", "I need the file", call="run_code"), reply("answer", "now I know")]
    events = await run(monkeypatch, ModelGateway(api_key="k"), answers("the file"), TOOLS,
                       model_name=model_name)
    call = next(m for m in sent[1]["messages"] if m.get("tool_calls"))
    assert call.get("reasoning_content") == ("I need the file" if back else None)
    assert "provider_blocks" not in json.dumps(sent)
    assert events[-1]["content"] == "answer"
    assert events[-1].get("reasoning") == ("now I know" if back else None)


async def test_empty_reasoning_goes_back_as_it_came(wire, monkeypatch):
    replies, sent = wire
    await init_db()
    replies += [reply("", "", call="run_code"), reply("answer", "")]
    events = await run(monkeypatch, ModelGateway(api_key="k"), answers("x"), TOOLS,
                       model_name=DEEPSEEK)
    assert next(m for m in sent[1]["messages"] if m.get("tool_calls"))["reasoning_content"] == ""
    assert events[-1]["reasoning"] == ""


def thought(content, reasoning, calls=None, **extra):
    return {**msg(content, calls), **extra,
            "provider_blocks": {"kind": "deepseek", "reasoning_content": reasoning}}


async def test_an_answer_in_parts_hands_on_the_reasoning_of_every_part(monkeypatch):
    m = Model(thought("one ", "R1", finish_reason="length"), thought("two", "R2"))
    events = await run(monkeypatch, m, answers("ok"), TOOLS)
    assert events[-1]["content"] == "one two" and events[-1]["reasoning"] == "R1\n\nR2"


async def test_the_rules_pass_changes_the_words_and_not_the_reasoning(monkeypatch):
    monkeypatch.setattr(loop_mod, "standing_rules_tail", lambda: "no em dashes")
    m = Model(thought("an answer", "R1"), thought("a fixed answer", "editing"))
    events = await run(monkeypatch, m, answers("ok"), TOOLS, self_check=True)
    assert events[-1]["content"] == "a fixed answer" and events[-1]["reasoning"] == "R1"


async def test_the_harness_own_words_have_no_reasoning(monkeypatch):
    events = await run(monkeypatch, Model(thought("", "R1")), answers("ok"), TOOLS)
    assert "empty reply" in events[-1]["content"] and "reasoning" not in events[-1]


async def test_a_forced_conclusion_hands_on_its_own(monkeypatch):
    m = Model(thought("", "R1", [("run_code", {"command": "x"})]),
              thought("", "R2", [("run_code", {"command": "x"})]), thought("so far", "R3"))
    events = await run(monkeypatch, m, answers("ok"), TOOLS, max_iterations=2)
    assert events[-1]["content"] == "so far" and events[-1]["reasoning"] == "R3"


# --- kept with the message ---------------------------------------------------------------

def _thinker(cid, system_prompt, history, tools=None, **kw):
    async def turn():
        yield {"type": "final", "content": "All pass.", "reasoning": "SECRET THOUGHT"}
    return turn()


async def _column(cid):
    db = await get_db()
    try:
        async with db.execute("SELECT deepseek_reasoning AS r FROM messages WHERE "
                              "conversation_id = ? ORDER BY id", (cid,)) as cur:
            return [r["r"] for r in await cur.fetchall()]
    finally:
        await db.close()


async def test_a_chat_keeps_it_never_shows_it_and_sends_it_on(client, monkeypatch):
    r = await _say(client, monkeypatch, "run the tests", _thinker)
    cid = (await client.get("/api/conversations")).json()["conversations"][0]["id"]
    await _settle(cid)
    assert await _column(cid) == [None, "SECRET THOUGHT"]
    shown = [r.text] + [(await client.get(u)).text for u in (
        "/api/conversations", f"/api/conversations/{cid}/messages",
        f"/api/logs/conversations/{cid}", f"/api/chat/{cid}/result")]
    assert all("All pass." in s for s in shown[2:])
    assert not any("SECRET THOUGHT" in s for s in shown)
    seen = []
    await _say(client, monkeypatch, "sure?", _guest(seen), cid=cid)
    await _settle(cid)
    assert kept("All pass.", "SECRET THOUGHT") in seen[0]
    # the same chat, now on another provider
    monkeypatch.setattr(providers, "turn_model_id", lambda *a, **k: SMALL)
    await _say(client, monkeypatch, "and you?", _guest(seen), cid=cid)
    await _settle(cid)
    assert "SECRET THOUGHT" not in json.dumps(seen[1])
    assert {"role": "assistant", "content": "All pass."} in seen[1]
    # it is a column of the message, so it goes when the message does
    assert (await client.delete(f"/api/conversations/{cid}")).status_code == 200
    assert await _column(cid) == []


async def test_agent_and_scheduled_runs_keep_it_too(tmp_env, monkeypatch):
    from backend import agents_run, schedules
    from backend.memory import ensure_memory_seeds

    from tests.test_agent_comms import _builder
    await init_db()
    ensure_memory_seeds()
    for mod in (agents_run, schedules):
        monkeypatch.setattr(mod, "run_agent_turn", _thinker)
    agent = _builder(tmp_env)
    run_ = await agents_run._run_headless(agent, "go", active=None)
    db = await get_db()
    try:
        cid = await open_conversation(db, project=None, title="t", kind="agent")
    finally:
        await db.close()
    await agents_run._run_interactive(cid, agent, "go", None)
    await schedules._run_jarvis_headless("tidy", None)
    db = await get_db()
    try:
        async with db.execute("SELECT content, deepseek_reasoning AS r FROM messages "
                              "WHERE role = 'assistant'") as cur:
            rows = [tuple(r) for r in await cur.fetchall()]
    finally:
        await db.close()
    assert rows == [("All pass.", "SECRET THOUGHT")] * 3
    assert "SECRET THOUGHT" not in json.dumps(run_)           # not part of the report


async def test_a_watched_run_does_not_stream_it(tmp_env, monkeypatch):
    from backend import bus
    from backend.vm import guest_turn as gt_mod
    from backend.vm import turn as vm_turn
    await init_db()
    monkeypatch.setattr(gt_mod, "guest_turn", _thinker)
    out = []
    real = bus.publish
    monkeypatch.setattr(bus, "publish", lambda chan, ev: (out.append(ev), real(chan, ev))[1])
    events = [ev async for ev in vm_turn.run_agent_turn(
        7, "sys", [{"role": "user", "content": "x"}], tools=[], read_only=[])]
    assert events[-1]["reasoning"] == "SECRET THOUGHT"        # for the caller that stores it
    assert any(ev.get("content") == "All pass." for ev in out)
    assert "SECRET THOUGHT" not in json.dumps(out)


async def test_a_voice_twin_takes_it_along(conv):
    from backend.voice import clone_conversation
    cid, db = conv
    await _stored(db, cid, "q", "a", "R1")
    twin = await clone_conversation(db, cid, task="t", spoken="s")
    async with db.execute("SELECT deepseek_reasoning AS r FROM messages WHERE "
                          "conversation_id = ? ORDER BY id", (twin,)) as cur:
        assert [r["r"] for r in await cur.fetchall()][:2] == [None, "R1"]


async def test_an_older_database_gains_the_column(tmp_env):
    await init_db()
    db = await get_db()
    try:
        await db.execute("ALTER TABLE messages DROP COLUMN deepseek_reasoning")
        await db.commit()
        cid = await open_conversation(db, project=None, title="t")
        await _turn(db, cid, "old answer")
    finally:
        await db.close()
    await init_db()
    await init_db()
    assert await _column(cid) == [None]


# --- it is part of the context ---------------------------------------------------------------

async def test_compaction_counts_it_only_where_it_is_sent(conv, monkeypatch):
    cid, db = conv
    for i in range(6):
        await _stored(db, cid, f"q{i}", f"a{i}", "r" * 40_000)      # ~10k tokens each
    await _user(db, cid, "next")

    class Summary:
        n, read = 0, ""

        async def complete(self, messages, **kw):
            self.n, self.read = self.n + 1, messages[-1]["content"]
            yield {"type": "message", "content": "SUMMARY", "tool_calls": [], "usage": None}
    fake = Summary()
    monkeypatch.setattr(compaction, "model", fake)
    compaction._failures.clear()
    plain = await compaction.assemble(db, cid, "sys", window=30_000, model_name=SMALL)
    assert fake.n == 0 and not any("provider_blocks" in m for m in plain)
    got = await compaction.assemble(db, cid, "sys", window=30_000, model_name=DEEPSEEK)
    assert fake.n == 1 and got[0]["content"].startswith("<conversation-summary>")
    assert "rrr" not in fake.read                        # the summarizer reads what was said
    size = sum(estimate_tokens((m.get("content") or "") + (
        m.get("provider_blocks") or {}).get("reasoning_content", "")) for m in got)
    assert 10_000 < size < 30_000                        # the newest is whole, the rest is gone


async def test_when_nothing_else_fits_the_reasoning_goes_before_the_words(conv, monkeypatch):
    cid, db = conv
    await _stored(db, cid, "q", "a" * 2_000, "r" * 400_000)
    await _user(db, cid, "next")

    async def no_summary(*a, **k):
        return None
    monkeypatch.setattr(compaction, "compact", no_summary)
    got = await compaction.assemble(db, cid, "sys", window=20_000, model_name=DEEPSEEK)
    assert got == [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a" * 2_000},
                   {"role": "user", "content": "next"}]


async def test_the_loop_counts_it_when_it_makes_room(monkeypatch):
    history = [m for i in range(8) for m in (
        {"role": "user", "content": f"q{i}"}, kept(f"a{i}", "r" * 20_000))]
    history.append({"role": "user", "content": "the task"})
    full = RuntimeError("ModelError: model API 400: maximum context length is 131072 tokens")
    m = Model(full, "done")
    events = await run(monkeypatch, m, answers("ok"), TOOLS, history=history)
    assert events[-1]["content"] == "done"
    left = [x for x in m.seen[1] if x.get("provider_blocks")]
    assert 0 < len(left) <= 4                            # whole replies went, none was cut
    assert all(len(x["provider_blocks"]["reasoning_content"]) == 20_000 for x in left)


def test_the_helper_knows_whom_it_is_for(tmp_env):
    assert model_mod.replays_reasoning(DEEPSEEK) and model_mod.replays_reasoning(None)
    assert not model_mod.replays_reasoning(SMALL)
    assert not model_mod.replays_reasoning("qwen3", "http://127.0.0.1:11434/v1")
    assert not model_mod.replays_reasoning("x", "https://not-allowed.example/v1")     # refused
