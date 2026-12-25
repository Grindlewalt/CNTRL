---
name: agents_wait
description: Wait for agents you started with batch and get their results.
when_to_use: When you cannot go on without what they find. Not in a loop with timeout 0; use status to look.
enabled: true
section: agents
action: wait
parameters:
  type: object
  properties:
    ids:
      type: array
      items:
        type: integer
      description: Which ones. Default all you have not had a result from.
    any:
      type: boolean
      description: true = return as soon as one has ended.
    timeout:
      type: integer
      description: Seconds, 600 by default, 3600 at most. Those still at work then go on.
---
In a result, `recorded` is CNTRL's own record (files, commands, exit codes) and
`claimed` is the agent's word: check a claim that matters. Status partial means
it hit a limit and gave what it had.
