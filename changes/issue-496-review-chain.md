---
bump: patch
---

- Chain merge-resolution and fix-delta reviews in either commit order. Use a runnable full-range review command when merge history cannot be chained.
- Require delta reviews to resolve findings recorded on intermediate commits. Report any remaining delta when a merge-resolution review stops at the merge commit.
