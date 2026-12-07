---
bump: patch
---

- Report malformed assets `providers` with an explicit repair action in `check`, `select`, `failure`, `launch`, `escalate`, `defer`, and `rebalance`. Validate before filtering harness offers and accept an empty mapping as an empty provider list.
