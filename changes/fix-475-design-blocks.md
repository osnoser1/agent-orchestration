---
bump: patch
---

- Record confirmed implementer design blocks with `handback --design-block` and exclude them from early-handback limits by default. Update installs together because older installs reading a `blocked-design` row omit it from the handback count (so `escalate --cause status` may escalate sooner) and warn that the attempt already has a complete.
- Report when the across-task handback count would demote the current rung in `select` while keeping retries scoped to the repo and ref.
