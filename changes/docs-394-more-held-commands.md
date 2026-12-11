---
bump: patch
---
- Also hold `history`, `history --usage`, `snapshot`, and `ledger-check` when it reads the checkout's policy, while that policy exists but cannot be read; each names `policy --check --repo-dir <dir>`.
