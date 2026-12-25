---
name: list_files
description: List the project's files, your edits included. A big project shows folders with file counts.
when_to_use: To see what exists.
enabled: true
section: files
core: true
requires_project: true
read_only: true
parameters:
  type: object
  properties:
    path:
      type: string
      description: Only this folder.
    glob:
      type: string
      description: Only these files, e.g. "*.py".
---
