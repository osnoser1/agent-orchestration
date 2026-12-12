---
bump: minor
---
- End emergency and fast approvals when a probe observes the next quota reset, with an optional backstop and a configurable usage drop.
- Grant fast or ultrafast service per provider and verify dispatches against the approved speed.
- Accept slower service during dispatch verification, including default or standard flex when a legacy grant expects fast. Faster or unknown tiers still fail.
