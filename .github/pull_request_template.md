## Summary

<!-- What changed? Add Closes #N for each resolved issue. For guarded paths, add one changes/<branch-slug>.md fragment with its bump level and changelog bullets. -->

## Generality

<!-- Required. How does this work with other providers, subscriptions, and repos? -->

## Configurability

<!-- Required. List keys and defaults, or explain why no override is needed. -->

## Determinism

<!-- Required. Name the scripted decisions and explain any rules that require judgment. -->

## Friction

<!-- When a scenario is added or retired, a happy-path budget increases, or a command gains a flag in an existing scenario, list the affected scenarios as `- scenario: before -> after` (orch.py calls). Add ` | reason` for each retirement, budget increase or added flag, even when the call count stays the same. Use 0 on the missing side for a new or retired scenario. -->

## Verification

<!-- Report estimated suite CPU growth from the suite-cpu line in check --base output. -->

<!-- Include red-to-green evidence for script changes and the golden-diff output when snapshots change. -->

<!-- Add an "## Accepted risk" section when the review action calls for entries. Record one line per accepted finding with its rationale. -->

## Not verified

<!-- What remains unverified, if anything? -->
