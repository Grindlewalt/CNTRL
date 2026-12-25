"""A batch child's own copy of the project: what it changed, and bringing it over.

A child started with isolation "copy" works in a copy (worktrees.py, the same
machinery a plan on branches uses) and never sees or touches the project's files.
When it ends, its changes are a commit on a local branch, agent/<batch>-i<n>, and
the copy's directory goes. The parent then looks at them (`diff`) and either brings
them over (`merge`) or throws them away (`drop`). Until it does, the branch stays:
a parent that ends, a restart or a deleted chat loses nothing.

A merge is a three-way one against the files as they are now, and it is all or
nothing over what it was asked to bring: where both sides changed the same lines it
changes no file and names them. It writes through writes.py like any agent's write
(path refusals, the secret scan, the diff gate, the hold on always-loaded files),
as tainted as the child that wrote the files, and it asks first where a write asks.
"""
from __future__ import annotations

import asyncio
import logging
import secrets as pysecrets
import sqlite3

from . import edithistory, gitgate, gitsafe, taintpaths, worktrees, writes

log = logging.getLogger("cntrl.agentcopies")

DIFF_CHARS = 9000
LISTED = 30
PUSH_BYTES = 3 << 20
_LINK = "120000"

_locks: dict[str, asyncio.Lock] = {}


async def bring_home(key: str | None) -> bool:
    """The host has every file the guest wrote in its copy of `key`. False = the
    guest holds writes that could not be fetched."""
    from . import orchestrator
    from .vm import guest_turn
    if not key or not guest_turn._ws_holds.get(key):
        return True
    return await orchestrator.flush_workspace(key)


def _base_ref(batch: str) -> str:
    return worktrees.BASE_PREFIX + worktrees.job_tag(batch)


async def base(where: str, slug: str, batch: str) -> str:
    """The commit the copies of a batch start from: `where` (the project, or the
    copy the parent itself works in) as it is now, uncommitted work included."""
    if not await bring_home(where):
        raise RuntimeError("your latest changes could not be fetched from the box")
    await gitgate.ensure_repo(slug)
    w = worktrees.resolve(where)
    ref = _base_ref(batch)
    if await gitsafe.rev(w.git_dir, ref):
        raise RuntimeError("the name of this batch is taken; try again")
    start = f"refs/heads/{w.branch}" if w.branch else "HEAD"
    sha = await gitsafe.snapshot(w.git_dir, w.dir, ref, "cntrl: base of agent copies",
                                 start=start)
    if sha is None:                    # nothing uncommitted: the tip itself
        sha = await gitsafe.rev(w.git_dir, start)
        await worktrees.set_ref(w.git_dir, ref, sha)
    return sha


async def create(slug: str, batch: str, key: str, base_sha: str) -> worktrees.Work:
    return await worktrees.create(slug, batch, worktrees.KEY_RE.match(key)["part"], base_sha)


async def finish(db, cid: int, key: str, base_sha: str) -> dict:
    """The child is done with its copy: its changes go on the branch and the
    directory goes. Returns {"files", "branch", "state"}."""
    w = worktrees.resolve(key)
    ref = f"refs/heads/{w.branch}"
    if w.dir.exists():
        await gitsafe.snapshot(w.git_dir, w.dir, ref, f"cntrl: agent {cid}", start=base_sha)
    tip = await gitsafe.rev(w.git_dir, ref)
    files = await worktrees.changed_files(w.git_dir, base_sha, tip) if tip else []
    state = "ready" if files else "empty"
    # the commit is made: only now may the directory go
    await worktrees.remove(key, delete_branch=not files)
    await _record(db, cid, state, tip if files else None)
    return {"files": files, "branch": w.branch if files else None, "state": state}


async def _record(db, cid: int, state: str, tip: str | None = None) -> None:
    await db.execute("UPDATE agent_runs SET copy_state = ?, copy_tip = COALESCE(?, copy_tip) "
                     "WHERE conversation_id = ?", (state, tip, cid))
    await db.commit()
    async with db.execute(
            "SELECT batch, copy_key, (SELECT COUNT(*) FROM agent_runs o WHERE o.batch = r.batch "
            "AND o.copy_state IN ('working', 'ready')) AS open FROM agent_runs r "
            "WHERE conversation_id = ?", (cid,)) as cur:
        r = await cur.fetchone()
    if r and r["copy_key"] and not r["open"]:      # the last of its batch: the base goes too
        w = worktrees.resolve(r["copy_key"])
        if w.git_dir.exists():
            await gitsafe.git(w.git_dir, "update-ref", "-d", _base_ref(r["batch"]))


async def working_keys() -> set[str]:
    """The copies whose changes are not on a branch yet (worktrees.reap keeps them)."""
    from .db import get_db
    db = await get_db()
    try:
        async with db.execute("SELECT copy_key FROM agent_runs "
                              "WHERE copy_state = 'working'") as cur:
            return {r["copy_key"] for r in await cur.fetchall()}
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):  # no agent has ever run here
            return set()
        raise
    finally:
        await db.close()


# --- what the parent does with one -----------------------------------------------------

def _names(paths) -> str:
    paths = list(paths)
    more = f" and {len(paths) - LISTED} more" if len(paths) > LISTED else ""
    return ", ".join(paths[:LISTED]) + more


async def diff(row, files: list[str] | None = None) -> str:
    w = worktrees.resolve(row["copy_key"])
    a, b = row["copy_base"], row["copy_tip"]
    only = ["--", *(f":(literal){f}" for f in files)] if files else []
    _, stat, _ = await gitsafe.git(w.git_dir, "diff", "--no-ext-diff", "--no-textconv",
                                   "--stat=100", a, b, *only, check=True)
    _, text, _ = await gitsafe.git(w.git_dir, "diff", "--no-ext-diff", "--no-textconv",
                                   a, b, *only, check=True)
    if not text.strip():
        return "No changes" + (" in those files." if files else ".")
    if len(stat) > DIFF_CHARS // 3:
        stat = stat[:DIFF_CHARS // 3] + "\n...\n"
    out = f"{stat}\n{text}"
    if len(out) > DIFF_CHARS:
        out = (out[:DIFF_CHARS] + f"\n...(cut: {len(out):,} characters in all; name some "
               "`files` to see only those)")
    return out


async def summary(row, files: list[str] | None = None) -> str:
    """The changed files, one line each, for the operator who is asked about a merge."""
    w = worktrees.resolve(row["copy_key"])
    _, out, _ = await gitsafe.git(w.git_dir, "diff", "--no-ext-diff", "--no-textconv",
                                  "--stat=100", row["copy_base"], row["copy_tip"],
                                  *(["--", *(f":(literal){f}" for f in files)] if files else []))
    return out.strip()[:1000]


async def _tree(git_dir, tree: str, paths: list[str]) -> dict[str, tuple[str, str]]:
    """path -> (mode, blob) for the ones that are in the tree."""
    want, out = set(paths), {}
    _, text, _ = await gitsafe.git(git_dir, "ls-tree", "-r", "-z", tree, check=True)
    for ln in text.split("\0"):
        meta, _, path = ln.partition("\t")
        if path in want:
            mode, _, sha = meta.split(" ")
            out[path] = (mode, sha)
    return out


async def _blobs(git_dir, shas: list[str]) -> dict[str, bytes]:
    """The bytes of these blobs (gitsafe.git decodes, and a file need not be text)."""
    if not shas:
        return {}
    proc = await asyncio.create_subprocess_exec(
        "git", *gitsafe.HARDEN, f"--git-dir={git_dir}", "cat-file", "--batch",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=gitsafe._env(None))
    out, err = await proc.communicate("".join(s + "\n" for s in shas).encode())
    if proc.returncode != 0:
        raise gitsafe.GitError(f"git cat-file failed: {err.decode(errors='replace')[:300]}")
    got, at = {}, 0
    for s in shas:
        end = out.index(b"\n", at)
        head = out[at:end].split()
        if len(head) != 3:
            raise gitsafe.GitError(f"no blob {s}")
        size = int(head[2])
        got[s] = out[end + 1:end + 1 + size]
        at = end + 1 + size + 1
    return got


def _on_disk(root, rel: str) -> bytes | None:
    p = root / rel
    if p.is_symlink():
        raise ValueError(f"{rel} is a link")
    return p.read_bytes() if p.is_file() else None


async def _now(w: worktrees.Work, base_sha: str) -> str:
    """A commit of the target as it is now, on top of the base the copy started
    from, so git finds that base as the two sides' common ancestor."""
    ref = f"refs/jav3/merge/{pysecrets.token_hex(6)}"
    try:
        return await gitsafe.snapshot(w.git_dir, w.dir, ref, "cntrl: merge target",
                                      start=base_sha) or base_sha
    finally:
        await gitsafe.git(w.git_dir, "update-ref", "-d", ref)


async def merge(db, row, into: str, files: list[str] | None = None, *,
                tainted: bool, op: str | None) -> str:
    """Bring a copy's changes into `into` (the project, or the caller's own copy)."""
    async with _locks.setdefault(into, asyncio.Lock()):
        return await _merge(db, row, into, files, tainted, op)


async def _merge(db, row, into: str, files: list[str] | None, tainted: bool,
                 op: str | None) -> str:
    from fastapi import HTTPException

    from .vm.guest_turn import push_files
    cid = row["conversation_id"]
    if not await bring_home(into):
        return ("error: nothing was merged: your own latest changes could not be fetched "
                "from the box. Try again.")
    w = worktrees.resolve(into)
    for _ in range(3):
        ours = await _now(w, row["copy_base"])
        tree, conflicts = await worktrees.merge_tree(w.git_dir, ours, row["copy_tip"])
        changed = await worktrees.changed_files(w.git_dir, ours, tree)
        theirs = await _tree(w.git_dir, tree, changed)
        before = await _tree(w.git_dir, ours, changed)
        try:
            disk = {p: await asyncio.to_thread(_on_disk, w.dir, p) for p in changed}
        except (OSError, ValueError) as e:
            return f"error: nothing was merged: {e}"
        # a file git was told to ignore is not in the snapshot, and is somebody's
        conflicts += [p for p in changed if disk[p] is not None and p not in before
                      and p not in conflicts]
        if await gitsafe.tree_of(w.git_dir, w.dir, row["copy_base"]) == \
                await _tree_id(w.git_dir, ours):
            break                      # what was read is what was merged
    else:
        return "error: nothing was merged: the project's files keep changing. Try again."
    if files is not None:
        unknown = [f for f in files if f not in changed and f not in conflicts]
        if unknown:
            has = await worktrees.changed_files(w.git_dir, row["copy_base"], row["copy_tip"])
            stray = [f for f in unknown if f not in has]
            if stray:
                return (f"error: nothing was merged: the copy has no change to {_names(stray)}. "
                        f"It changed: {_names(has)}")
    clash = [p for p in conflicts if files is None or p in files]
    if clash:
        rest = [p for p in changed if p not in conflicts]
        return ("error: nothing was merged. Changed on both sides: " + _names(clash)
                + (f". These merge cleanly, name them in `files`: {_names(rest)}" if rest else "")
                + ". Bring the others over by hand: do \"diff\" shows the agent's version.")
    todo = [p for p in changed if p not in conflicts and (files is None or p in files)]
    odd = [p for p in todo if p in theirs and not theirs[p][0].startswith("100")]
    todo = [p for p in todo if p not in odd]
    data = await _blobs(w.git_dir, [theirs[p][1] for p in todo if p in theirs])
    res = {"applied": [], "deleted": []}
    held, refused = [], {p: "a link" if theirs[p][0] == _LINK else "not a file" for p in odd}
    for p in [p for p in todo if p not in theirs and p not in before]:
        refused[p] = "its name is not readable text"
        todo.remove(p)
    flagged: list[str] = []
    for p in sorted(todo, key=lambda p: p not in theirs):       # deletions last
        try:
            if await asyncio.to_thread(_on_disk, w.dir, p) != disk[p]:
                refused[p] = "it changed while this ran"
            elif p in theirs:
                triggers, was_held = await writes.apply_write_gated(
                    into, p, data[theirs[p][1]], tainted=tainted)
                (held if was_held else res["applied"]).append(p)
                flagged += [p] if triggers else []
            elif refused:
                refused[p] = "a deletion waits while another file of the merge is refused"
            else:
                await writes.apply_delete(into, p, tainted=tainted)
                res["deleted"].append(p)
        except writes.SecretLeakError as e:
            refused[p] = f"it contains a secret ({', '.join(e.names)})"
        except FileNotFoundError:
            pass                       # already gone
        except (ValueError, HTTPException, OSError) as e:
            refused[p] = str(getattr(e, "detail", None) or e) or type(e).__name__
    for key in {into, worktrees.project_of(into)}:
        taintpaths.record(key, res["applied"], tainted)
        if res["deleted"] and key == into:
            taintpaths.record(key, res["deleted"], False)
    if res["applied"] or res["deleted"]:
        await edithistory.after_apply(into, op, res, f"merged from agent {cid}")
    stale = await _push(push_files, into, {p: data[theirs[p][1]] for p in res["applied"]})
    left = [p for p in await worktrees.changed_files(
        w.git_dir, await _now(w, row["copy_base"]), tree) if p not in held] \
        if files is not None or refused else []
    out = [f"Merged agent {cid}'s copy: {len(res['applied'])} written, "
           f"{len(res['deleted'])} deleted."]
    for label, what in (("Written", res["applied"]), ("Deleted", res["deleted"]),
                        ("Waiting for the operator, not written yet", held),
                        ("Flagged for the operator", flagged)):
        if what:
            out.append(f"{label}: {_names(what)}")
    if refused:
        out.append("NOT merged: " + "; ".join(f"{p} ({why})" for p, why in
                                              list(refused.items())[:LISTED]))
    if stale:
        out.append(f"On the server but not in your running copy yet: {_names(stale)}. Do not "
                   "edit those this turn.")
    if res["deleted"] and stale is not None:
        out.append("Files deleted here may still show in your running copy until your next turn.")
    if left:
        out.append(f"The copy stays; not brought over yet: {_names(left)}")
    else:
        await worktrees.remove(row["copy_key"])
        await _record(db, cid, "merged")
    return "\n".join(out)


async def _tree_id(git_dir, commit: str) -> str:
    _, out, _ = await gitsafe.git(git_dir, "rev-parse", f"{commit}^{{tree}}", check=True)
    return out.strip()


async def _push(push_files, into: str, files: dict[str, bytes]) -> list[str] | None:
    """The merged files into the caller's running copy, in loads the guest takes.
    Returns the ones it did not get, None when there is no running copy."""
    missed, load, size, live = [], {}, 0, False

    async def send() -> None:
        nonlocal load, size, live
        if load:
            ok = await push_files(into, load)
            live = live or ok is not None
            if ok is False:
                missed.extend(load)
        load, size = {}, 0

    for p, b in files.items():
        if load and size + len(b) > PUSH_BYTES:
            await send()
        load[p] = b
        size += len(b)
    await send()
    return missed if live or not files else None


async def drop(db, row) -> str:
    await worktrees.remove(row["copy_key"])
    await _record(db, row["conversation_id"], "dropped")
    return f"Dropped agent {row['conversation_id']}'s copy. Nothing in the project changed."
