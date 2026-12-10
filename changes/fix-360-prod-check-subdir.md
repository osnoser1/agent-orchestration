---
bump: patch
---

- Apply the repository root's policy when `prod-check`, `policy`, `report` or `failure` selects a checkout subdirectory; `prod-check` still uses a subdirectory's own policy when it has one.
