---
bump: patch
---

- Stop every command that reads `assets.yaml`, including `probe`, `land-check`, `followups`, `log`, `history` and `usage`, while provider IDs differ only in case; `check` still reports the duplicate, and the commands work again once the entries are merged.
