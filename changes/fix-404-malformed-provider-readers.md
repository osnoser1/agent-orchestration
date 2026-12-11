---
bump: patch
---

- Exclude only the affected provider when its `policy`, `groups` or group `models` cannot be read, so `select` can still dispatch a healthy provider, and name the reason in the selection note (with `--full` for reviewers).
