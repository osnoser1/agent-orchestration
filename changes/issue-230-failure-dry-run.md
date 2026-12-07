---
bump: patch
---

- Use `orch.py failure --dry-run` to preview the retry decision without writing friction. Replays with `--now` require an explicit ledger location to record friction.
- Apply the same replay safeguard to reporting events and explicit friction logs.
