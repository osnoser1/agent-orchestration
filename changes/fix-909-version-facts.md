---
bump: patch
---

- Count ordinary reviews against their immediate predecessor using its own merge base. A conflicting replay no longer earns credit for a clean target update.
- Keep checkout telemetry out of reviewer eligibility and repository matching. Bind a staged review to its expected parent and require a committed review for older candidates without that proof.
