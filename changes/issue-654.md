---
bump: minor
---

- Reuse a full clean review of staged changes for the next commit. Save the tree SHA with `git write-tree` before review, review that tree against the base, and pass its SHA to `review-round --head`. With a commit SHA the existing rules apply. `land-check` verifies the exact base, parent, tree and content before accepting the review.
