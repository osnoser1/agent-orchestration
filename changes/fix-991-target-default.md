---
bump: patch
---
- Read target policy only from `<remote>/<base_ref>` or the chosen remote's default branch (#991 amendment 8): review selection and rounds warn and keep the checkout policy without a fresh target, and land-check holds until the target is known and contains the review base.
