---
bump: patch
---

- Honor the policy of a selected subdirectory checkout (`--repo-dir`, `--repo` or a launch spec's `repo:`) in `policy`, `launch` and the other project option readers, falling back to the repository root; without a selected checkout, commands keep using the root policy, and the `prod-check` repair action names the checkout to check.
