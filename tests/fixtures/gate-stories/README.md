# Gate stories

Run `python3 tools/repo.py gate-diff --base origin/main --full`. The working
directory supplies the shared stories and synthetic inputs. Commit rule edits
first. Both CLIs come from Git archives of the base ref and HEAD. Each replay
has its own HOME, Git repository and ledger. Git transport is disabled.
`check --base` reports the same findings as warnings.

Add a JSON file here. Use a reviewed policy or reproduction to write each
`expect`. Every event ends a prefix. Only listed fields must match on HEAD.
The comparison still reports changes in other observed fields. A top-level
`known_failure` such as `"#908"` marks an outstanding issue for that story.
Remove it when the expectations pass. Invalid input and CLI crashes still fail.

- `topology` names the initial merge base and feature head and identifies the
  target ref. Optional `remotes` maps names to synthetic URLs. The target starts
  at the merge base. `ref` identifies the item and can change at any event.
  `max_rounds` defaults to three.
- `scope` records the author. `commit`, `empty`, `merge` and `rebase` create a
  named head and record its scope. Merge and rebase also name a new target
  with `base`. Use `checkout` to detach at a named commit before an event.
  `review_base` pins a command to an earlier base while leaving the current
  target and head intact. See [the capped rebase](capped-rebase-resolution.json).
- `report`, `cap`, `dispatch`, `observe` and `land-check` call the corresponding
  CLI with synthetic pools. Extra `args` accepts commit names in braces.
  `follow` runs the named command from the current action chain with a fake
  observation or verdict. See [the rebase](patch-preserving-rebase.json).
- Assert `rc`, `action`, ordered `commands`, structured `next` arguments, `pending` (requested finding IDs or recovery steps), `result`,
  `decision`, `cap_decision`, `budget` (used/limit), `identity`, `worker_run`,
  `range`, `mode`, `finding_classes`, `resolves`, `evidence`, `used` (receipt
  run), `close_and_redesign` or `interrupt` where emitted. Use symbolic ranges such as `{B}..{H}`.
