---
bump: patch
---

- Clarify the per-account probe and group policy entry above: `probe.home` applies to Antigravity only, and `check` rejects it for Codex, which keeps `codex_home`. Group policies only add restrictions: a provider `avoid` turns off every group, and a model is avoided when any group that lists it is `avoid`.
