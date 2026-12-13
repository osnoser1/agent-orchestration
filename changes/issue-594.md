---
bump: minor
---

- Set `preferences.ledger.layout` to `split` to move new usage and quota samples to a separate stream. Switch back to `single` at any time. Both modes read the full history.
- Rotate decision and usage segments before the next write at 2 MiB and 32 MiB respectively. Deduplication now scans outside the ledger lock.
