---
bump: patch
---

- Reject provider IDs in `assets.yaml` that differ only in case: commands that resolve a provider stop and name the ID until the entries are merged, keeping the most restrictive state.
