---
bump: patch
---

- Apply conditional grants and show skipped-grant notes when preparing a launch.
- Evaluate fast-tier headroom using quota samples strictly before the run start. Skip informational readings and report ambiguous approval for missing, conflicting, or stale evidence. A sample expires at its recorded reset or once it is older than its window length, with a 24-hour limit when the window length is unavailable.
