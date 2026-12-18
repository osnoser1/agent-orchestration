---
bump: patch
---
- `repo.py release --publish` now replaces a release PR in the same pass when a required check failed and the default branch has moved past the PR's base (it closes the PR, then reopens on the same cut or recuts), and opens the replacement for a closed release PR without a second rerun. A failure that persists on the same base is left to the human.
