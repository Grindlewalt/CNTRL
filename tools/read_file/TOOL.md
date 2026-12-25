---
name: read_file
description: Read a file from the active project (your edits included).
when_to_use: Before editing a file, or to check contents.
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
      description: Project-relative path.
    offset:
      type: integer
      description: 1-based line to start at. Omit to read the whole file.
    limit:
      type: integer
      description: Number of lines from offset, for a slice of a big file.
  required: [path]
---
