---
bump: patch
---

- Classify dispatch directories, including paths with a trailing slash, using the strictest applicable lane and the default for uncovered descendants.
- Reject wildcard dispatch paths and reject commas, semicolons, and trailing periods in Markdown Files entries.
- Document that retro dispatch exits 1 when the repository policy is unreadable, even without Retro lanes.
