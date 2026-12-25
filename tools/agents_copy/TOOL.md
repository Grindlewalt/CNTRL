---
name: agents_copy
description: What an agent with its own copy changed. diff shows it, merge brings it into your files, drop throws it away.
when_to_use: After an agent started with isolation "copy" has ended. Until you merge, the project does not have its work.
enabled: true
section: agents
action: copy
parameters:
  type: object
  properties:
    id:
      type: integer
      description: The agent's id.
    action:
      type: string
      enum: [diff, merge, drop]
      description: Default diff.
    files:
      type: array
      items:
        type: string
      description: Only these files. Default all it changed.
  required: [id]
---
A merge changes nothing when the same lines changed on both sides: it names
those files, and you merge the others with `files`.
