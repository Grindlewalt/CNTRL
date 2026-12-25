---
name: agents_cancel
description: Stop agents you started, and everything they started. You get what they had.
when_to_use: When their work is no longer needed or is going wrong.
enabled: true
section: agents
action: cancel
parameters:
  type: object
  properties:
    ids:
      type: array
      items:
        type: integer
      description: Which ones, or "all".
  required: [ids]
---
