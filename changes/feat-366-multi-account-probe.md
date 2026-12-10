---
bump: minor
---

- Probe a second Antigravity account with `probe: {kind: antigravity, home: DIR}`. `check` rejects `home` for Codex, which keeps using `codex_home`.
- Add an optional `policy` to provider groups. Restrictions only add up: a provider `avoid` turns off every group, and a model is avoided when any group that lists it is `avoid`. `probe` keeps the most restrictive policy when it splits or merges groups.
