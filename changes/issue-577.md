---
bump: patch
---
- Keep merged-result checks responsive when background processes inherit their output: `land-check` waits for the check to exit instead of for end of output, keeps only the last 8 KiB, and closes the pipe so leftover writers stop. The check stays in the operator's process group, so signals behave as before.
