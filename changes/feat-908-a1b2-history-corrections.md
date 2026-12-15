---
bump: minor
---

- Use `orch.py correct-identity --repo-dir . --dry-run` to inspect uncertain history before binding one ledger row to a verified change. Review reports now count the pending round from the pre-write history. Admission decisions still use existing labels.
