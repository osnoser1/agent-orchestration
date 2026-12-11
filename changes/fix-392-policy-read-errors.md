---
bump: patch
---

- Hold commands that apply the selected checkout's project options (`launch`, `select`, `tick`, `board`, `item`, `plan`, `decide`, `report`, `failure`, and `review-round` for the local repository) when that policy exists but cannot be read, and name `policy --check --repo-dir <dir>`; `log` still records ledger rows, and `land-check`, `prod-check` and `defer` still record gate telemetry. Use the selected subdirectory policy in `failure` and `review-round`.
