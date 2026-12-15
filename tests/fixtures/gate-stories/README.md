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
  `follow` runs the named command from the current action chain with a fake
  observation or verdict. Supply `run` to replace an automatic selection ID
  with a deterministic one. See [the rebase loop](rebased-final-review-loop.json).
- Assert `rc`, `action`, full action `text`, ordered `commands`, the next `selection` ID, structured `next` arguments, `pending` (requested finding IDs or recovery steps), `result`,
  `decision`, `cap_decision`, `budget` (used/limit), `identity`, `worker_run`,
  `range`, `mode`, `finding_classes`, `resolves`, `evidence`, `used` (receipt
  run), `close_and_redesign` or `interrupt` where emitted. Use symbolic ranges such as `{B}..{H}`.
