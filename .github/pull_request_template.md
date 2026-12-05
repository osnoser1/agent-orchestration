## Summary

<!-- What changed? Add Closes #N for each resolved issue. For guarded paths, add one changes/<branch-slug>.md fragment with its bump level and changelog bullets. -->

## Generality

<!-- Required. How does this work with other providers, subscriptions, and repos? -->

## Configurability

<!-- Required. List keys and defaults, or explain why no override is needed. -->

## Determinism

<!-- Required. Name the scripted decisions and explain any rules that require judgment. -->

## Friction

<!-- When a gate changes, a happy-path count changes, or a budget increases, list the affected scenarios as `- scenario: before -> after` (orch.py calls). Add ` | reason` to each raised budget or newly required flag, even if the flag leaves the call count unchanged. Use 0 for a new scenario. -->

## Verification

<!-- Include red-to-green evidence for script changes and the golden-diff output when snapshots change. -->

<!-- Add an "## Accepted risk" section when the review action calls for entries. Record one line per accepted finding with its rationale. -->

## Not verified

<!-- What remains unverified, if anything? -->
