---
bump: patch
---

- Record confirmed implementer design blocks with `handback --design-block` and exclude them from early-handback limits by default.
- Report when the across-task handback count would demote the current rung in `select` while keeping retries scoped to the repo and ref.
