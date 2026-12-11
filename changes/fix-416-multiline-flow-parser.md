---
bump: patch
---
- Parse continued flow collections in assets so retro cap checks detect misplaced active-harness overlays without confusing quoted or unrelated nested values.
- Withhold retro exemptions for misplaced active-harness settings in block YAML and single-line lists; parse flow-list key-value items as single-pair maps.
