---
bump: patch
---
- Read target policy only from `<remote>/<base_ref>` or the chosen remote's default branch (#991 amendment 8): review selection and rounds warn and keep the checkout policy without a fresh target, and land-check holds until the target is known and contains the review base.
- Never fail review selection or rounds on target facts (#991 clarification 11): a `--head` that is not a commit, a missing remote or an unreadable target policy keeps the checkout policy with a warning, and a diff the High risk rules cannot classify counts as high risk. land-check holds on those inputs with a command to run.
- Keep the checkout policy, without target promotion, when an explicit `--base` cannot be related to `--head` (an unresolved base, a shallow clone or a missing parent) or the target policy is invalid in any field.
- Make land-check's printed retries safe to run: a `--head` that is not a commit is resolved into `REVIEW_HEAD` by a separate step whose failure stops the retry, and a blob, a tree or an empty `--head` asks for the commit. An empty `--head` now holds instead of landing `HEAD`. When the chosen remote's name is not valid UTF-8 or the target's objects are missing, land-check holds with a `git remote rename` or `git fetch --refetch` command instead of failing.
