---
bump: patch
---

- Provider IDs in `assets.yaml` that differ only in case are now one duplicate ID: every command that reads providers stops with an error naming the ID until the entries are merged, keeping the most restrictive state.
