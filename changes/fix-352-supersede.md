---
bump: patch
---
- Allow identified same-family full reviews with non-blocking follow-ups to supersede earlier findings.
- Keep findings held when an intermediate full review omitted commits later reintroduced by a rebase; allow full reviews of the current or equivalent patch to supersede findings after squashes, rewritten rebases, or merge commits.
