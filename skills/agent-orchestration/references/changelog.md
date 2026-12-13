# Orchestrator changelog

## 0.85.0

- Require review of commits shown only as new headers in a Git range-diff before landing.
- Avoid duplicate friction filing proposals for occurrences addressed by a closed issue.
- Plan review-chain commands from the existing review proofs with `land-check --plan`. Enable inline advice with `preferences.review.chain_plan: advisory`.
- Add an opt-in TypeScript workspace with pinned Node and pnpm, source-mode tests, and path-filtered CI.

## 0.84.0

- Accept reviewed linear rebases without trying to chain merges inside the target history.
- Record a range-diff and the reviewed fix above it together, inspect historical scope with `scope --head`, and print recovery commands for invalid ranges and capped rebase reviews.
- Accept non-blocking findings and severity counts in review reports.
- Stamp new ledger events with the installed skill version and group older rows as `unknown` in `history --by-skill-version`.
- Report projected ledger phase costs from synthetic CI fixtures and show signed CLI latency deltas on PRs and in release dry runs.

## 0.83.1

- Enforce the review-round limit for selection and dispatch verification, and route capped work through a configurable decision recorded in the ledger.
- Allow one final review of a fixed range by default and show review overruns in supervision.
