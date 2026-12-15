---
bump: patch
---

- Forward each local RPC caller's environment and umask and refresh cached daemon settings and parsed assets after file changes.
- Require an explicit foreground daemon and stop cleanly on source replacement or exhausted file watches.
