---
bump: patch
---

- Withhold retro cap exemptions when another overlay holds an active-harness key split across lines (`demo` then `: …`, or `?` then `demo: …`) as the first child of a key or after a sibling key. Multi-line flow collections are not inspected; quoted values, plain scalars and flow collections keep the exemption.
