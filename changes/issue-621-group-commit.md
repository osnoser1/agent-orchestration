---
bump: minor
---

- Group up to 128 keyed daemon mutations with `preferences.daemon.group_commit_ms` (default 2, zero disables grouping). Enable `preferences.daemon.durability: on` to sync writes before acknowledgement (default off).
