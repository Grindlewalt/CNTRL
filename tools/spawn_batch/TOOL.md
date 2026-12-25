---
name: spawn_batch
description: Start several agents at once, one per task, and go on working while they run. Returns their ids.
when_to_use: Two or more parts of a job that do not depend on each other. For one agent whose report you need right now, use spawn or spawn_temp.
enabled: true
section: agents
action: batch
example: 'agents(action="batch", context="Repo uses pytest.", tasks=[{"task": "Fix a.py"}, {"task": "Test b.py", "isolation": "copy"}])'
parameters:
  type: object
  properties:
    tasks:
      type: array
      description: "One entry per agent: a brief (a string), or {task, and optionally: label; agent (a saved agent's slug) or prompt (a role you write); model (only one the operator named); max_rounds; timeout in seconds; max_tokens (its share of your budget); isolation: \"copy\" = its own copy of the project, for agents that may edit the same files; result: the fields you want back, e.g. {\"path\": \"string\", \"lines\": [\"integer\"], \"note?\": \"string\"}, or a JSON schema}."
    context:
      type: string
      description: What every one of them must know. Say it once here, not in each task.
    wait:
      type: boolean
      description: true = return when all have ended, with their results. Default false.
  required: [tasks]
---
Brief each agent as if it just walked in: it has not seen this conversation.
Results reach you on their own as agents end; wait collects them sooner. They
draw on your token budget, and queue when the server is full.
