---
bump: patch
---

- Require user confirmation with `review_distinct: true` for new plain local models to review within their family. Reject routed local entries and overlapping model IDs or aliases for same-family review, including during escalation.
