---
name: plan_report
description: Report the outcome of the plan item you are working on — done, failed or blocked — with a summary the items after you will read. Required before you stop.
enabled: false
internal: true
section: plans
action: report
parameters:
  type: object
  properties:
    status:
      type: string
      enum: [done, failed, blocked]
      description: done = the item is complete. failed = something went wrong that a retry could fix. blocked = it needs the operator (say what).
    summary:
      type: string
      description: What you did and where (exact paths), what the next items need to know; for failed/blocked, what went wrong or what is needed.
    item:
      type: string
      description: Your item id (e.g. i3), for the record. Optional — you can only ever report your own item.
    blocked_on:
      type: string
      enum: [operator, capability]
      description: Only with status blocked. capability = the HOST cannot do what the item needs (no services, no desktop, no browser, a package it cannot install), and the summary says which. The plan shows it apart from a failure and the orchestrator reshapes the item instead of retrying. operator (the default) = a credential, an account or a decision only the operator can make.
    no_changes:
      type: string
      description: Only with done, when you changed no file and ran nothing because nothing had to change. Say what you found.
    rework:
      type: array
      description: Only for an item that reviews others, with status done. The items that are not right yet; each goes back to its agent with your words, and you are asked again after.
      items:
        type: object
        properties:
          item:
            type: string
            description: The id of an item you review.
          what:
            type: string
            description: Exactly what is wrong and what to change.
        required: [item, what]
  required: [status, summary]
---
`enabled: false` keeps this out of every ordinary turn: the plan runner
(backend/plan.py) grants it to the agent running a checklist item and to
nobody else. The item is resolved host-side from the turn's conversation — an
item can only report itself, whatever `item` says.

Call it when the item is finished or cannot be finished, then end your reply.
A done is checked first: the item's check command runs in its copy, conflict
markers must be gone, and an attempt that changed and ran nothing is asked why.
"not accepted: ..." means nothing was recorded: fix that and report again. A final reply without it counts as a failed attempt (the plan records how the
attempt really ended: ran out of rounds, tools withdrawn, or no report).
