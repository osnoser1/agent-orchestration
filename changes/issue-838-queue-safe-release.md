---
bump: patch
---

- Validate queued releases against their original cut and carry later fragments into the next release.
- Enqueue, resume and publish release PRs with `repo.py release --publish` on branches with a GitHub merge queue.
