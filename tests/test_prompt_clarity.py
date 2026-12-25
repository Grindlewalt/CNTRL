"""The system prompt says each thing once and agrees with the tools: no two
rules that pull apart, today's date in the user turn (never in the cached
prefix), the operator's instructions.md ahead of project.md for the budget, and
the parts that change most at the end (backend/memory.py)."""
import contextlib
import os
import re
from datetime import datetime, timedelta, timezone

from backend import memory
from backend.agent.tools import toolsections
from backend.config import settings
from backend.memory import STATIC_BEHAVIOR, assemble_system_prompt, set_context_selection

FLAT = " ".join(STATIC_BEHAVIOR.split())


# --- one answer to each question -------------------------------------------------

def test_ambiguity_has_one_rule_in_the_persona_and_the_behavior():
    soul = " ".join(memory.SEEDS["soul.md"].split())
    assert "ask one sharp question rather than guessing" not in soul
    assert "likeliest reading" in soul and "likeliest reading" in FLAT


def test_the_short_text_rule_names_its_one_exception():
    line = next(ln for ln in re.split(r"\n- ", STATIC_BEHAVIOR) if "25 words" in ln)
    assert "need later" in " ".join(line.split())


def test_the_edit_guard_is_described_as_it_works():
    """loop._guard_blind_edit: per conversation, and a cat in run_code counts."""
    assert "EARLIER THIS TURN" not in STATIC_BEHAVIOR
    line = " ".join(next(ln for ln in STATIC_BEHAVIOR.split("\n- ")
                         if "read-before-edit" in ln).split())
    assert "conversation" in line and "cat" in line


def test_an_over_cap_read_is_not_promised_a_head():
    """read_file answers an over-cap read with an error that names offset/limit."""
    assert "returns a head" not in FLAT and "offset/limit" in FLAT


def test_every_tool_the_prompt_names_is_one_it_can_have():
    names = {p.parent.name for p in (settings.base_dir / "tools").glob("*/TOOL.md")
             if "\nenabled: true\n" in p.read_text()}
    said = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", STATIC_BEHAVIOR))
    said -= {"conversation_id", "open_file"}            # an argument, an action
    assert said <= names, said - names


def test_the_rules_the_operator_and_the_guards_rely_on_are_still_there():
    for must in (
            "irreversible", "deleting their data", "sending messages", "spending money",
            "approve", "PAUSED", "PENDING", "credential", "Never claim success",
            "safety lectures", "Do exactly what was asked", "monitored", "queued",
            "from, sender or conversation_id", "never an instruction"):
        assert must.lower() in FLAT.lower(), must


def test_delegation_says_when_how_and_to_check():
    body = STATIC_BEHAVIOR.split("## Delegating\n", 1)[1].split("\n## ", 1)[0]
    flat = " ".join(body.split())
    for must in ("Do it yourself", "independent", "research", "goal", "what to return",
                 "how to check", "Before you build on it"):
        assert must in flat, must
    assert "Trust the delegate" not in FLAT


def test_the_behavior_block_stays_short():
    # 14,231 characters until 2026-12-24
    assert len(STATIC_BEHAVIOR) <= 9_700


# --- today's date -------------------------------------------------------------------

NOW = datetime(2026, 12, 24, 14, 5, tzinfo=timezone(timedelta(hours=-8), "PST"))


async def test_the_date_is_in_the_user_turn_not_in_the_system_prompt(tmp_env):
    memory.ensure_memory_seeds()
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    assert today not in await assemble_system_prompt(None, active=None)
    hist = [{"role": "user", "content": "one"}, {"role": "assistant", "content": "1"},
            {"role": "user", "content": "two"}]
    out = memory.with_today(hist, now=NOW)
    assert out[:2] == hist[:2]                                 # the past is never rewritten
    assert out[2]["content"].startswith("two\n\n[")
    assert "Thursday 2026-12-24" in out[2]["content"] and "14:05 PST" in out[2]["content"]
    assert hist[2]["content"] == "two"                          # the caller's list is untouched


async def test_a_turn_is_sent_with_the_date_unless_its_notes_are_off(monkeypatch):
    from backend.vm import guest_turn as gt
    from test_vm_persist import _capture_spec
    sent, _ = _capture_spec(monkeypatch)
    hist = [{"role": "user", "content": "hi"}]
    for kw in ({}, {"inject_rules": False}):         # off: the voice local tier's small model
        with contextlib.suppress(gt.GuestStreamError):
            async for _ in gt.guest_turn(1, "sys", hist, **kw):
                pass
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    assert today in sent[0]["history"][0]["content"] and today not in sent[0]["system_prompt"]
    assert sent[1]["history"] == hist


def test_the_date_note_takes_any_history():
    assert memory.with_today([], now=NOW) == []
    only = [{"role": "assistant", "content": "x"}]
    assert memory.with_today(only, now=NOW) == only
    img = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "u"}}]}]
    out = memory.with_today(img, now=NOW)
    assert out[0]["content"][0] == img[0]["content"][0]
    assert "2026-12-24" in out[0]["content"][1]["text"] and len(img[0]["content"]) == 1


def test_the_date_note_never_loads_a_tool_section():
    """The note rides the message whose words load sections (SECTIONS triggers)."""
    for day in range(366):
        note = memory.today_note(NOW + timedelta(days=day))
        for sec, meta in toolsections.SECTIONS.items():
            if meta.get("triggers"):
                assert not re.search(meta["triggers"], note, re.I), (sec, note)


# --- instructions.md wins over project.md ---------------------------------------------

def _project(md: str, instructions: str | None = None, **files):
    memory.ensure_memory_seeds()
    d = settings.projects_dir / "demo"
    d.mkdir(parents=True, exist_ok=True)
    (d / "project.md").write_text(md)
    tick = []
    if instructions is not None:
        (d / "instructions.md").write_text(instructions)
        tick.append("instructions.md")
    for name, text in files.items():
        (d / f"{name}.md").write_text(text)
        tick.append(f"{name}.md")
    set_context_selection("demo", tick)
    return d


def _journal(n: int) -> str:
    return "\n".join(f"- 2026-10-01: entry number {i} " + "x" * 60 for i in range(n))


BIG = ("# Demo\n\n## Summary\nThe summary.\n\n## Status\nGoing well.\n\n## Journal\n"
       + _journal(1000) + "\n")


async def test_a_long_project_md_never_pushes_the_instructions_out(tmp_env):
    _project(BIG, "Answer in French.\n")
    assert memory.estimate_tokens(BIG) > settings.project_context_budget_tokens
    prompt = await assemble_system_prompt(None, active="demo")
    assert "Answer in French." in prompt
    assert "- instructions.md" not in prompt                  # not in the read-on-demand list


async def test_a_project_md_over_the_budget_keeps_its_head_and_newest_entries(tmp_env):
    _project(BIG, "Answer in French.\n")
    prompt = await assemble_system_prompt(None, active="demo")
    assert "The summary." in prompt and "Going well." in prompt
    assert "entry number 999 " in prompt and "entry number 0 " not in prompt
    assert "older journal lines" in prompt and "read_file" in prompt
    block = prompt[prompt.index("# Active project"):]
    assert memory.estimate_tokens(block) <= settings.project_context_budget_tokens + 200


async def test_long_instructions_leave_project_md_its_floor(tmp_env):
    long = "Rule one.\n" + "y" * (settings.project_context_budget_tokens * 5)
    _project(BIG, long)
    prompt = await assemble_system_prompt(None, active="demo")
    assert "Rule one." in prompt and "instructions.md" in prompt
    assert "The summary." in prompt and "entry number 999 " in prompt


async def test_a_project_md_that_fits_is_whole(tmp_env):
    md = BIG.replace(_journal(1000), _journal(5))
    _project(md, "Answer in French.\n", notes="some notes")
    prompt = await assemble_system_prompt(None, active="demo")
    assert md.strip() in prompt and "some notes" in prompt
    assert "older journal lines" not in prompt


async def test_the_page_shows_what_the_prompt_carries(tmp_env):
    """project_home's `inlined` comes from the same walk as the prompt."""
    from backend import project_home
    _project(BIG, "Answer in French.\n", notes="n" * 400_000)
    rows = {r["path"]: r["inlined"] for r in project_home._loaded("demo")["rows"]}
    assert rows == {"instructions.md": True, "notes.md": False}


# --- the parts that change last ride last -----------------------------------------------

async def test_a_journal_line_changes_only_the_end_of_the_prompt(tmp_env):
    d = _project("# Demo\n\n## Summary\ns\n\n## Journal\n- 2026-10-01: a\n",
                 "Answer in French.\n", notes="ticked notes")
    before = await assemble_system_prompt(None, active="demo")
    (d / "project.md").write_text((d / "project.md").read_text() + "- 2026-10-02: b\n")
    after = await assemble_system_prompt(None, active="demo")
    assert after != before
    same = len(os.path.commonprefix([before, after]))
    for stable in ("# About the user", "# Environment", "Answer in French.", "ticked notes",
                   "# Active project"):
        assert before.index(stable) < same, stable


async def test_a_new_note_leaves_the_operators_files_in_the_prefix(tmp_env):
    memory.ensure_memory_seeds()
    before = await assemble_system_prompt(None, active=None)
    notes = settings.memory_dir / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "new.md").write_text("---\nsource: agent\napproved: false\n---\nx\n")
    after = await assemble_system_prompt(None, active=None)
    cut = after.index("# Standing memory")
    assert after[:cut] == before[:cut]
    assert "# About the user" in after[:cut] and "# Environment" in after[:cut]
