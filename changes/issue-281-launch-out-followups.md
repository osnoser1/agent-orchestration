---
bump: patch
---

- Preserve existing launch payload files during `launch --run-resume`, and warn when a stale launch payload is a symlink without removing it.
- Clarify that `defer --user-hold` rejects any malformed `providers` value, including booleans, numbers, strings, mappings, and lists with non-mapping entries.
