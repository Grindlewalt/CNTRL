---
name: search_codebase
description: Search the project's files (your edits included) for text or a regex, line by line, any case. Results show line numbers and keep the indentation.
when_to_use: Finding where something lives; read_file then opens it.
enabled: true
section: files
core: true
requires_project: true
read_only: true
parameters:
  type: object
  properties:
    query:
      type: string
      description: The text to find.
    subdir:
      type: string
      description: Only this folder or file.
    glob:
      type: string
      description: Only these files, e.g. "*.py" or "src/**/*.{ts,tsx}".
    regex:
      type: boolean
      description: query is a regular expression.
  required: [query]
---
