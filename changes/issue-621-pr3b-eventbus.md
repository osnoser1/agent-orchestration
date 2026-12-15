---
bump: minor
---

- Read committed daemon invalidations with `daemon.events` over UDS or loopback HTTP. Configure the in-memory history with `preferences.daemon.event_capacity` (default 4096).
- Retire HTTP discovery on SIGHUP, bound slow requests and return parse errors for invalid UTF-8 and leading byte order marks.
