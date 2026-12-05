---
bump: minor
---
- Record redacted gate holds and resolutions, and report per-gate counts and median waits with `history --gates`.
- Flag gates with a high manual-clear share in `retro-check` using `preferences.retro.gate_manual_clear_ratio` (default 0.3).
