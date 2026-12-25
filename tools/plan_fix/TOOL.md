---
name: plan_fix
description: Repair the project's plan run instead of handing its failures to the operator — re-dispatch a failed or blocked item with guidance, accept an item whose work you verified yourself, change an item, add one, cancel or skip one, or resume a stopped run. Relaunches the run if it had stopped.
when_to_use: As soon as plan_status shows an item failed or blocked. Work out the cause first (its error, how far it got, the files it wrote). If the work is in place and you have checked it (run the proof, read the files), accept it. Otherwise retry with guidance that removes the cause, or edit/add/skip to change the plan itself.
enabled: false
internal: true
section: plans
action: fix
requires_project: true
parameters:
  type: object
  properties:
    action:
      type: string
      enum: [retry, edit, add, skip, cancel, accept, resume]
      description: retry = back to todo with your guidance (required), a running item is stopped and started again; accept = mark the item done on your own verification (summary required), no agent runs, its work joins the pull request; edit = change its fields and/or guidance; add = a new item (title + brief, optional depends_on); skip = settle an item that is moot; cancel = stop a running item for good, those behind it go on without it; resume = go on with a run that was stopped or cut off by a server restart.
    item:
      type: string
      description: The item id (e.g. i3). Not used by add and resume.
    guidance:
      type: string
      description: What the next attempt must do differently — the concrete fix, the file to create, the assumption to make, the approach to switch to. The item's agent reads it at the top of its task.
    summary:
      type: string
      description: For accept, what you verified (the command that passed, the files that exist). It becomes the item's result.
    title:
      type: string
      description: For add or edit.
    brief:
      type: string
      description: For add or edit — self-contained instructions, exact paths, the command that proves it works.
    depends_on:
      type: array
      items:
        type: string
      description: For add or edit — ids of items whose results this one needs (hard dependencies, so when one fails or never runs this one is blocked).
    soft_deps:
      type: array
      items:
        type: string
      description: For add or edit — ids of items this one only follows. It runs once they have settled however they ended, with a brief naming the ones that did not finish. Use it for an item that integrates, verifies or ships other items' work. On edit it replaces the soft set (an empty list makes every dependency hard); an id not yet in depends_on is added.
    check:
      type: string
      description: For add, edit or retry — shell command that must exit 0 in the item's copy before its done counts. Empty string removes it.
    files:
      type: array
      items:
        type: string
      description: For add or edit — paths the item creates or changes.
    reviews:
      type: array
      items:
        type: string
      description: For add or edit — ids of items this one reviews. It can send them back.
    assignee:
      type: string
      description: For add, edit or retry — the named agent that does it. Empty string = a general worker.
    model:
      type: string
      description: For add, edit or retry — ONLY a model the operator named for this work. Empty string = the default.
    concurrency:
      type: integer
      description: Change how many items run at once. Goes with any action.
    run:
      type: boolean
      description: Relaunch the run if it is not running (default true).
  required: [action]
---
`enabled: false` keeps this out of ordinary turns; chat.py grants it to
orchestrator conversations only, beside plan_status. A retry keeps the item's
earlier attempts (their errors and how far they got) in its next task, so the
agent continues rather than starts over. Each item can be re-dispatched a few
times; past that, change the plan (edit, add, skip) rather than retrying.
Accept is for an item whose work is already there but whose agent never filed
a report (or filed failed): check it yourself, then accept. Never re-dispatch
an agent only to have it write the report. Accept does not use up a
re-dispatch, and releases the items that were waiting on it. When the plan's pull
request was filed already, accepted work goes into a new one that replaces it.
A run that is paused for the operator's review is theirs to resume.
