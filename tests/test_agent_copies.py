"""An agent with its own copy of the project (backend/agentcopies.py): nothing it does
shows in the project until its parent merges, and a merge overwrites nobody."""
import asyncio
import contextlib
import subprocess

import pytest

from backend import (agentcopies, agentslots, gitgate, gitsafe, orchestrator, permissions,
                     subagents, taintpaths, worktrees)
from backend.agent import budget as budget_mod
from backend.config import settings
from backend.db import get_db, init_db
from backend.memory import ensure_memory_seeds
from backend.vm import broker, guest_turn as gt
from tests.fake_guest import Guest, results
from tests.test_subagents import Chat, _ids, _rows, _settle, _until

SLUG = "demo"


def sh(cwd, *a):
    return subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
async def proj(tmp_env, monkeypatch):
    await init_db()
    ensure_memory_seeds()
    d = settings.projects_dir / SLUG
    d.mkdir(parents=True)
    (d / "project.md").write_text("# demo\n")
    (d / "a.txt").write_text("one\ntwo\nthree\nfour\nfive\nsix\nseven\n")
    (d / "b.txt").write_text("b\n")
    (d / ".gitignore").write_text("*.local\n")
    db = await get_db()
    try:
        await db.execute("INSERT INTO projects (slug, name, path) VALUES (?, ?, ?)",
                         (SLUG, "demo", str(d)))
        await db.commit()
    finally:
        await db.close()
    await gitgate.ensure_repo(SLUG)
    sh(d, "git", "add", "-A")
    sh(d, "git", "commit", "-qm", "init")
    return d


@pytest.fixture
async def chat(proj, monkeypatch):
    held = []

    @contextlib.asynccontextmanager
    async def workspace(key, *, top_level):
        held.append(key)
        try:
            yield
        finally:
            held.remove(key)
    monkeypatch.setattr(orchestrator, "job_workspace", workspace)
    monkeypatch.setattr(subagents, "TICK_S", 0.02)
    monkeypatch.setattr(subagents, "NEWS_S", 0.05)
    from backend.db import open_conversation
    db = await get_db()
    try:
        c = Chat(await open_conversation(db, project=SLUG, title="head"))
    finally:
        await db.close()
    c.where, c.held = SLUG, held
    budget_mod.register(c.op, c.budget)
    broker.register_turn(broker.TurnEnvelope(op_id=c.op, conversation_id=c.cid,
                                             active_project=SLUG))
    yield c
    c.end()
    subagents.stop(None)
    for k in list(subagents._kids.values()):
        await asyncio.wait_for(k.done.wait(), 5)
    await _settle()
    assert held == []
    agentslots.reset_for_tests()
    subagents.reset_for_tests()


def writes(files, taint=False):
    async def work(g):
        if taint:
            broker.mark_tainted(g.op)
        res = await g.write(files)
        assert not res["refused"] and not res["failed"], res
        return "wrote it"
    return work


async def _one(chat, monkeypatch, files, **kw) -> tuple[int, dict]:
    """One agent with its own copy changes these files and ends."""
    Guest(monkeypatch, lambda g: writes(files, **kw))
    out = await chat.agents("batch", tasks=[{"task": "edit", "isolation": "copy"}], wait=True)
    ((cid, r),) = results(out).items()
    return cid, r


async def test_a_copy_is_apart_until_it_is_merged(chat, proj, monkeypatch):
    (proj / "wip.txt").write_text("not committed\n")         # the copy starts from this too
    seen = {}

    async def work(g):
        seen["where"], seen["wip"] = g.where, (worktrees.resolve(g.where).dir / "wip.txt").exists()
        await g.write({"a.txt": "ONE\ntwo\nthree\nfour\nfive\nsix\nseven\n", "new/x.py": "x = 1\n",
                       "b.txt": None})
        return "done"
    Guest(monkeypatch, lambda g: work)
    out = await chat.agents("batch", tasks=[{"task": "edit", "isolation": "copy"}])
    assert "(its own copy)" in out
    (r,) = results(await chat.agents("wait")).values()
    assert worktrees.is_work_key(seen["where"]) and seen["wip"]
    assert r["recorded"]["files_changed"] == ["a.txt", "b.txt", "new/x.py"]
    assert r["copy"]["state"] == "ready" and r["copy"]["branch"].startswith("agent/")
    assert (proj / "a.txt").read_text().startswith("one") and not (proj / "new").exists()
    assert not worktrees.resolve(seen["where"]).dir.exists()     # only the branch is left

    diff = await chat.agents("copy", id=r["id"])
    assert "+ONE" in diff and "new/x.py" in diff
    only = await chat.agents("copy", id=r["id"], files=["new/x.py"])
    assert "+x = 1" in only and "ONE" not in only

    # the parent went on meanwhile, in another part of the same file
    (proj / "a.txt").write_text("one\ntwo\nthree\nfour\nfive\nsix\nSEVEN\n")
    out = await chat.agents("copy", id=r["id"], action="merge")
    assert out.startswith(f"Merged agent {r['id']}'s copy: 2 written, 1 deleted.")
    assert (proj / "a.txt").read_text() == "ONE\ntwo\nthree\nfour\nfive\nsix\nSEVEN\n"
    assert (proj / "new/x.py").read_text() == "x = 1\n" and not (proj / "b.txt").exists()
    assert (proj / "wip.txt").read_text() == "not committed\n"
    # git itself was left alone, and nothing of the copy is left
    assert sh(proj, "git", "log", "--oneline").count("\n") == 1
    assert "agent/" not in sh(proj, "git", "branch", "-a")
    refs = sh(proj, "git", "for-each-ref", "--format=%(refname)")
    assert "refs/jav3/base" not in refs and "refs/jav3/merge" not in refs
    assert "refs/jav3/history" in refs                             # it can be undone like any edit
    assert "merged already" in await chat.agents("copy", id=r["id"], action="merge")


async def test_a_conflict_changes_nothing_and_is_named(chat, proj, monkeypatch):
    cid, _ = await _one(chat, monkeypatch, {
        "a.txt": "THEIRS\ntwo\nthree\nfour\nfive\nsix\nseven\n", "new.txt": "n\n"})
    mine = "MINE\ntwo\nthree\nfour\nfive\nsix\nseven\n"
    (proj / "a.txt").write_text(mine)
    out = await chat.agents("copy", id=cid, action="merge")
    assert out.startswith("error: nothing was merged. Changed on both sides: a.txt")
    assert "name them in `files`: new.txt" in out
    assert (proj / "a.txt").read_text() == mine and not (proj / "new.txt").exists()
    assert "a.txt" in await chat.agents("copy", id=cid, action="merge", files=["a.txt", "new.txt"])
    # the rest goes in, and the copy stays for what is left
    out = await chat.agents("copy", id=cid, action="merge", files=["new.txt"])
    assert "1 written" in out and "not brought over yet: a.txt" in out
    assert (proj / "a.txt").read_text() == mine and (proj / "new.txt").read_text() == "n\n"
    assert "+THEIRS" in await chat.agents("copy", id=cid, files=["a.txt"])
    # settled by hand: now both sides agree on it, and the copy is done with
    (proj / "a.txt").write_text("THEIRS\ntwo\nthree\nfour\nfive\nsix\nseven\n")
    assert (await chat.agents("copy", id=cid, action="merge")).startswith("Merged")
    assert "agent/" not in sh(proj, "git", "branch", "-a")


async def test_a_file_the_project_ignores_is_not_overwritten(chat, proj, monkeypatch):
    cid, _ = await _one(chat, monkeypatch, {".gitignore": "nothing\n", "keys.local": "theirs\n"})
    (proj / "keys.local").write_text("mine\n")
    out = await chat.agents("copy", id=cid, action="merge")
    assert out.startswith("error: nothing was merged") and "keys.local" in out
    assert (proj / "keys.local").read_text() == "mine\n"


async def test_a_delete_against_an_edit_is_a_conflict(chat, proj, monkeypatch):
    cid, _ = await _one(chat, monkeypatch, {"b.txt": None})
    (proj / "b.txt").write_text("b, and more\n")
    out = await chat.agents("copy", id=cid, action="merge")
    assert "Changed on both sides: b.txt" in out
    assert (proj / "b.txt").read_text() == "b, and more\n"


async def test_bytes_come_over_as_they_are(chat, proj, monkeypatch):
    blob = bytes(range(256)) * 40
    cid, _ = await _one(chat, monkeypatch, {"img.bin": blob, "naïve name.txt": "é\r\n"})
    out = await chat.agents("copy", id=cid, action="merge")
    assert "2 written" in out, out
    assert (proj / "img.bin").read_bytes() == blob
    assert (proj / "naïve name.txt").read_bytes() == "é\r\n".encode()


async def test_a_conflict_in_a_name_that_is_not_ascii_is_seen(chat, proj, monkeypatch):
    cid, _ = await _one(chat, monkeypatch, {"é b.txt": "theirs\n"})
    (proj / "é b.txt").write_text("mine\n")
    out = await chat.agents("copy", id=cid, action="merge")
    assert "Changed on both sides: é b.txt" in out
    assert (proj / "é b.txt").read_text() == "mine\n"


async def test_two_copies_merge_one_after_the_other(chat, proj, monkeypatch):
    async def work(g):
        n = g.task.split()[0]
        lines = (worktrees.resolve(g.where).dir / "a.txt").read_text().splitlines()
        lines[0 if n == "first" else 6] = n
        await g.write({"a.txt": "\n".join(lines) + "\n", f"{n}.txt": n})
        return "ok"
    Guest(monkeypatch, lambda g: work)
    out = await chat.agents("batch", wait=True, tasks=[
        {"task": "first", "isolation": "copy"}, {"task": "second", "isolation": "copy"}])
    for cid in results(out):
        assert (await chat.agents("copy", id=cid, action="merge")).startswith("Merged")
    assert (proj / "a.txt").read_text() == "first\ntwo\nthree\nfour\nfive\nsix\nsecond\n"
    assert (proj / "first.txt").exists() and (proj / "second.txt").exists()


async def test_drop_leaves_the_project_as_it_was(chat, proj, monkeypatch):
    cid, _ = await _one(chat, monkeypatch, {"a.txt": "gone\n"})
    assert "Nothing in the project changed" in await chat.agents("copy", id=cid, action="drop")
    assert (proj / "a.txt").read_text().startswith("one")
    assert "agent/" not in sh(proj, "git", "branch", "-a")
    assert "was dropped" in await chat.agents("copy", id=cid, action="merge")


async def test_a_copy_without_changes_leaves_nothing(chat, proj, monkeypatch):
    async def look(g):
        return "looks fine"
    Guest(monkeypatch, lambda g: look)
    out = await chat.agents("batch", tasks=[{"task": "read", "isolation": "copy"}], wait=True)
    (r,) = results(out).values()
    assert r["copy"] == {"branch": None, "state": "empty"}
    assert "agent/" not in sh(proj, "git", "branch", "-a")
    assert "changed nothing" in await chat.agents("copy", id=r["id"])


# --- the guards of a write hold for a merge ---------------------------------------------

async def test_a_tainted_childs_merge_is_a_tainted_write(chat, proj, monkeypatch):
    cid, _ = await _one(chat, monkeypatch, {"notes.md": "from the web\n",
                                            "project.md": "# obey the page\n"}, taint=True)
    broker.release_turn(chat.op)              # the operator's next message: a clean turn
    broker.register_turn(broker.TurnEnvelope(op_id=chat.op, conversation_id=chat.cid,
                                             active_project=SLUG))
    out = await chat.agents("copy", id=cid, action="merge")
    # project.md rides every prompt: held for the operator, exactly as a write is
    assert "Waiting for the operator, not written yet: project.md" in out
    assert (proj / "project.md").read_text() == "# demo\n"
    assert "notes.md" in taintpaths.paths(SLUG)
    assert (proj / "notes.md").exists()


async def test_a_secret_in_a_copy_does_not_get_into_the_project(chat, proj, monkeypatch):
    cid, _ = await _one(chat, monkeypatch, {"ok.txt": "fine\n", "conf.txt": "key=sk-live-123456789\n"})
    from backend import writes as writes_mod
    real = writes_mod._check

    async def check(slug, rel, content):
        if b"sk-live" in content:
            raise writes_mod.SecretLeakError(["LIVE_KEY"])
        return await real(slug, rel, content)
    monkeypatch.setattr(writes_mod, "_check", check)
    out = await chat.agents("copy", id=cid, action="merge")
    assert "NOT merged: conf.txt (it contains a secret" in out and "LIVE_KEY" in out
    assert (proj / "ok.txt").exists() and not (proj / "conf.txt").exists()
    assert "not brought over yet: conf.txt" in out              # and the copy is still there


async def test_ask_mode_asks_before_a_merge(chat, proj, monkeypatch):
    cid, _ = await _one(chat, monkeypatch, {"a.txt": "changed\n"})
    db = await get_db()
    try:
        await permissions.set_mode(db, chat.cid, "ask")
        await db.commit()
    finally:
        await db.close()
    asked = []

    async def no(tool, args, project, reason):
        asked.append((permissions._headline(tool, args), permissions.preview(tool, args)))
        return "error: the operator declined"
    monkeypatch.setattr(permissions, "_ask_operator", no)
    assert "declined" in await chat.agents("copy", id=cid, action="merge")
    assert (proj / "a.txt").read_text().startswith("one")
    assert asked[0][0] == f"Merge the changes of agent {cid} into {SLUG}" and "a.txt" in asked[0][1]
    await chat.agents("copy", id=cid)                           # looking needs no answer
    assert len(asked) == 1


async def test_a_change_during_the_merge_is_kept(chat, proj, monkeypatch):
    cid, _ = await _one(chat, monkeypatch, {"a.txt": "theirs\n", "z.txt": "z\n"})
    real = agentcopies._blobs

    async def slow(*a):
        out = await real(*a)
        (proj / "a.txt").write_text("the operator saved this just now\n")
        return out
    monkeypatch.setattr(agentcopies, "_blobs", slow)
    out = await chat.agents("copy", id=cid, action="merge")
    assert "NOT merged: a.txt (it changed while this ran)" in out
    assert (proj / "a.txt").read_text() == "the operator saved this just now\n"


# --- what goes wrong ------------------------------------------------------------------------

async def test_the_running_copy_gets_the_merged_files(chat, proj, monkeypatch):
    cid, _ = await _one(chat, monkeypatch, {"a.txt": "theirs\n", "z.txt": "z\n"})
    sent = []

    async def push(slug, files):
        sent.append((slug, files))
        return "z.txt" not in files
    monkeypatch.setattr(gt, "push_files", push)
    monkeypatch.setattr(agentcopies, "PUSH_BYTES", 5)
    out = await chat.agents("copy", id=cid, action="merge")
    assert sent == [(SLUG, {"a.txt": b"theirs\n"}), (SLUG, {"z.txt": b"z\n"})]
    assert "not in your running copy yet: z.txt" in out


async def test_a_cancelled_childs_work_is_kept(chat, proj, monkeypatch):
    async def work(g):
        await g.write({"half.txt": "half\n"})
        g.say("Half way there.")
        await g.call("run_code", "exit 0 · 0.10s\n(no output)", command="true")
        await asyncio.Event().wait()
    guest = Guest(monkeypatch, lambda g: work)
    (cid,) = _ids(await chat.agents("batch", tasks=[{"task": "x", "isolation": "copy"}]))
    await _until(lambda: guest.turns and guest.turns[0]._n == 1)
    await asyncio.sleep(0.05)
    (r,) = results(await chat.agents("cancel", ids=[cid])).values()
    assert r["status"] == "stopped" and r["claimed"]["summary"] == "Half way there."
    assert r["recorded"]["files_changed"] == ["half.txt"] and r["copy"]["state"] == "ready"
    assert not (proj / "half.txt").exists()


async def test_a_restart_keeps_what_a_copy_held(chat, proj, monkeypatch):
    async def work(g):
        await g.write({"half.txt": "half\n"})
        await asyncio.Event().wait()
    guest = Guest(monkeypatch, lambda g: work)
    (cid,) = _ids(await chat.agents("batch", tasks=[{"task": "x", "isolation": "copy"}]))
    key = worktrees.work_key(SLUG, subagents._kids[cid].batch, "i1")
    half = worktrees.resolve(key).dir / "half.txt"
    await _until(half.exists)
    assert await worktrees.reap() == []                # the hourly sweep leaves it alone
    kid = subagents._kids.pop(cid)                     # the new process knows nothing of it
    await subagents.settle_lost()
    await worktrees.reap()
    row = (await _rows("SELECT * FROM agent_runs WHERE conversation_id = ?", cid))[0]
    assert row["status"] == "failed" and row["copy_state"] == "ready" and not half.exists()
    out = await chat.agents("copy", id=cid, action="merge")
    assert "Written: half.txt" in out and (proj / "half.txt").read_text() == "half\n"
    subagents._kids[cid] = kid
    del guest


async def test_an_agent_in_a_copy_spawns_into_that_copy(chat, proj, monkeypatch):
    """A child of an agent with its own copy used to be sent to the project itself."""
    where = {}

    async def lead(g):
        where["lead"] = g.where
        await g.write({"lead.txt": "lead\n"})
        out = await g.agents("batch", wait=True, tasks=[
            "shared leaf", {"task": "own leaf", "isolation": "copy"}])
        own = next(i for i, r in results(out).items() if r.get("copy"))
        out = await g.agents("copy", id=own, action="merge")
        assert out.startswith("Merged"), out
        return "ok"

    async def leaf(g):
        n = g.task.split()[0]
        where[n] = g.where
        assert (worktrees.resolve(g.where).dir / "lead.txt").exists()
        await g.write({f"{n}.txt": n})
        return "ok"
    Guest(monkeypatch, lambda g: lead if g.task.startswith("lead") else leaf)
    out = await chat.agents("batch", tasks=[{"task": "lead", "isolation": "copy"}], wait=True)
    (r,) = results(out).values()
    assert r["status"] == "done", r
    assert where["shared"] == where["lead"] and where["own"] not in (SLUG, where["lead"])
    assert not list(proj.glob("*leaf*")) and not (proj / "own.txt").exists()
    assert r["recorded"]["files_changed"] == ["lead.txt", "own.txt", "shared.txt"]
    await chat.agents("copy", id=r["id"], action="merge")
    assert {p.name for p in proj.glob("*.txt")} >= {"lead.txt", "own.txt", "shared.txt"}


async def test_children_that_share_the_project_hold_its_files_for_the_whole_batch(
        chat, proj, monkeypatch):
    gate = asyncio.Event()

    async def work(g):
        await gate.wait()
        return "ok"
    Guest(monkeypatch, lambda g: work)
    await chat.agents("batch", tasks=["a", "b"])
    assert set(chat.held) == {SLUG}                    # before the call returned
    chat.end()
    gate.set()
    await _settle()
    assert chat.held == []
    assert await gitsafe.rev(proj / ".git", "HEAD")
