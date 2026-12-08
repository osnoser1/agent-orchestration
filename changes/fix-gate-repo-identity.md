---
bump: patch
---

- Hold landing when an explicit ledger repository disagrees with the repository identity used for landing.
- Reject unrelated repository names when recording review evidence and suggest the landing ledger name when a policy renames it.
- Hold retro dispatch for a mismatched checkout instead of counting it against another repository's cap.
