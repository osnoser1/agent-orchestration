---
bump: patch
---

- Add the opt-in `preferences.review.post_cap_fix_review: once` and the repo's `Review-options.post_cap_fix_review` to allow one fresh full review when the PR patch changes after the review cap and before the first final verdict. The default `never` keeps the pinned final review.
