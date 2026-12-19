---
bump: patch
---
- Unify `correct-identity` validation across listing, `shown_ref`, `--full`, retry advice, `--dry-run`, write, and ledger read (`_resolve`) without an unknown-kind early return, rejecting contradictory routes even on `github.com` and when cleaned URL host splitting fails.
- Require exact whole-string `NAME#N` repository matching (no trailing-hyphen stripping, substring matching, or alias expansion, with case folding only on `github.com`), scope aliases identically at proposal and read, reject mixed or ambiguous flattened URLs, and distinguish unsupported nonnumeric item IDs.
- Require original independent repository fetch proof before writing kind bindings, park unverified claims with the missing original fact, bump the identity cache format, and revalidate under lock on write.
