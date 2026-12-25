---
name: plan_status
description: Show the project's plan run — every item's status, what the running ones are doing now, and each result or error — optionally waiting until something changes, goes wrong, or the run is over. How an orchestrator supervises the team it launched with orchestrate.
when_to_use: After orchestrate has started a run, to follow it to the end. Pass wait_seconds with until to block; a message for you ends the wait early.
enabled: false
internal: true
section: plans
action: status
requires_project: true
parameters:
  type: object
  properties:
    wait_seconds:
      type: integer
      description: How long to wait for a change before answering (0 = answer now; capped at 600). Use a few minutes while the run is going.
    item:
      type: string
      description: One item id (e.g. i7) for its full detail — what it is doing now, brief, whole result, check output, last error, earlier attempts, your guidance. With wait_seconds, answers when that item has settled.
    until:
      type: string
      enum: [change, problem, settled]
      description: What ends the wait. change (default) = any item changed state. problem = another item failed or blocked, or the run is over. settled = the run is over. For a big plan use problem, so you are called only when there is something to fix.
---
`enabled: false` keeps this out of ordinary chats, which are told not to wait
on a plan they launch; chat.py grants it to orchestrator conversations only.
It returns early when a message (the operator's or an agent's) is waiting for
you, so you read it on the next round instead of after the whole wait. When
the run has finished the result carries the head's closing rollup. Past 24 items
the overview shows the running, failed and blocked ones and lists the rest by id.
For items
that have not run yet it also lists plan warnings: an item with many hard
dependencies, or a verify/integrate/ship item with several, and an item whose
words need a capability the host lacks. plan_fix with soft_deps fixes the first.
Items that can run together and change the same file are named there too.
