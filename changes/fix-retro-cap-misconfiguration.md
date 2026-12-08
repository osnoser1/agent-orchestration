---
bump: patch
---

- Hold retro filing and dispatch when a malformed policy declaration or ambiguous assets setting could silently enable a cap exemption.
- Validate the base and active harness lane defaults before applying a repository lane override. Report repairs at the configured source.
- Direct policy checks to repair invalid retro settings before retrying.
