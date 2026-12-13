---
bump: minor
---

- Route receipt-backed merges through the target branch's merge queue and check admission outcomes with `land-check --status`. Upgrade before setting `preferences.landing.merge_queue` or returning `merge_queue` from an adapter.
