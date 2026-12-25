"""What stands behind a plan item's "done" (plan.py asks here before it takes one).

An item reports itself, so "done" is only a claim. Three things can speak against it,
cheapest first:

* conflict markers a retry was told to clear are still in the files;
* the brief asks for a change, and the attempt changed no file and ran nothing;
* the item has a check command, and it fails.

The answer goes back as plan_report's own result, so the agent that did the work, with
everything it knows, is the one that fixes it. A command runs in the item's own copy
inside its box (guest/backend/server.py mode "check"), never on this host, and passes
the same permission gate as the agent's own run_code.

`detect` finds the project's obvious test command; `run` is also what tests the merged
branch before the pull request (plan_branches.integrate).
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from . import worktrees
from .config import settings

MARKER = re.compile(r"^(<<<<<<<|>>>>>>>)", re.M)
AGENT_OUTPUT = 4_000        # of a failed check's output, what the agent is shown
KEPT_OUTPUT = 1_500         # ... and what the item keeps (its end: the summary line)

# tools that look, talk or keep notes: an attempt that called only these has neither
# changed nor run anything
IDLE_TOOLS = frozenset({
    "read_file", "list_files", "search_codebase", "crawl_codebase",
    "local_read_file", "local_list_files", "local_search",
    "memory_read", "web_read", "web_search", "read_and_summarize", "todo_update",
    "send_message", "inbox_fetch", "ask_user", "self_docs", "call_log",
    "git_status", "git_diff", "service_status", "service_logs",
    "plan_report", "plan_status", "report_harness_fault"})

_CHANGE = re.compile(
    r"\b(write|create|add|implement|build|fix|edit|change|update|refactor|rename|remove|"
    r"delete|replace|port|migrate|convert|generate|wire|integrate|extend|rewrite|repair|"
    r"set up)\b", re.I)
_NO_CHANGE = re.compile(
    r"\bread[- ]only\b|\bno (code|file) changes\b|\breport only\b|"
    r"\b(do not|don't|never|without) (chang|edit|modif|writ|touch)\w* "
    r"(to )?(any(thing)?|files?|code|the (code|files?|project))\b", re.I)


def asks_for_changes(it: dict) -> bool:
    text = f"{it.get('title') or ''}\n{it.get('brief') or ''}"
    return bool(_CHANGE.search(text)) and not _NO_CHANGE.search(text)


def did_nothing(m: dict) -> bool:
    """The attempt's own tool calls (plan._note_call) hold no change and no run. False
    when no call was seen at all: then there is nothing to judge by."""
    return bool(m.get("n_calls")) and not m.get("acts")


# --- the project's test command --------------------------------------------------

def detect(root: Path) -> str | None:
    """The obvious test command of the project whose files are in `root`; None when there
    is none. A copy never holds node_modules, so an npm project installs first."""

    def text(name: str) -> str:
        try:
            return (root / name).read_text(errors="replace")[:200_000]
        except OSError:
            return ""

    if re.search(r"^test\s*:(?!=)", text("Makefile"), re.M):
        return "make test"
    try:
        pkg = json.loads(text("package.json") or "{}")
    except ValueError:
        pkg = {}
    if isinstance(pkg, dict):
        script = (pkg.get("scripts") or {}).get("test") if isinstance(
            pkg.get("scripts"), dict) else None
        if isinstance(script, str) and script.strip() and "no test specified" not in script:
            needs = pkg.get("dependencies") or pkg.get("devDependencies")
            install = ("[ -d node_modules ] || npm install --no-audit --no-fund "
                       ">/tmp/npm-install.log 2>&1; " if needs else "")
            return f"{install}CI=1 npm test"
    if (root / "pytest.ini").is_file() or "[tool.pytest" in text("pyproject.toml") \
            or "[tool:pytest]" in text("setup.cfg") or "[pytest]" in text("tox.ini") \
            or any((root / "tests").glob("test_*.py")):
        return "python3 -m pytest -q"
    if (root / "Cargo.toml").is_file():
        return "cargo test"
    if (root / "go.mod").is_file():
        return "go test ./..."
    return None


# --- running a command in the copy --------------------------------------------------

_HEAD = re.compile(r"^exit (-?\d+|None) · ([\d.]+)s( · KILLED)?")


def _clip_out(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    head = cap // 4
    return f"{text[:head]}\n...\n{text[-(cap - head):]}"


def _result(command: str, ok: bool | None, *, exit_=None, seconds=0.0, output="",
            why: str | None = None) -> dict:
    return {"command": command, "ok": ok, "exit": exit_, "seconds": round(seconds, 1),
            "output": output, "why": why}


def not_run(command: str, why: str) -> dict:
    return _result(command, None, why=" ".join(why.split())[:300])


def parse(command: str, text: str) -> dict:
    """run_code's own answer as a result. ok None = the command could not run at all."""
    m = _HEAD.match(text or "")
    if not m:
        return not_run(command, text or "no answer")
    body = text[text.index("\n") + 1:] if "\n" in text else ""
    secs = float(m[2])
    if m[3]:
        return _result(command, False, seconds=secs, output=body,
                       why=f"stopped after {secs:.0f}s, the limit")
    code = int(m[1]) if m[1] != "None" else None
    return _result(command, code == 0, exit_=code, seconds=secs, output=body)


async def run(key: str, command: str, *, timeout: int | None = None) -> dict:
    """Run `command` in the copy `key` names (a project slug or a work key), in the box
    that holds it. The caller's workspace hold keeps the copy there. Never raises: a
    box that cannot be asked is ok None with the reason."""
    from . import permissions, secrets
    from .vm import boxes, guest_turn
    timeout = int(timeout or settings.plan_check_timeout)
    ctl = None
    try:
        blocked = await permissions.gate("run_code", {"command": command})
        if blocked is not None:
            return not_run(command, blocked.removeprefix("error: "))
        box = await boxes.for_project(worktrees.project_of(key))
        if not box.is_shared:            # as guest_turn._pinned_rpc: up for the whole call
            c = boxes.controller(box)
            await c.acquire()
            ctl = c
        ev = await asyncio.wait_for(guest_turn._guest_rpc(
            {"mode": "check", "active_slug": key, "command": command, "timeout": timeout}, box),
            timeout + 60)
    except asyncio.TimeoutError:
        return not_run(command, "the box did not answer in time")
    except Exception as e:  # noqa: BLE001 — a box that is gone is not a failed check
        return not_run(command, f"{type(e).__name__}: {e}")
    finally:
        if ctl is not None:
            ctl.release()
    if not isinstance(ev, dict) or ev.get("type") != "check":
        return not_run(command, "the box runs an older guest package that cannot run checks; "
                                "it can after the box restarts")
    if not ev.get("ok"):
        return not_run(command, str(ev.get("error") or "the box refused it"))
    # it goes to a model, the plan file and a pull request: never a secret's value
    return parse(command, secrets.scrub(str(ev.get("output") or "")))


def line(res: dict | None) -> str:
    """One result as a line for a person."""
    if not res:
        return ""
    cmd = f"`{res['command']}`"
    if res.get("ok"):
        return f"{cmd} passed ({res.get('seconds', 0):g} s)"
    if res.get("ok") is None:
        return f"{cmd} did not run: {res.get('why') or 'no reason given'}"
    return f"{cmd} FAILED (" + (res.get("why") or f"exit {res.get('exit')}") + ")"


def kept(res: dict) -> dict:
    """What an item or a merge record keeps of a result: the end of the output only, and
    none of it when the command read a file made from untrusted content. The agent whose
    check it is sees that output and is tainted for it (_mark_taint); the plan is read by
    others, who are not."""
    out = ("(not shown: the command read files made from untrusted content)"
           if res.get("tainted") else (res.get("output") or "")[-KEPT_OUTPUT:])
    return {**res, "output": out}


def failure(res: dict, cap: int) -> str:
    """A failed check in words: what ran, how it ended, what it printed."""
    return (f"the item's check failed.\n$ {res['command']}\n"
            f"{res['why'] or 'exit ' + str(res['exit'])}\n{_clip_out(res['output'].strip(), cap)}")


# --- the question ----------------------------------------------------------------

def unresolved(key: str, paths) -> list[str]:
    """Of `paths`, the files in the host's copy that still hold conflict markers."""
    root = worktrees.resolve(key).dir
    out = []
    for rel in paths or ():
        f = root / rel
        try:
            if f.is_file() and MARKER.search(f.read_text(errors="replace")):
                out.append(rel)
        except OSError:
            continue
    return out


async def question(key: str, it: dict, m: dict, *, cid: int | None = None,
                   no_changes: str = "") -> tuple[str | None, bool, dict | None]:
    """(why this "done" is not taken, is that final, the check's result). `final` means
    asking the same agent again is pointless; `m` is the attempt's live record."""
    from . import orchestrator
    left = (it.get("work") or {}).get("merging")
    if left:
        await orchestrator.flush_workspace(key, cid)
        still = unresolved(key, left)
        if still:
            return (f"conflict markers are still in {', '.join(still[:8])}. Keep what both "
                    "sides meant and remove every <<<<<<<, ======= and >>>>>>> line.", False, None)
    if did_nothing(m) and asks_for_changes(it) and not no_changes.strip():
        final = bool(m.get("asked_nothing"))
        m["asked_nothing"] = True
        return ("this attempt changed no file and ran no command, and the brief asks for a "
                "change. Do the work now and run the proof. If you looked and nothing has to "
                "change, report done again with no_changes saying what you found.", final, None)
    command = (it.get("check") or "").strip()
    if not command:
        return None, False, None
    hit = await _mark_taint(key, command)
    res = await run(key, command)
    if hit:
        res["tainted"] = True
    if res["ok"]:
        return None, False, res
    if res["ok"] is None:
        return None, False, res          # not the agent's fault; the item says it did not run
    if res["exit"] in (126, 127) and m.get("check_exit") == res["exit"]:
        # asked once, and the command itself still is not there: say so, do not fail the item
        return None, False, {**res, "ok": None,
                             "why": f"the command is not available here (exit {res['exit']})"}
    m["check_exit"] = res["exit"]
    return (f"{failure(res, AGENT_OUTPUT)}\nFix what it shows and report again. The check runs "
            "again by itself then.", False, res)


async def _mark_taint(key: str, command: str) -> str | None:
    """The check's output is read by the agent like its own run_code's: a command that
    names a file a tainted turn wrote taints this turn too (the guest says so itself for
    run_code; this run has no turn in the guest)."""
    from . import taintpaths
    from .agent import budget
    from .agent.tools import taintcheck
    from .vm import broker
    tainted = set(taintpaths.paths(key)) | set(taintpaths.paths(worktrees.project_of(key)))
    hit = taintcheck.touches("run_code", {"command": command}, None, tainted)
    op = budget.active_op_id.get()
    if hit and op:
        broker.mark_tainted(op)
    return hit
