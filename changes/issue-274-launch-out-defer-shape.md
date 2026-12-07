---
bump: patch
---

- Clear stale launch payloads when assets validation or access fails, and report an invalid `providers` shape during `defer --user-hold`.
- Report invalid provider status or policy even when harness filtering would remove every offer. In this case `select` and `escalate` exit 1 instead of 2, and `launch` and `defer` report the invalid value instead of asking for offers.
