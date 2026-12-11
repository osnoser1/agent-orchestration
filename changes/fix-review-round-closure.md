---
bump: patch
---

- Let follow-up-only review rounds clear the findings gate before the cap. Set `preferences.review.block_followups_before_cap` or the repo's `Review-options` override to retain the pre-cap hold.
- Amend explicit findings resolutions on the same reviewer run. Landing holds print commands that import the actual review verdict.
