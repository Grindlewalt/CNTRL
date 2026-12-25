---
name: orchestrate
description: Turn a big ask — a dump of requirements, notes or a spec — into an explicit, saved checklist of work items and run a team of agents through it, one agent per item, dependencies respected, siblings coordinating by message.
when_to_use: When the operator hands over a large multi-part task (a spec, "build X with A, B and C", a long list) that is too big for one turn and has parts that can proceed in parallel. For one focused sub-task use spawn_agent; for web research use research.
enabled: true
section: agents
action: orchestrate
requires_project: true
parameters:
  type: object
  properties:
    dump:
      type: string
      description: Everything the planner needs, verbatim — the operator's ask, requirements, constraints, relevant facts. The agents doing the items will NOT see this conversation, only the checklist briefs made from it. Needed unless you pass items.
    items:
      type: array
      description: Your own checklist, when you already know the split. No planner is called and dump is optional. Each brief must stand on its own (paths, what done looks like).
      items:
        type: object
        properties:
          id:
            type: string
            description: A name of yours, for the other items to refer to. The plan numbers its items i1, i2, ... itself, in this order.
          title:
            type: string
          brief:
            type: string
          depends_on:
            type: array
            items:
              type: string
            description: Ids (or titles) in this list it cannot start without.
          soft_deps:
            type: array
            items:
              type: string
            description: Ids it only follows, however they end. Use it for an item that integrates or verifies others.
          files:
            type: array
            items:
              type: string
            description: Paths it creates or changes. Items that run together and share one are warned about.
          check:
            type: string
            description: Shell command run in its copy when it says it is done. Exit 0 counts, anything else goes back to it.
          reviews:
            type: array
            items:
              type: string
            description: Makes it a reviewer of these items. It can send them back.
          assignee:
            type: string
            description: A named agent.
          model:
            type: string
            description: ONLY a model the operator named for this work.
        required: [title, brief]
    files:
      type: array
      items:
        type: string
      description: Project-relative paths of files the planner should read alongside the dump (a spec, a README).
    run:
      type: boolean
      description: Start the run right away (default true). false only plans, so the operator can edit the checklist first.
    models:
      type: array
      description: ONLY when the operator explicitly said which model to use for which task. One entry per assignment; the items doing that task run on that model, every other item on the default. Omit otherwise — never choose a model yourself.
      items:
        type: object
        properties:
          task:
            type: string
            description: The work the operator assigned the model to, in their words.
          model:
            type: string
            description: The model id (provider/model) the operator named.
        required: [task, model]
    isolation:
      type: string
      enum: [branches, shared]
      description: "branches (default): each item works in its own copy on its own branch and ONE pull request comes at the end for the operator; the project is untouched until approved. shared: items write straight into the project. Set it from the operator's answer to your sectioning question."
    check:
      type: string
      description: Test command for the merged branch, run before the pull request is filed; its result is in the request. Default is the project's own test command. An empty string runs none.
    review:
      type: boolean
      description: Add a reviewer behind every 8 items, which can send work back (default false). It costs extra agents.
    concurrency:
      type: integer
      description: How many items may run at once. Omit it - the server picks a number that fits the host.
    title:
      type: string
      description: A short name for the plan (under ~8 words) — what it is for, not how the dump starts. Shown in the agents tree and the Jobs view.
  required: []
---
The checklist is saved to the project's .plan.json and shown on the Workspace
Plan panel, where the operator can edit, reorder, skip or mark items while the
run is live. The run is detached: this call returns as soon as it has started.
Do not wait for it in this turn — tell the operator it is running and where to
watch it (the Plan panel, or the run tree). Each item is a separate agent run
under this plan's head; items report with plan_report and the head writes a
closing rollup into runs/<job>/ when the last item settles.

An item that says it is done is checked: its `check` command runs in its own
copy, and an item that changed and ran nothing is asked why. What does not hold
goes back to the same agent.
