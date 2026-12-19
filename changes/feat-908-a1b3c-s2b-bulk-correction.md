---
bump: minor
---
- Add `--bulk` and `--expect` options to `orch.py correct-identity` (mutually exclusive with `--digest`, with `--expect` required only on bulk writes) to preview and bind one verified repository/project/item cohort in two optional invocations (zero appends on repeat).
- Enforce cohort safety before any append: bind `set-digest` to canonical project, policy aliases, explicit route, proof, and ordered source digests (including identical existing bindings for crash-safe retry), refuse shorthand-only cohorts without independent common change evidence, reject opposing/contradictory/duplicate/conflicting members, and revalidate under lock with read-path verification.
