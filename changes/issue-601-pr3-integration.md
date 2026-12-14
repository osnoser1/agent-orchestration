---
bump: patch
---

- Add optional ledger point reads with a recoverable local index. Set AO_LEDGER_INDEX=0 to use the JSONL scanner. Writes continue to use the existing Python store.
