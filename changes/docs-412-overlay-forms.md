---
bump: patch
---

- Clarify the 0.70.6 retro cap change (no behaviour change in this release): a discarded line in another harness overlay withholds the exemption when `<harness>:` or a dotted `<harness>.preferences`/retro key naming the active harness opens the line or follows `- `, `{`, `[` or `,`. This covers list items, lines under list items, flow maps and deeper-indented continuation lines, including `- - {…}` and block-continued flow maps that 0.70.5 granted.
