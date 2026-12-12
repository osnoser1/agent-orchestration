---
bump: minor
---

- Record quota history for saved probes, throttled per provider, group, and window. Set `preferences.ledger.quota_sample_min_minutes` to override the 15-minute default (0 disables throttling). A change of at least 2 percentage points bypasses throttling. A reset that changes by over 60 s, or appears or disappears, bypasses throttling.
- Record post-merge reverts with `log --event revert --ref ITEM`, optionally with `--pr-head`, `--revert-sha`, and a redacted `--note`.
- Persist `red_ci` on review rounds when matching forge checks show a failure or completed green evidence, independently of the clean-review warning preference.
