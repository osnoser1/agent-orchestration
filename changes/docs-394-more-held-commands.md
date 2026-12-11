---
bump: patch
---
- Also hold `history` (except `--gates`), `history --usage`, `snapshot`, `rebalance`, `schedule-codex tick` without `--calendar`, and `ledger-check` when it reads the checkout's policy, while that policy exists but cannot be read; each names `policy --check --repo-dir <dir>`.
