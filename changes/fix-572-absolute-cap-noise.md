---
bump: patch
---

- Perf gate: when the base already sits at a command's absolute budget, fail only on a regression beyond the noise allowance, and print an advisory that the command is over budget, instead of failing every PR on jitter.
