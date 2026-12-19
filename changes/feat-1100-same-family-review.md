---
bump: minor
---
- Fall back in `select --role reviewer`, `defer --role reviewer`, and `launch` across different family available now -> different model of the author's family -> author's model in a fresh context (never an implementer run), holding only when no candidate across those steps meets the reviewer tier.
- Replace "degraded" labels on valid tier-meeting same-family fresh-context reviews with `same-family` (`same-model, fresh context` when the author's model reviews in a fresh context) and stop queueing blocking `preferred-review` follow-ups for them.
- Key `cross_family_high_risk: true` on families available now (exposed and usable per `probe`), and add `cross_family_high_risk: "strict"` across `assets.yaml`, harness overlays, and `Review-options` to hold whenever another family is exposed even if exhausted.
- Accept fresh-context same-model reviews in `review-round` and `land-check` while keeping self-review (implementer runs and spoofed aliases) strictly excluded.
