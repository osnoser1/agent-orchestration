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

## Combination replay

Run `python3 tools/repo.py gate-diff --base origin/main --combine` on committed
changes. GitHub discovery reads same-repository open PR heads for the target
and the available accumulated merge-group ref. The Git preference
`gateCombine.includeForks` defaults to false. Set it to true with
`git config gateCombine.includeForks true` to include fork PR heads.
Automatic replay isolates each story and tree in a separate Bubblewrap
environment with the system Python on Linux and no network. Use `--pr NUMBER`
to focus sandboxed discovery on specific PRs. For trusted local
refs, including on macOS or without a forge, pass `--with REF` for each
candidate and optionally `--queue-ref REF`. `--head REF` pins the primary
ref and uses local refs. `--story FILE.json` focuses a reproduction.

The runner compares provisional Git trees and never updates a checkout, PR,
or queue. Open branches qualify when their changed paths intersect the
dependencies reached by the same story. Coverage comes from real Python
imports and calls on the base and both sides of a pair, and includes synthetic input
changes. Mark a story `"critical": true` to run it for every selected pair.
The queue candidate runs the full selected suite. Cache entries are scoped
to one run and reuse identical skill trees, policy inputs and story histories.

Warnings identify solo failures, incompatible combinations, and transitions
with competing proposals. Reduction preserves the same failure while trying
smaller branch groups and event subsequences. A queue snapshot can be reduced
to individual PRs when the captured PR heads reconstruct its tree. Otherwise
its ref stays intact as one candidate. Combination replay always returns an
advisory result. Add `self-review` events with a `run` ID to exercise the
implementer's pass budget.
