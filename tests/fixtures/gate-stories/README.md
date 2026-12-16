# Gate stories

Run `python3 tools/repo.py gate-diff --base origin/main --full`. The working
directory supplies the shared stories and synthetic inputs. The runner archives
the base ref and HEAD, then applies staged, unstaged and non-ignored untracked
skill edits from the working tree to the latter. Each replay
has its own HOME, Git repository and ledger. Git transport is disabled.
`check --base` reports the same findings as warnings.

Add a JSON file here. Use a reviewed policy or reproduction to write each
`expect`. Every event ends a prefix. Only listed fields must match on the branch.
The comparison includes CLI output, even when a story asserts only the
short action. It summarizes the appearance or disappearance of shadow
admission advisories that match the exact form declared in
`tools/gate_observations.py`. An advisory that differs across the two outputs
is reported as an output change when both outputs contain shadow advisories.
Use `{"$optional": value}` for a field that must match if present, or
`{"$missing": true}` to require an absent field. Each prefix compares its
ordered ledger rows with `ts`, `idempotency_key`, and `skill_version`
omitted and a fixed synthetic host ID. The normalized rows are available to
expectations as `ledger_delta`. Gate-diff summarizes additions and removals
of the observational ledger paths declared in `tools/gate_observations.py`
by field, row, and story. Gate-fuzz uses the same comparison and continues
past variants with only observational changes. Both tools still compare
values present on both sides, and explicit story expectations see the full
ledger rows and output. Update the declaration in the PR that introduces
an observational field or output form. Remove an entry when its data
starts controlling a decision.

Generated review cycle IDs use symbols such
as `{cycle-1}` throughout a replay so assertions can check which cycle a
receipt belongs to.

Set `initial_rows` to a list of ledger rows that the replay writes before the
first event, such as legacy history or `identity-correction` rows. See
[the correction case](correction-bind.json).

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
  at the merge base. Each listed remote starts with `<remote>/main` at that base
  and a symbolic `<remote>/HEAD` pointing to it. `ref` identifies the item and can change at any event.
  Omit `max_rounds` to use the CLI default. `risk` defaults to low.
  Set `pools_fixture` to a filename from `tests/fixtures/behaviour/inputs`
  to replay with a different synthetic pool configuration.
- Set `target_policy` to the contents of `.agents/orchestration.md` at the
  initial base. The feature head inherits it unless you supply `head_policy`.
  Set `ancestor_policy` to insert a parent named `A` before the base.
  Set `unreadable_target_policy: true` to end the base's policy with a byte
  that is not valid UTF-8. Set `non_utf8_path: true` to commit a file whose
  name is not valid UTF-8 on top of the head; that commit becomes `H`.
  See [the unreadable target policy](input-unreadable-policy.json).
  Set `non_utf8_remote` to a URL to add a remote whose name is not valid UTF-8.
  See [the undecodable sole remote](target-undecodable-sole.json).
- `topology.commits` maps each new name to a `policy` string and a `parent`.
  Use a previously defined commit name, a list of two or more for a merge, or
  explicit `null` for an unrelated root with the base tree. See [the merged
  target](target-advanced-base-merged.json). Set `topology.shallow` to a list
  of commit names whose parents Git hides, as in a clone made with
  `--depth=1`. See [the shallow clone](input-base-shallow.json).
  Set `topology.branches` to map remote-tracking
  refs to commit names. A value starting with `refs/remotes/` makes a
  symbolic ref. A null value deletes the ref itself.
  See [release siblings](target-release-siblings.json).
  Set `topology.advertised` to map a remote to a commit name. The remote then
  points at a local bare repository whose `HEAD` advertises `main` at that
  commit, and the story allows only the `file` transport.
  See [the CI clone with a stale ref](target-ci-real-new.json).
  Use `{"commit": NAME, "server_only": true}` to move that commit into the
  bare repository, so the checkout cannot read it until it fetches.
  Keep a server-only commit off `topology.branches`.
  See [the redirect read from a stale ref](target-redirect-moved.json).
- `scope` records the author. `commit`, `empty`, `merge` and `rebase` create a
  named head and record its scope. Merge and rebase also name a new target
  with `base`. Use `checkout` to detach at a named commit before an event.
  `review_base` pins a command to an earlier base while leaving the current
  target and head intact. See [the capped rebase](capped-rebase-resolution.json).
  Set `"cwd": "checkout"` on `scope`, `select`, `report`, `self-review`, `cap`, `dispatch`
  or `land-check` to run the command from inside the checkout without
  `--repo` or `--repo-dir`. See [the default checkout](default-checkout-proof.json).
- `select` requests a reviewer for the pinned base and head using synthetic
  offers. Set `harness` on a command event to prepend `--harness` and its value.
  Set `forge_branch` on `report` or `land-check` to supply offline forge state
  with that base branch and the current head. Set `forge_base` with it to the
  commit name of the forge's base branch tip. It is independent of the
  review base. Landing also writes a receipt.
  Use `infer_base: true` on `land-check` to omit `--base` and retain `--head`.
  Set `head_input` on a command event to pass the head's tree (`tree`), the
  blob of its `index.txt` (`blob`), a full SHA the checkout lacks
  (`unfetched`) or a ref that does not exist (`missing-ref`) as `--head`.
  See [the tree head](input-head-tree.json). Set `base_input` to `tree` or
  `unfetched` to pass the review base the same way as `--base`.
  See [the unresolved base](input-base-unresolved.json).
  Set `missing_objects` on an event to revisions of loose objects to delete
  from the checkout before it runs, such as `{B}:.agents/orchestration.md`
  or `{B}:` for the base's root tree.
  See [the missing policy file](target-missing-object.json).
- An event's `messages` lists substrings to look for in combined stdout and
  stderr. Set `expect.messages` to the matching entries in list order.
  Use an empty expected list to check that none appear. Include enough of
  the hold reason to distinguish it from a routine advisory.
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
reached. The input dimension gives the `target-fresh` seed each input that
target facts cannot resolve: a tree or unfetched head, a path that is not
valid UTF-8, no remote, and an unreadable target policy. Each event invokes a fresh CLI against the same ledger, including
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
with competing proposals. Replay errors report the failing event when the
worker provides it. A worker failure without an event is reported for the
story as a whole. Reduction preserves the same failure while trying
smaller branch groups and event subsequences. A queue snapshot can be reduced
to individual PRs when the captured PR heads reconstruct its tree. Otherwise
its ref stays intact as one candidate. Combination replay always returns an
advisory result. Add `self-review` events with a `run` ID to exercise the
implementer's pass budget.
