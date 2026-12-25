"""nov2: orchestrator items on branches (docs/nov2-contract.md).

plan.py calls into here: the job's base, each item's start commit, what an item's copy
holds when it settles, and the integration step that merges the done items into one PR
branch (agent/orch-<job6>), runs a resolver for conflicts, and files the merge request.
Policy stays the project's; files follow the work key (worktrees.py)."""
from __future__ import annotations

import contextlib

from . import bus, gitsafe, plan_checks, worktrees


def on(plan: dict) -> bool:
    return plan.get("isolation") == "branches"


def key_for(slug: str, plan: dict, item_id: str) -> str:
    return worktrees.work_key(slug, plan["work_job"], item_id)


async def _request_status(rid) -> str | None:
    """What became of a filed merge request: pending, approved, rejected, or None."""
    if not rid:
        return None
    from .db import get_db
    db = await get_db()
    try:
        async with db.execute("SELECT status, error FROM git_requests WHERE id = ?", (rid,)) as cur:
            row = await cur.fetchone()
    finally:
        await db.close()
    if row is None:
        return None
    # "rejected" is also how a request a newer one replaced is closed
    return "replaced" if row["status"] == "rejected" and (
        row["error"] or "").startswith("replaced") else row["status"]


async def ensure_base(slug: str, plan: dict, job_id: str) -> None:
    """At job start (under the plan lock): the base commit, once per pull request. When
    the operator has decided the plan's last request, what runs next starts from the
    project as it is now and goes into a request of its own."""
    if not on(plan):
        return
    merge = plan.get("merge") or {}
    decided = await _request_status(merge.get("request_id"))
    if decided in ("approved", "rejected") and plan.get("base"):
        for it in plan["items"]:
            work = it.get("work") or {}
            if not work.get("sha"):
                continue
            if it["id"] in (merge.get("items") or {}):
                work["state"] = decided
            if decided == "rejected":
                # nothing of a rejected request comes back by itself, partial work that
                # was built on it included; its commit is still named here
                work["rejected_sha"], work["sha"] = work["sha"], None
        plan.setdefault("merged", []).append({**merge, "state": decided})
        plan["merge"] = plan["base"] = plan["work_job"] = None
    if plan.get("base") and plan.get("work_job"):
        return
    plan["work_job"] = job_id
    sha = await worktrees.base_snapshot(slug, job_id)
    plan["base"] = {"sha": sha, "dirty": worktrees.last_dirty.get(worktrees.job_tag(job_id), 0)}


async def start_commit(slug: str, plan: dict, deps: list[dict]) -> tuple[str, str]:
    """(commit the item's copy starts from, a note for its task or ""): the base merged
    with the branches of the items it depends on."""
    gd = worktrees.resolve(slug).git_dir
    cur = plan["base"]["sha"]
    # what runs after a request was filed builds on the merged branch, conflicts
    # settled and all, not on the project as it was before the plan
    cur = await _filed_tip(gd, plan) or cur
    done = [d for d in deps if (d.get("work") or {}).get("sha") and d["status"] == "done"]
    out: list[str] = []
    for d in done:
        sha = d["work"]["sha"]
        if await worktrees.is_ancestor(gd, sha, cur):
            continue
        if await worktrees.is_ancestor(gd, cur, sha):
            cur = sha
            continue
        tree, conflicts = await worktrees.merge_tree(gd, cur, sha)
        if conflicts:
            out.append(f"{d['id']} (in {', '.join(conflicts[:5])}; branch {d['work'].get('branch')})")
            continue
        cur = await worktrees.commit_tree(gd, tree, [cur, sha], f"cntrl: start of copy (with {d['id']})")
    gone = [d["id"] for d in deps if (d.get("work") or {}).get("rejected_sha")
            and not d["work"].get("sha")]
    notes = []
    if out:
        notes.append("Note: the branches of the items you build on conflict with each other. Your "
                     f"copy holds the others' work, but not that of {'; '.join(out)}. Do not rely "
                     "on it being there; the merge at the end settles it.")
    if gone:
        notes.append("Note: the operator rejected the pull request that held the work of "
                     f"{', '.join(gone)}, so it is not in your copy. Do not rely on it.")
    return cur, "\n".join(notes)


async def _filed_tip(gd, plan: dict) -> str | None:
    """The merged branch of the plan's filed request, while every item in it still
    counts (one that was reset since takes its old work out again)."""
    had, _ = _taken(plan)
    sha = (plan.get("merge") or {}).get("sha")
    if had and sha and set(had) <= {it["id"] for it in _mergeable(plan)} \
            and await gitsafe.rev(gd, sha):
        return sha
    return None


async def prepare(slug: str, plan: dict, it: dict,
                  deps: list[dict]) -> tuple[worktrees.Work, dict, str]:
    """The item's copy, ready for an attempt -> (copy, its work record, a note for the
    task). A first attempt starts from `start_commit`. A retry keeps what it wrote and
    gets whatever was done since: by its dependencies, and for an item the merge step
    had to leave out the merged branch, so it settles the conflict in its own copy."""
    start, note = await start_commit(slug, plan, deps)
    old = it.get("work") or {}
    job = plan["work_job"]
    key = worktrees.work_key(slug, job, it["id"])
    w = worktrees.resolve(key)
    had = await gitsafe.rev(w.git_dir, f"refs/heads/{w.branch}")
    # its copy went with an earlier request (or was cleaned up), its commit did not
    carry = old.get("sha") if not had and old.get("sha") \
        and await gitsafe.rev(w.git_dir, old["sha"]) else None
    w = await worktrees.create(slug, job, it["id"], had or carry or start)
    marked: list[str] = []
    if had or carry:
        marked = await worktrees.bring_in(key, [start], f"cntrl {it['id']}: newer work came in")
        # markers an earlier attempt was told about and left stay on the list
        marked += [p for p in plan_checks.unresolved(key, old.get("merging")) if p not in marked]
    _carry_taint(slug, key, deps, plan)
    if marked:
        note = (note + "\n" if note else "") + (
            "Work that others did since your last attempt was merged into your copy and "
            f"conflicts with yours in {', '.join(marked[:12])}. Those files hold <<<<<<<, ======= "
            "and >>>>>>> markers: settle them first, keeping what both sides meant.")
    work = {k: v for k, v in old.items() if k not in ("conflict_with", "rejected_sha")}
    work.update(key=key, branch=w.branch, state="running", start=start, merging=marked)
    return w, work, note


def _carry_taint(slug: str, key: str, deps: list[dict], plan: dict) -> None:
    """A file a tainted turn wrote stays marked when a dependency's branch brings it into
    this copy: the ledger is per copy (backend/taintpaths.py), the bytes are the same."""
    from . import taintpaths
    del slug
    keys = [(d.get("work") or {}).get("key") for d in deps]
    keys.append((plan.get("merge") or {}).get("key"))
    paths = [p for k in keys if k and k != key for p in taintpaths.paths(k)]
    if paths:
        taintpaths.record(key, paths, True)


def task_note(w: worktrees.Work, extra: str) -> str:
    return (f"\n# Your copy\nYou work in your own copy of the project (branch {w.branch}); other "
            "agents' changes are not visible here. The operator reviews one pull request at the "
            "end, so just do your item." + (f"\n{extra}" if extra else ""))


async def finish_item(slug: str, plan_job: str, key: str) -> dict:
    """The copy's state after an attempt: everything on the branch, how much changed.
    `error` says why the files could not be saved there (see secure)."""
    w = worktrees.resolve(key)
    ref = f"refs/heads/{w.branch}"
    base = await gitsafe.rev(w.git_dir, ref)
    error = None
    try:
        await gitsafe.snapshot(w.git_dir, w.dir, ref, f"cntrl {w.part}: end of attempt",
                               start=base)
    except Exception as e:  # noqa: BLE001 — recorded as it stands, and said
        error = f"{type(e).__name__}: {e}"[:300]
    sha = await gitsafe.rev(w.git_dir, ref)
    return {"key": key, "branch": w.branch, "sha": sha, "state": "running", "error": error}


async def secure(slug: str, plan: dict, it: dict, m: dict) -> None:
    """After _settle (under the plan lock): a "done" stands only when the item's files are
    on its branch, because the pull request is made from the branches. When the end of
    the attempt could not save or record them, do it now; if that fails too, the item is
    failed with the reason instead of going missing from the request."""
    if it["status"] == "done" and on(plan) and plan.get("work_job"):
        work = it.get("work") or {}
        if work.get("error") or not work.get("sha") or m.get("unrecorded"):
            try:
                await catch_up(slug, plan, it)
                error = (it.get("work") or {}).get("error")
            except Exception as e:  # noqa: BLE001 — the same answer either way
                error = f"{type(e).__name__}: {e}"[:300]
            if error:
                it["status"] = "failed"
                it["last_error"] = ("it finished, but its files could not be saved to its branch: "
                                    f"{error}. They are still in its copy ../{work.get('key')}/")
    await mark(plan, it)


async def catch_up(slug: str, plan: dict, it: dict) -> None:
    """Before an item is accepted without a run (under the plan lock): its record holds
    what its copy holds. An attempt a restart cut off never wrote one."""
    if not on(plan) or not plan.get("work_job"):
        return
    key = key_for(slug, plan, it["id"])
    if worktrees.resolve(key).dir.is_dir():
        it["work"] = {**(it.get("work") or {}), **await finish_item(slug, plan["work_job"], key)}


async def mark(plan: dict, it: dict) -> None:
    """After _settle (under the plan lock): the item's work record follows its status."""
    work = it.get("work")
    if not work:
        return
    st = {"done": "done", "todo": "running", "running": "running"}.get(it["status"], "failed")
    work["state"] = st if work.get("state") not in ("merged", "resolved", "conflict") else work["state"]
    if work.get("sha") and plan.get("base"):
        # its own changes: from where its copy started, not what its dependencies did
        gd = worktrees.resolve(work["key"]).git_dir
        work["files"] = len(await worktrees.changed_files(
            gd, work.get("start") or plan["base"]["sha"], work["sha"]))
    if st == "done" and "order" not in work:
        work["order"] = 1 + max([(x.get("work") or {}).get("order", 0) for x in plan["items"]] + [0])


FILED = ("filed", "conflict")          # merge states with a request behind them


def _mergeable(plan: dict) -> list[dict]:
    """The done items whose work goes into the plan's current request, in the order they
    finished. What an approved request took in is in the project already."""
    # a reviewer changes nothing: what its copy gathered while it looked stays out
    return sorted((it for it in plan["items"] if it["status"] == "done"
                   and (it.get("work") or {}).get("sha") and not it.get("reviews")
                   and it["work"].get("state") not in ("approved", "rejected")),
                  key=lambda i: (i["work"].get("order", 0), i["id"]))


def _taken(plan: dict) -> tuple[dict, dict]:
    """({item: commit} the last request holds, {item: commit} it had to leave out)."""
    m = plan.get("merge") or {}
    if m.get("state") not in FILED:
        return {}, {}
    if "items" in m:
        return m["items"], m.get("left_out") or {}
    ins, outs = {}, {}                    # a record from before the lists were kept
    for it in plan["items"]:
        w = it.get("work") or {}
        if w.get("state") in ("merged", "resolved"):
            ins[it["id"]] = w.get("sha")
        elif w.get("state") == "conflict":
            outs[it["id"]] = w.get("sha")
    return ins, outs


def unfiled(plan: dict) -> list[dict]:
    """Done items whose work no pull request holds yet: accepted or finished after the
    request was filed, or the filing itself did not get through."""
    if not on(plan) or not plan.get("work_job"):
        return []
    ins, outs = _taken(plan)
    return [it for it in _mergeable(plan)
            if it["work"]["sha"] not in (ins.get(it["id"]), outs.get(it["id"]))]


def _pr_note(plan: dict) -> str:
    m = plan.get("merge") or {}
    tests = plan_checks.line(m.get("check"))
    tests = f"\nTests on the merged branch: {tests}." if tests else ""
    if (m.get("check") or {}).get("ok") is False:
        tests += (" The request says so. An item added now starts from the merged branch and "
                  "can fix it; its work goes into a new request that replaces this one.")
    if m.get("state") == "filed":
        return ("\n\nThe work is filed as one pull request for the operator "
                f"(branch {m.get('branch')}, request {m.get('request_id')}). The project is "
                f"unchanged until it is approved.{tests}")
    if m.get("state") == "conflict":
        return ("\n\nSome items conflicted and could not be resolved "
                f"({', '.join(m.get('left_out') or {}) or 'see the items'}); the pull request was "
                f"filed without them. The project is unchanged until it is approved.{tests}\n"
                "plan_fix retry on such an item gives it the merged branch to settle the "
                "conflict in its own copy.")
    if m.get("state") == "failed":
        return ("\n\nThe items' branches could not be merged into a pull request "
                f"({m.get('error')}). Nothing is lost: every item's work is on its branch, and "
                "the next run tries again.")
    return ""


async def _resolve_conflict(slug: str, plan: dict, job_id: str, root_id: int, tip: str,
                            tree: str, conflicts: list[str], a: dict, b_title: str,
                            agents_run, plan_mod) -> str | None:
    """Run one resolver item on the merge copy. Returns the resolved tree or None."""
    wj = plan["work_job"]
    key = worktrees.work_key(slug, wj, "merge")
    await worktrees.remove(key, delete_branch=False)
    w = await worktrees.create(slug, wj, "merge", tip)
    await worktrees.reset_copy(key, tree)
    fake = {"id": "merge", "title": "resolve merge conflicts", "assignee": None, "model": None}
    agent = plan_mod._item_agent(plan, fake)
    task = (f"[merge] Resolve the conflict markers in {', '.join(conflicts)} between "
            f"\"{a['title']}\" and \"{b_title}\", keeping both intents. Run the tests if there "
            "are any. Remove every <<<<<<<, ======= and >>>>>>> marker, then call plan_report "
            f"with status done.{task_note(w, '')}")
    from . import orchestrator
    async with orchestrator.job_workspace(key, top_level=True):
        res = await agents_run._run_headless(
            agent, task, active=slug, job_id=job_id, title="[merge] resolve conflicts",
            extra_tools=("plan_report",), work_key=key)
    del res
    if plan_checks.unresolved(key, conflicts):
        return None
    return await gitsafe.tree_of(w.git_dir, w.dir, tip)


async def _test_merged(plan: dict, key: str, tip: str) -> dict | None:
    """The project's tests on the merged branch, in the merge copy's own box workspace,
    before the operator is asked. None when there is no test command to run."""
    from . import orchestrator
    w = await worktrees.create(worktrees.project_of(key), plan["work_job"], "merge", tip)
    await worktrees.reset_copy(key, tip)
    command = plan.get("check")
    if command is None:
        command = plan_checks.detect(w.dir)
    if not command:
        return None
    res = None
    try:
        async with orchestrator.job_workspace(key, top_level=True):
            res = await plan_checks.run(key, command)
    except Exception as e:  # noqa: BLE001 — no box is no reason to keep the work from the operator
        res = res or plan_checks.not_run(command, f"{type(e).__name__}: {e}")
    return res


def _pr_text(plan: dict, included: list, done: list, left_out: list, check: dict | None) -> str:
    """The request's text: what is in it, what is not, and what the tests said. The first
    line is its title (and the merge commit's), so a red test run shows there too."""
    red = bool(check) and check["ok"] is False
    lines = [f"{plan['title']}: {len(included)} of {len(done)} done item(s) merged"
             + (f"; left out (conflict): {', '.join(left_out)}" if left_out else "")
             + ("; tests FAILED" if red else "")]
    if check:
        lines += ["", f"Tests on the merged branch: {plan_checks.line(check)}."]
        if red and (check.get("output") or "").strip():
            lines += ["```", check["output"].strip()[-plan_checks.KEPT_OUTPUT:], "```"]
    else:
        lines += ["", "Tests on the merged branch: none were run (the project has no test "
                      "command CNTRL knows, and the plan names none)."]
    proven = [it["id"] for it in included if (it.get("check_result") or {}).get("ok")]
    if proven:
        lines.append(f"Passed a check of their own: {', '.join(proven)}.")
    rest = [it for it in plan["items"] if it["status"] not in ("done", "skipped")]
    if rest:
        lines += ["", "Not finished, so not in this request:"]
        lines += [f"- {it['id']} {it['title']} ({it['status']})" for it in rest[:30]]
        if len(rest) > 30:
            lines.append(f"- and {len(rest) - 30} more")
    return "\n".join(lines)


async def integrate(slug: str, job_id: str, root_id: int, plan_mod) -> None:
    """Merge the done items' branches into agent/orch-<job6>, run the project's tests on
    the result and file the PR. Work that came after a request was filed (an item
    accepted, retried or added) goes on top of it, into a new request that replaces it:
    the operator approves exactly what a request showed."""
    from . import agents_run, gitgate
    plan = plan_mod.load(slug)
    if not plan or not on(plan) or not plan.get("base") or not unfiled(plan):
        return
    done = _mergeable(plan)
    wj = plan["work_job"]
    gd = worktrees.resolve(slug).git_dir
    branch = worktrees.branch_for(worktrees.job_tag(wj), "merge")
    ref = f"refs/heads/{branch}"
    base = plan["base"]["sha"]
    tip = await _filed_tip(gd, plan) or base      # what was merged and resolved stays so
    merge = {"branch": branch, "key": worktrees.work_key(slug, wj, "merge"), "sha": tip,
             "state": "merging", "files": 0, "request_id": None, "conflicts": []}
    results: dict[str, dict] = {}

    async def save(**kw):
        merge.update(kw)
        async with plan_mod.edit(slug) as p:
            p["merge"] = dict(merge)
            for iid, upd in results.items():
                cur = plan_mod.index(p).get(iid)
                if cur and cur.get("work"):
                    cur["work"].update(upd)

    def status(s: str) -> None:
        bus.publish(job_id, {"type": "node_status", "node_id": root_id, "status": s})

    status("merging")
    try:
        # the request that waits now is about to be out of date, and the steps below write
        # its branch: it is withdrawn first, so nothing it did not show can be approved
        await gitgate.withdraw_merge_request(slug, wj)
        await save()
        included: list[dict] = []
        for it in done:
            sha = it["work"]["sha"]
            if await worktrees.is_ancestor(gd, sha, tip):
                if it["work"].get("state") != "resolved":
                    results[it["id"]] = {"state": "merged"}
                included.append(it)
                continue
            if await worktrees.is_ancestor(gd, tip, sha):
                tip = sha
                results[it["id"]] = {"state": "merged"}
                included.append(it)
                continue
            tree, conflicts = await worktrees.merge_tree(gd, tip, sha)
            if not conflicts:
                tip = await worktrees.commit_tree(gd, tree, [tip, sha], f"cntrl: merge {it['title']}")
                results[it["id"]] = {"state": "merged"}
                included.append(it)
                continue
            merge["conflicts"] = conflicts
            await save(state="resolving")
            status("resolving")
            before = included[-1]["title"] if included else "the earlier work"
            why = "the resolver left conflict markers"
            try:
                rtree = await _resolve_conflict(slug, plan, job_id, root_id, tip, tree, conflicts,
                                                it, before, agents_run, plan_mod)
            except Exception as e:  # noqa: BLE001 — a failed resolver is a conflict left out
                rtree, why = None, f"{type(e).__name__}: {e}"[:200]
            if rtree:
                tip = await worktrees.commit_tree(gd, rtree, [tip, sha],
                                                  f"cntrl: merge {it['title']} (conflicts resolved)")
                results[it["id"]] = {"state": "resolved"}
                included.append(it)
            else:
                results[it["id"]] = {"state": "conflict", "conflict_with": conflicts,
                                     "conflict_why": why}
                bus.publish(job_id, {"type": "error", "node_id": root_id, "message":
                                     f"could not resolve the conflict in {', '.join(conflicts)}: {why}"})
            await save(state="merging")
        left_out = [i for i, r in results.items() if r["state"] == "conflict"]
        shas = {it["id"]: it["work"]["sha"] for it in done}
        await save(sha=tip, files=len(await worktrees.changed_files(gd, base, tip)),
                   items={it["id"]: shas[it["id"]] for it in included},
                   left_out={i: shas[i] for i in left_out})
        status("testing")
        check = await _test_merged(plan, merge["key"], tip)
        await worktrees.set_ref(gd, ref, tip)       # last: a run in the merge copy moves it
        parts = [{"item": it["id"], "title": it["title"], "branch": it["work"]["branch"],
                  "sha": it["work"]["sha"], "files": it["work"].get("files", 0),
                  "state": results.get(it["id"], {}).get("state", it["work"].get("state"))}
                 for it in done]
        req = await gitgate.create_merge_request(
            slug, job_id=wj, branch=branch, base_sha=base, parts=parts,
            summary=_pr_text(plan_mod.load(slug) or plan, included, done, left_out, check),
            conversation_id=root_id)
    except Exception as e:
        await save(state="failed", error=f"{type(e).__name__}: {e}"[:300])
        raise
    # a conflict the resolver could not settle: filed without those items, and says so
    await save(state="conflict" if left_out else "filed", request_id=(req or {}).get("id"),
               check=plan_checks.kept(check) if check else None)
    status("filed")


@contextlib.asynccontextmanager
async def nothing():
    yield
