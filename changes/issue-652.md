---
bump: minor
---

- Enable lossless segment retention with `preferences.ledger.retention_enabled` in split mode. Ledger checks consolidate archives after 90 days by default. Set `retention_days` to change the window or disable retention to stop consolidation.
