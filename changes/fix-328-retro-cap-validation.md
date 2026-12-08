---
bump: patch
---

- Reject unknown retro settings in repository policy and personal preferences before filing or dispatch can use a cap exemption.
- Warn about invalid repository cap exemption values in the general check and hold filing and dispatch until the value is fixed.
- Reject null or empty `cap_exempt_severity` preferences. A null or empty `retro` map still inherits settings.
