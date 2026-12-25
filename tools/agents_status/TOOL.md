---
name: agents_status
description: "What your agents are doing now: working (on what), queued (why), or ended."
when_to_use: To look without waiting.
enabled: true
section: agents
action: status
parameters:
  type: object
  properties:
    ids:
      type: array
      items:
        type: integer
      description: Which ones. Default all of yours.
---
