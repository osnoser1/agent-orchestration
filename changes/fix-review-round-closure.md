---
bump: patch
---

- Let follow-up-only review rounds clear the findings gate before the cap. Set `preferences.review.block_followups_before_cap` or the repo's `Review-options` override to retain the pre-cap hold.
- Resolve earlier verified findings along the same delta chain with the real reviewer run. Print unresolved findings and the review command when landing still holds.
