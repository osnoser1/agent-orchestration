---
bump: patch
---
- Read target policy only from `<remote>/<base_ref>` or the chosen remote's default branch (#991 amendment 8): review selection and rounds warn and keep the checkout policy without a fresh target, and land-check holds until the target is known and contains the review base.
- Never fail review selection or rounds on target facts (#991 clarification 11): a `--head` that is not a commit, a missing remote or an unreadable target policy keeps the checkout policy with a warning, and a diff the High risk rules cannot classify counts as high risk. land-check holds on those inputs with a command to run.
