---
bump: patch
---

- Preserve percent-encoded harness turn IDs, bind final review selections and attempts together, and reject a reviewer turn recorded again with other evidence under another spelling of the same PR. Identical evidence under another spelling, and one turn reviewing several PRs, still record.
- Keep conflicting legacy review results visible, reject changed evidence under an encoded alias, and replay unambiguous pre-upgrade final review bindings.
- Ask for the repository name before dispatch when selection cannot create a usable receipt from the checkout name.
