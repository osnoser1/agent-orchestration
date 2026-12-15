# Gate stories

Run `python3 tools/repo.py gate-diff --base origin/main --full`. The working
directory supplies the shared stories and synthetic inputs. The runner archives
the base ref and HEAD, then applies staged, unstaged and non-ignored untracked
skill edits from the working tree to the latter. Each replay
has its own HOME, Git repository and ledger. Git transport is disabled.
`check --base` reports the same findings as warnings.

Add a JSON file here. Use a reviewed policy or reproduction to write each
`expect`. Every event ends a prefix. Only listed fields must match on the branch.
The comparison includes all CLI output, even when a story asserts only the
short action. Use `{"$optional": value}` for a field that must match if present.
Use `{"$missing": true}` to require an absent field. Each prefix compares its
ordered ledger rows with `ts`, `idempotency_key`, and `skill_version`
omitted and a fixed synthetic host ID. The normalized rows are available to
expectations as `ledger_delta`.

For an outstanding issue, set `known_failure` on the story and pin each
affected event's `known_actual` to the failing fields and values. Use dotted
keys for nested fields and `{"$missing": true}` for an absent field. Only
identical decisions on both revisions qualify for a pinned failure. Remove the pins and issue
when the story passes. See [the post-cap case](post-cap-replacement.json).

To exercise a new boolean switch, create a new story. Add the switch to `args`
and declare `"requires": "--new-flag"` on that event. The base runs the same
event without the switch, and comparison continues through every prefix.
Keep existing stories comparable on both trees. Remove `requires` once the
base supports the switch.
New subcommands, choice values and incompatible inputs still need a shared
replay path. Both CLIs must complete each event.

- `topology` names the initial merge base and feature head and identifies the
  target ref. Optional `remotes` maps names to synthetic URLs. The target starts
  at the merge base. `ref` identifies the item and can change at any event.
  Omit `max_rounds` to use the CLI default. `risk` defaults to low.
- `scope` records the author. `commit`, `empty`, `merge` and `rebase` create a
  named head and record its scope. Merge and rebase also name a new target
  with `base`. Use `checkout` to detach at a named commit before an event.
  `review_base` pins a command to an earlier base while leaving the current
  target and head intact. See [the capped rebase](capped-rebase-resolution.json).
- `report`, `cap`, `dispatch`, `observe` and `land-check` call the corresponding
  CLI with synthetic pools. Dispatch defaults to a final reviewer. Set
  `"role": "implementer"` for worker dispatch. Extra `args` accepts commit names in braces.
  Set `forge_target` on `land-check` to exercise the linked-issue route using
  the same offline forge fixture as the behaviour suite.
  `follow` runs the named command from the current action chain with a fake
  observation or verdict. Supply `run` to replace an automatic selection ID
  with a deterministic one. See [the rebase loop](rebased-final-review-loop.json).
- Assert `rc`, `action`, full action `text`, ordered `commands`, the next `selection` ID, structured `next` arguments, `pending` (requested finding IDs or recovery steps), `result`,
  `decision`, `cap_decision`, `budget` (used/limit), `identity`, `worker_run`,
  `range`, `mode`, `finding_classes`, `resolves`, `evidence`, `used` (receipt
  run), `close_and_redesign` or `interrupt` where emitted. Use symbolic ranges such as `{B}..{H}`.

## Generated variations

Run `python3 tools/repo.py gate-fuzz --base origin/main` after editing a gate.
The command maps changed Python modules to the inputs their rules read and
tries every pair of relevant input values on the applicable seeds. It varies
ref spelling, run identity, report and dispatch order, and whether the cap is
reached. Each event invokes a fresh CLI against the same ledger, including
when a dispatch is retried. The command profiles seed replays on both
trees and reuses their results within the sweep. A changed module reached
by either tree gets all dimensions unless `MODULES` narrows that set.
When a changed module goes unobserved, the command names it and still
runs all dimensions.

Exit 1 prints one counterexample as JSON on stdout and diagnostics on
stderr, preferring exit-code or action changes across the sweep. A replay
error on one side is also a divergence. Use `--output FILE` to save the JSON
to a new file. The reducer removes events while preserving the differing
values at the same trigger. A counterexample for a replay error uses
expectations from the side that completed the event. Review the expectations
and save the story here to replay it with `gate-diff`.

Exit 0 lists the seeds exercised without a difference, or reports that the
diff has no changed orchestration modules. If both trees stop at the same
prefix, the command names the affected variants. In the absence of a
counterexample, an incomplete sweep returns exit 2, the same status as a
setup problem. In PR CI, nonzero exits and timeouts appear as warnings.
The job summary includes any available counterexample JSON.
