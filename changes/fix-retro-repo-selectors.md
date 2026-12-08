---
bump: patch
---

- Accept `--repo-dir DIR` on every checkout command and keep existing `--repo DIR` calls working. Invalid checkout arguments on those legacy selectors print a corrected command without writing gate telemetry.
