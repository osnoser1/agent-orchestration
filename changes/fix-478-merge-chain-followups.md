---
bump: patch
---

- Print a full-range review command when Git cannot verify a merge. For a stale base, review the full range if the head contains the base, or update the branch, push, and rerun the landing check.
- Document the Git 2.38 minimum for merge-chain verification and report the installed version when an upgrade is needed.
