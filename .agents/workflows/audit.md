---
description: Read-only audit of the repository. Changes nothing.
---

Perform a READ-ONLY audit. Do not edit, create or delete any file.

1. List the directory tree and count lines of code per package.
2. Read AGENTS.md and docs/STATUS.md.
3. For each requirement row in docs/STATUS.md, locate the code that implements it and
   mark it IMPLEMENTED, PARTIAL or MISSING, citing file and function. Do not rely on
   the existing status column; check the code.
4. Search for: TODO/FIXME, bare `except`, `print(` in service code, deprecated calls
   (for example `datetime.utcnow`), hardcoded paths, unvalidated request fields,
   endpoints without authentication, mutable global state, unpinned dependencies.
5. Run `python scripts/smoke_test.py` and report the exact summary line.
6. Report findings as a table: ID | severity (critical/high/medium/low) | file:line | evidence.
7. List anything you could NOT verify and why.

End with a one-paragraph summary. Mark every claim you did not execute as NOT VERIFIED.
