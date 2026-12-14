---
bump: minor
---

- Route receipt-backed merges through the target branch's merge queue and check admission outcomes with `land-check --status`. Upgrade before setting `preferences.landing.merge_queue` or returning `merge_queue` from an adapter.
- On targets already declaring `Merge-queue: on`, regenerate old receipts and ensure the adapter supports `queue`. Even without new settings, `--operation merge` now sends `queue` to the adapter.
- After admission, repeating `--operation merge` with an executable adapter rechecks the receipt without writing. If only the target tip advanced, this now exits 0 instead of 3. Use `--status` for the outcome and enforce merge-time gates on the forge.
