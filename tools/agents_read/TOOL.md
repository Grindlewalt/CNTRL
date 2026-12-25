---
name: agents_read
description: Read an agent's full report, a slice at a time.
when_to_use: When its result or a shortened report leaves out what you need. Works for any agent you started, however you started it.
enabled: true
section: agents
action: read
parameters:
  type: object
  properties:
    id:
      type: integer
      description: The agent's id (its conversation id).
    offset:
      type: integer
      description: The character to start at. Default 0.
    limit:
      type: integer
      description: How many characters. Default 8000.
  required: [id]
---
