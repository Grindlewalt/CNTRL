---
name: edit_file
description: Replace exact text in a project file. Live at once (git is the undo).
when_to_use: Changing an existing file.
enabled: true
section: files
core: true
requires_project: true
parameters:
  type: object
  properties:
    path:
      type: string
      description: Project-relative path.
    find:
      type: string
      description: Exact text to find.
    replace:
      type: string
      description: New text (the argument is `replace`); an empty string deletes `find`.
    all:
      type: boolean
      description: Replace every occurrence.
    more:
      type: array
      description: Further edits to this file, in order; all land or none does.
      items:
        type: object
        properties:
          find: {type: string}
          replace: {type: string}
          all: {type: boolean}
        required: [find, replace]
  required: [path, find, replace]
---
`find` must match the file EXACTLY, whitespace included, and be unique unless all:true.
Read the file first (read_file, or `cat`/`sed -n` of that path in run_code; an unread edit
is blocked).
