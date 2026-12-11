---
bump: patch
---

- Hold commands that apply project options, such as `launch`, `select`, `tick`, `board`, `item`, `plan`, `decide`, `report`, `failure` and `review-round`, when their selected policy exists but cannot be read, and name `policy --check --repo-dir <dir>`; ledger rows and gate telemetry are still recorded. Use the selected subdirectory policy in `failure` and `review-round`.
