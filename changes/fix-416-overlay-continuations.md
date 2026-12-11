---
bump: patch
---

- Withhold retro cap exemptions when another overlay holds an active-harness entry that the parser cannot read: inside a flow list that opens on its own line (also after an anchor or tag), inside a flow collection continued over later lines, or in a key split across lines inside a flow or as the first child of a key. Plain scalars and single-line flow collections with brackets, braces or apostrophes keep the exemption.
