---
bump: patch
---

- Restore Codex quota reset detection when expired windows contain a usage value, even if it is unreadable.
- Skip malformed quota observations from Codex, Claude, and Antigravity, and report invalid configured group names, percentages, and model lists in `check` and `probe`.
