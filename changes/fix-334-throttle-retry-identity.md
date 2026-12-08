---
bump: patch
---

- Include the repository, item reference, and worker role in every failure log hint so completion records keep their identity across checkouts.
- Recover from per-minute token and request throttling with a bounded retry and a fresh-context resume. Optional provider `tpm_limit` can skip the same-context retry for oversized requests.
