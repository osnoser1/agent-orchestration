# Orchestration command API

## Structured CLI output

`board --json` and `item --json` write a schema-1 envelope on stdout. Read the command payload from `data`, the decision from `decision`, and diagnostics from `warnings`. The decision contains `kind` (`action`, `ok`, or `error`), `code` (the CLI exit status), `summary`, and `next` (the action text or null). The envelope's `ok` reflects the exit status. The decision still governs the next step, including when a gate reports a hold with exit status zero.

| Option | Default | Override |
| --- | --- | --- |
| Output budget | 16,384 UTF-8 bytes, including the final newline | `--limit BYTES`, at least 2,048 |
| Projection | All payload fields | `--fields KEY,KEY` selects top-level fields in `data` |
| Board cursor | Start at the first plan | `--cursor` with the previous page's `next_cursor` |
| Board repository | All plans | `--repo OWNER/REPO` matches the plan or snapshot repository case-insensitively |
| Board exceptions | All plans | `--exceptions` selects plans with stale or lagging work, incomplete reconciliation, holds, blocked items, missing tables, or due closure |

A board response can contain fewer plans than the complete view. Continue with the same filters and `next_cursor` until it is null. A cursor detects changes to the ordered, filtered list of plans. If a plan appears or disappears between pages, the command asks you to restart without the stale cursor. For a plan that cannot fit on its own page, the board returns its name with `omitted: true`. Increase `--limit` to retrieve its details. `truncated` also covers budget-driven omissions in metadata or an item response. A smaller projection can recover selected fields within the budget.

Use `--repo-dir DIR` to apply checkout policy separately from a board repository filter. An existing checkout passed with the legacy `--repo DIR` spelling still selects checkout policy. The JSON file from `board --publish FILE` keeps its dashboard format.

## Mutation replay

Each new ledger row carries a local `host_id` and an `idempotency_key`. The host ID is generated once under `${XDG_STATE_HOME:-~/.local/state}/agent-orchestration/host-id`; keep that state directory local to the machine. Set `AO_HOST_ID` to a stable, distinct value to override it (default: generated ID). Ledger callers may supply an `idempotency_key` when retrying the same row; otherwise each row receives a new key. The single-shard backend rejects an already recorded key. Existing rows remain unchanged. The future plan-state field `owner_host` identifies the host responsible for a plan; it is not assigned or used for scheduling in this stage.

Mutations run without a receipt by default. Pass `--idempotency-key KEY` to record and replay the complete exit status, stdout and stderr. Use 1–128 ASCII letters, digits, periods, underscores, colons, or hyphens. Keep the key unique to one logical invocation. Retry with the same working directory and arguments, including output options and input references. The key identifies the input to replay, so only reuse it with the same stdin or file contents.

Receipts are scoped to the directory containing the effective assets file (`--assets` or `AGENT_ORCHESTRATION_ASSETS`). Private result files live in `.idempotency/` and share a bounded set of locks. Completed results expire after seven days by default. Set `AO_IDEMPOTENCY_RETENTION_DAYS` to a positive whole number of days (up to six digits) to override this window. Keyed invocations prune expired completed results at most once per hour and skip busy locks until the next sweep. After expiration, invoking the key can run the mutation again. Recorded failures include guidance to use a new key after addressing the cause. If the invocation is interrupted before its result is recorded, the key remains reserved. Inspect the operation's effects before deciding whether to use a fresh key.

## Embedded dispatcher

Load `orch.py` as a module and call `command_dispatcher().dispatch(request)` with a decoded JSON-RPC 2.0 request. `query` accepts read-only commands and structured board reads. It rejects explicit reconciliation and omits reconciliation enabled by board policy. `mutate` invokes the shared CLI command path, including validation and gates. Both methods accept named params `command`, optional `argv` (the command arguments as strings), and optional `harness`. Use file arguments for input. The dispatcher does not consume the embedding process's stdin.

Responses preserve the request ID. The result has `status` and `stderr`, plus `stdout` for text or `output` for a schema-1 response. Invocation problems use JSON-RPC errors. Notifications have no reply. A JSON-RPC array is a group of independent requests. Compound orchestration steps are scheduled for a later stage.

## Isolated hook entry point

Run `python3 -S orch.py hook probe < event.json` to check the hook entry point using a JSON object of up to 16,384 characters. The probe exits zero on valid input without emitting or storing event data. The repository performance check compares its median against an interleaved Python `-S` floor, with 2 ms of scheduling tolerance. Harness event adapters and event persistence are tracked in #611.
