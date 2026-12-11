---
bump: patch
---

- Report malformed provider groups, models, and policies without crashing: `check` names each field; other commands that load assets stop with the diagnostic while a provider's `groups` or a group's `models` is not a list; and `select` treats every model of a provider as `avoid` while any of its groups lists non-string `models`.
