---
description: Close a phase. Update the tracker and produce the review report.
---

1. Run the /verify workflow first. If it does not fully pass, stop and say so.
2. Update docs/STATUS.md: set each requirement touched in this phase to its new status
   and add the evidence (command and result). Do not mark anything DONE without evidence.
3. Produce a report with exactly these sections:
   - Objective of the phase
   - Files changed (output of `git diff --stat`)
   - Tests added (names)
   - Verification results (the /verify table)
   - Behaviour changes visible to a user or another module
   - Things I noticed but did NOT change
   - Remaining work in this phase, if any
4. Suggest a commit message. Do not push or merge.
