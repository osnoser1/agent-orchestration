---
bump: patch
---

- Stop commands that apply provider settings, including `probe`, `land-check`, `followups`, `log`, `history` and `usage`, while two provider entries share an ID, ignoring case; `check` still reports the duplicate, and the commands work again once the entries are merged.
