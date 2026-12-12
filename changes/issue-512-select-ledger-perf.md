---
bump: patch
---

- Speed up selection by sharing one ledger scan across ranking passes, skipping unrelated rows before decoding, and caching compact archive summaries. Set `AO_LEDGER_CACHE=0` to bypass the archive cache.
