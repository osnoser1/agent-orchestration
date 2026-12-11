---
bump: patch
---

- Report malformed provider groups, models, and policies in `check` instead of crashing, and make `select` treat every model of a provider as `avoid` while its `groups`, any group, or any group's `models` cannot be read.
