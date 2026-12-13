---
bump: minor
---

- Set `preferences.ledger.layout` to `split` to move new usage and quota samples to a separate stream. Switch back to `single` at any time. Both modes read the full history.
- Rotate decision and usage segments before the next write at 2 MiB and 32 MiB respectively. All harnesses share storage settings. Writers repair incomplete order markers under both locks.
- Bound retries for ledger writes and alias migration. After `preferences.ledger.optimistic_attempts` conflicts (default 2), the final scan runs under both locks.
