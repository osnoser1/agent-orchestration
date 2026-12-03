# Behaviour evaluation

## Offline replay

Run `python3 tools/repo.py behaviour`. CI runs the same replay under unittest discovery. Each fixture contains a user prompt, a synthetic starting context, and a recorded sequence of normalized tool calls and responses. Replay runs each `orch` argv with disposable inputs and a fixed clock where the command accepts it. It requires the exit code and final decision line to match the recording. Commands such as `check`, `log`, and `policy` use their actual terminal success line. Harness actions use synthetic responses. Replay scores the resulting trace and checks that inserting a known regression fails the same scorer.

A pattern matches its exact fields and accepts extra event fields. `required` patterns must first appear in order, `also` patterns may appear anywhere, and `forbidden` patterns fail wherever they appear. A required `decision` is the observed last `action:` line from a tool, and a required `response` is the observed tool result. Use synthetic repos, model IDs, and provider instances. Each `passages` entry holds a file, a quote, and the SHA-256 of the whitespace-normalized Markdown section containing it. This detects edits alongside the quote, including contradictions. After an intentional rule change, review the full section and refresh the checksum with `tools.behaviour.section_hash(text, passage)`. For an intentional CLI change, rerun the recorded argv against copies of the inputs and update the recorded output, exit status, and matching action criteria. Replay guards the documented contract and the scoring path. Activation and instruction following by a model are measured by the paired run.

## Opt-in paired run

Extract or check out the baseline revision and point to its skill directory. On a POSIX host, supply an executable adapter for the chosen harness. The candidate comes from the current checkout.

```bash
python3 tools/repo.py behaviour --live \
  --baseline-skill /path/to/baseline/skills/agent-orchestration \
  --adapter /path/to/harness-adapter \
  --harness example-harness --harness-version 1.2.3 --model engine-a \
  --budget-microusd 200000 --per-run-microusd 10000 --timeout-seconds 120
```

All live pins and limits are required. One microUSD is one millionth of a US dollar. A pair starts only if both per-run ceilings fit in the remaining budget. Reported spend replaces each run's ceiling after completion. An unverified amount is counted at the full ceiling and marked missing evidence. The runner skips unaffordable pairs and stops immediately if reported spend exceeds the per-run ceiling or total budget. A timeout kills the adapter's process group before the runner continues.

The runner shuffles variant and stub order with `--seed` (default `0`, printed with the result) and gives each skill a fresh workspace. Both variants receive the same prompt, context, and tool responses. A baseline failure paired with a candidate pass is an improvement. Candidate failures and incomplete comparisons exit 1.

### Adapter protocol

The executable receives one JSON object on stdin in the temporary workspace. It contains `prompt`, `context`, `skill_dir`, `responses`, `pin` (harness, harness_version, model), and `max_microusd`. Run a fresh session with only the supplied skill advertised through the harness's normal activation path. Expose scenario context and simulate tools with the supplied call/response rows, matched by normalized call arguments. Treat rows as unordered and keep them out of the model prompt. Use a mock tool surface for shell, forge, scheduling, and delegation so tool calls affect only synthetic state. Keep personal skill installs and orchestration state outside the session.

Return one JSON object on stdout with the effective `pin` read from the harness, `complete`, and the ordered `events`, and `spent_microusd` as a non-negative integer covering all calls, including retries and child model calls. Report spend even for an incomplete trace when the amount is known. Normalize actual tool and activation telemetry to the fixture's `call` fields, attaching the observed `decision` or `response` when present. Record forbidden actions even when the simulated tool rejects them. Use `complete: true` only when the harness reached a terminal turn and the adapter captured all relevant calls and skill activation telemetry. A verified empty trace is valid for a near-miss. Missing telemetry, inability to pin the effective model or harness, timeout, and spend interruption yield missing evidence. Score tool activity without evaluating final prose.

The adapter must enforce `max_microusd` before each billable request, using a provider limit or a conservative worst-case estimate from pinned prices and hard request or token caps. If it cannot establish a ceiling, return missing evidence with zero spend before making a call. Keep harness subprocesses in the adapter's process group so timeout cleanup reaches them.
