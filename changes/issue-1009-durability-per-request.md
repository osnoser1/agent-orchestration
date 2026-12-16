---
bump: minor
---

- Add global `preferences.daemon.durability: on` to sync keyed mutations on every transport before acknowledgement (default off, which keeps the direct worker path). With durability on, up to 128 keyed mutations share one sync per file within `preferences.daemon.group_commit_ms` (default 2, zero syncs each request alone).
