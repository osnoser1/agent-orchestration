---
bump: minor
---

- Stamp new ledger rows with a machine-local host identity and a unique idempotency key. Set `AO_HOST_ID` to override the generated host identity.
- Reject repeated ledger writes that use the same explicit idempotency key.
- Detect layout changes during usage ingestion without repeating preparation for decision-only rotations.
