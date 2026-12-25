from backend import plan as plan_mod
from backend import runtime
from backend.gitgate import flush_guest_writes
from backend.agent.tools.toolctx import require_project
from backend.writes import SecretLeakError


async def run(dump: str = "", files: list[str] | None = None, run: bool = True,
              models: list[dict] | None = None, title: str = "",
              isolation: str = "branches", items: list[dict] | None = None,
              check: str | None = None, concurrency: int = 0, review: bool = False) -> str:
    if runtime.ephemeral.get():
        # a plan is a persisted file and a team of recorded runs: exactly what
        # an incognito turn promises not to leave behind
        return "error: orchestrate is unavailable in an incognito chat — nothing it does would stay incognito."
    slug = await require_project()
    if items and models:
        return ("error: with items, put the model the operator named on the item itself "
                "(its `model`). Nothing was planned.")
    name = " ".join((title or "").split())[:80]
    rest = {"isolation": isolation, "check": check, "concurrency": concurrency, "review": review}
    if files:
        await flush_guest_writes(slug)      # the files it reads may be this turn's, still in the VM
    try:
        # validated before the planner runs: a model the operator named that
        # cannot run is theirs to hear about, not the default's to replace
        assigned = plan_mod.checked_models(models)
    except ValueError as e:
        return f"error: {e}. Nothing was planned."
    try:
        plan = (await plan_mod.plan_from_items(slug, items, title=name, dump=dump, **rest)
                if items else
                await plan_mod.plan_from_dump(slug, dump, files or [], models=assigned,
                                              title=name, **rest))
    except SecretLeakError as e:
        return f"error: refused — the dump contains a secret value ({e}). Remove it and retry."
    except (ValueError, RuntimeError) as e:
        return f"error: {e}"
    out_note = ("Each item works in its own copy on its own branch; the project's files do "
                "not change until the operator approves the one pull request filed at the end."
                if plan.get("isolation") == "branches" else "")
    out = [f"Plan '{plan['title']}' — {len(plan['items'])} items, up to "
           f"{plan['max_concurrent']} at once, saved to {slug}/.plan.json:",
           plan_mod.render_checklist(plan)]
    if out_note:
        out.append(out_note)
    notes = await plan_mod.creation_notes(slug, plan)   # what this host can do + plan warnings
    if notes:
        out.append(notes)
    if not run:
        out.append("Not started (run=false): the operator can edit it on the Plan panel "
                   "and press Run there.")
        return "\n".join(out)
    try:
        started = await plan_mod.start_run(slug)
    except RuntimeError as e:
        out.append(f"Not started: {e}")
        return "\n".join(out)
    out.append(f"Run started (job {started['job_id']}, head conversation "
               f"{started['root_id']}). It runs detached — tell the operator to follow "
               "it on the project's Plan panel; do not wait for it in this turn.")
    return "\n".join(out)
