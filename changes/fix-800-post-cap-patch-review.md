---
bump: patch
---

- Allow one fresh full review when the PR patch changes after the review cap and before the first final verdict. A target update that preserves the patch keeps the pinned final review. Set `preferences.review.post_cap_fix_review` or the repo's `Review-options.post_cap_fix_review` to `never` to keep only the pinned review.
