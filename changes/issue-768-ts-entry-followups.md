---
bump: patch
---

- Start Python directly from the TypeScript entry, preserve the environment, forward repeated cancellation signals and report dispatcher startup failures over JSON-RPC.
- Reject overflowing request IDs before executing single commands. Report runtime fallback and hook latency as notes so configuration checks can finish.
