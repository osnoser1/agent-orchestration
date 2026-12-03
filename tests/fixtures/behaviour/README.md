# Behaviour evaluation

## Offline replay

Run `python3 tools/repo.py behaviour`. CI runs the same replay under unittest discovery. Each fixture contains a user prompt, a synthetic starting context, and a recorded sequence of normalized tool calls and responses. Replay verifies the skill passages that teach the behaviour, scores the trace, and checks that inserting a known regression fails the same scorer.

A pattern matches its exact fields and accepts extra event fields. `required` patterns must first appear in order, `also` patterns may appear anywhere, and `forbidden` patterns fail wherever they appear. A required `decision` is the observed last `action:` line from a tool, and a required `response` is the observed tool result. Use synthetic repos, model IDs, and provider instances. Review fixture passages when intentionally rewording a rule. Replay guards the documented contract and the scoring path. Activation and instruction following by a model are measured by the paired run.

## Opt-in paired run

Extract or check out the baseline revision and point to its skill directory. Supply an executable adapter for the chosen harness. The candidate comes from the current checkout.

```bash
python3 tools/repo.py behaviour --live \
  --baseline-skill /path/to/baseline/skills/agent-orchestration \
  --adapter /path/to/harness-adapter \
  --harness example-harness --harness-version 1.2.3 --model engine-a \
  --budget-microusd 200000 --per-run-microusd 10000 --timeout-seconds 120
```

All live pins and limits are required. One microUSD is one millionth of a US dollar. The runner reserves two full per-run ceilings before starting a pair and makes no refunds, including after timeouts. It skips pairs it cannot fund and reports an incomplete run. The adapter enforces each per-run ceiling before issuing a billable request, including retries and child model calls. Use a provider-side hard limit or reserve a conservative worst-case cost from pinned prices and hard token or request caps. If the adapter cannot establish a ceiling, it returns an incomplete trace before making a model call.

The runner randomizes variant order and copies each skill into its own temporary workspace. Both variants receive the same prompt, context, and synthetic tool responses. Each result reports pass, failure with the first violated action criterion, missing evidence, or budget skipped. Any non-pass makes the command exit 1.

### Adapter protocol

The executable receives one JSON object on stdin in the temporary workspace. It contains `prompt`, `context`, `skill_dir`, `responses`, `pin` (harness, harness_version, model), and `max_microusd`. Run a fresh session with only the supplied skill advertised through the harness's normal activation path. Expose scenario context and simulate tools with the supplied call/response rows, matched by normalized call arguments. Treat rows as unordered and keep them out of the model prompt. Use a mock tool surface for shell, forge, scheduling, and delegation so tool calls affect only synthetic state. Keep personal skill installs and orchestration state outside the session.

Return one JSON object on stdout with the effective `pin` read from the harness, `complete`, and the ordered `events`. Normalize actual tool and activation telemetry to the fixture's `call` fields, attaching the observed `decision` or `response` when present. Record forbidden actions even when the simulated tool rejects them. Use `complete: true` only when the harness reached a terminal turn and the adapter captured all relevant calls and skill activation telemetry. A verified empty trace is valid for a near-miss. Missing telemetry, inability to pin the effective model or harness, timeout, and spend interruption yield missing evidence. Score tool activity without evaluating final prose.

The budget depends on the adapter's enforcement. Run only a trusted adapter that can pin and report the effective harness and model and enforce the stated ceiling.
