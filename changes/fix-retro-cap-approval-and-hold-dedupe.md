---
bump: patch
---

- Record explicitly approved owner-decision retro dispatches against the daily cap with `--owner-approved EVIDENCE-REF`.
- Coalesce repeat cap holds by issue and severity within the configurable `Retro.hold_dedupe_minutes` window while retaining them in the held list.
