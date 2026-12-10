---
bump: patch
---

- Per-account probes and group policies: `probe.home` applies to Antigravity only, and `check` rejects it for Codex, which keeps `codex_home`. Group policies only add restrictions: a provider `avoid` turns off every group, and a model is avoided when any group that lists it is `avoid`.
