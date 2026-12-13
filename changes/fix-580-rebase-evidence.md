---
bump: patch
---

- Accept reviewed linear rebases without trying to chain merges inside the target history.
- Record a range-diff and the reviewed fix above it together, inspect historical scope with `scope --head`, and print recovery commands for invalid ranges and capped rebase reviews.
