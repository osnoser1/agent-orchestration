---
bump: patch
---

- Report malformed provider groups, models, and policies without crashing: `check` names each field; other commands that load assets stop with the diagnostic while a provider's `groups` or a group's `models` is not a list; and `select` skips a model whose group has a malformed `policy` or non-string `models`, as if the group said `avoid`.
