---
bump: minor
---

- Allow one independent review of a mechanical merge repair after the review cap with `review-round --cap --merge-repair`. A repair after a non-blocking last round also needs a merge queue or a `Merged-result check`. Set `preferences.review.merge_repair` to `never` to disable it.
