---
bump: patch
---

- Withhold retro cap exemptions when a harness overlay line may set the active harness's settings but is misplaced or unreadable: lines inside lists of maps in other overlays, leaf-less keys, or dotted keys that start with the active harness ID, under `harnesses`, and flow maps below `preferences`; `check --assets` now also flags flow maps that carry retro settings, including in inactive overlays.
