# Cross-engine testing

The Python CLI is the reference. Run Python tests as usual with `ORCH_BIN` unset or empty. To run eligible black-box tests against another engine, set `ORCH_BIN` to an executable path or a name on `PATH`:

```sh
ORCH_BIN=/path/to/orch python3 -m unittest tests.test_command_api.TestCommandApi.test_hook_probe
```

The value is one executable, with no embedded arguments. To test a Node source entry point, use an executable wrapper that runs the pinned Node with that entry point and forwards `"$@"`. Set `ORCH_BIN` on the test runner. The switch covers both subprocess and formerly in-process `orch.py` fixtures. Tests that patch Python engine internals still need Python, as do calls to repository tooling such as `repo.py`.

External runs require a working Bubblewrap sandbox on Linux or `sandbox-exec` on macOS. The runner stops if it cannot start the sandbox. It supplies the fixture HOME and masks host configuration. On Linux the child can write under the system temporary directory, so put writable test fixtures there. In ordinary Python mode the existing audit guard remains active.

Run the TypeScript checks from `engine/` with `pnpm format:check`, `pnpm lint`, `pnpm typecheck`, and `pnpm test`. The fixtures in `contracts/` cover the 16,384-byte schema-1 CLI envelope, JSON-RPC dispatcher replies and normalized domain events. The event samples use synthetic domain records and Python's current ledger line encoding. Existing Python writers continue using their current records.

The Python tests verify the shared wire and hazard fixtures. To update fixtures for an intentional contract change, run `python3 -m tests.test_engine_contracts` from the repository root and `pnpm format` from `engine/`. The parity helpers cover the Python operations and input forms exercised by these fixtures. Rewrite unsupported regex constructs explicitly, with a Python reference case for each rewrite.

## Native development

Run `pnpm start hook probe < event.json` from `engine/` to use the Node fallback.
The explicit TS entry keeps the bootstrap hook probe local. Every other CLI
command runs once through `python3 -I` with inherited stdio. Node starts Python
directly with the entry environment. Use UTF-8 arguments
and environment names and values. The proxy rejects U+FFFD (including literal replacement
characters) or a failed UTF-8 round trip before spawning. For byte paths outside
this contract, invoke `python3 skills/agent-orchestration/scripts/orch.py` directly.
Run `node src/cli.ts --rpc` from `engine/` with one JSON-RPC document on stdin.
EOF ends the request. Invalid UTF-8 returns parse error `-32700`. A single Python dispatcher processes the entire batch
in order. A request (alone or in a batch) whose numeric ID exceeds the Python parser limit or
overflows a JavaScript number gets
`-32600` with a null ID before execution. Other items keep their responses.
Notifications produce no output. The TS entry validates replies
before forwarding their original bytes. A Python startup failure at spawn
returns `-32603` with a null ID and a nonzero exit. A malformed reply also
returns `-32603` and a nonzero exit. The command may have run.

**Cancellation.** Start the entry in its own process group and signal the group.
Node forwards each SIGINT, SIGTERM and SIGHUP it handles to Python. A signal
handled before spawn cancels startup. The entry returns the child exit code
or 128 plus the signal number for cancellation or signal death. On Linux the
Python bridge maps SIGRTMIN through SIGRTMAX to those exit codes. Before
Python installs its handlers, Node can report a real-time signal death as 0.

Any PID-only signal during startup can race with spawn and leave Python
running. SIGKILL sent only to the entry PID always bypasses forwarding.
Python can still commit the mutation under the ledger lock, even though the
caller sees a kill status and loses the RPC reply. Before retrying, reconcile with `history` or
reuse the original `--idempotency-key` on commands that support it.

Both development entries require the checkout and Python on PATH for proxies.

The synthetic board page marked `encoder_only` tests framing. The process
tests compare a separate live board response with Python. Event v1 fixtures
exercise decoding in the process tests. Python still owns all ledger writes.

Run `pnpm check:native` to check entry-point coverage. The gate rejects Node
divergences and every compiler error, including errors in unreached code.
Run `pnpm build:native native /tmp/orch` to check coverage, link a native binary
and verify its header. This uses the host target by default through the
`native` argument, host Clang for the native link, and the workspace's pinned
scriptc. Install Clang or put a Zig CC shim named `clang` on `PATH` where the
native linker is missing. Use `pnpm setup:cross` and put Zig 0.16.0 on `PATH`
before replacing `native` with a cross target:

- `linux-x64-gnu`, `linux-x64-musl`, `linux-arm64-gnu`, `linux-arm64-musl`
- `darwin-arm64`, `darwin-x64`

Keep the compiler and cross-runtime packs on the same version. The build
isolates compiler state and uses a disposable Zig cache by default. Set
`ZIG_GLOBAL_CACHE_DIR` to share Zig's global cache across builds. Windows is
unsupported. CI builds, smoke-tests and discards the executables.

The Linux native CI job sets `AO_REQUIRE_ENGINE_SANDBOX=1` to fail the isolation
proof if Bubblewrap cannot run. With the variable unset, the sandbox-specific
Python tests skip on hosts where the sandbox is unavailable.

## Private hybrid diagnostic

All public commands entered through `orch.py` stay in Python. Only the
in-process dispatcher diagnostic `_shadow(["_review_summary"], assets, policy)`
can select the TS review fold. It takes the caller's loaded assets and trusted
review scope. There is no CLI or RPC registration. A mixed RPC batch always
runs in order on one Python bridge. No planner, cap or landing decision reads
the projection.

The default engine is Python. Empty `AO_ENGINE` and `AO_NATIVE` inherit the
assets settings. Either `AO_ENGINE=python` or `preferences.runtime.engine: python`
forces Python, including when `AO_ENGINE=hybrid` conflicts with that pin.
Otherwise the environment selects `hybrid` or `ts` ahead of assets. Both use
the same private stream. Native execution defaults to enabled when the caller
supplies a verified development build. Either `AO_NATIVE=0` or
`preferences.runtime.native: false` selects Node source instead.
A missing development runtime or invalid configuration gives one warning
and uses Python before execution. A started child is never retried.

Python reads canonical ledger entries, validates review shapes and coalesces
updates by ref and run. Each private JSON line is at most 16,384 bytes.
Only the run ID and result cross the pipe with the event name. This stream
is separate from Event v1. EOF must follow a matching end count. The output
contains four aggregate counts. Each read starts a fresh projection.

Run `python3 tools/repo.py perf` at the repository root for interleaved
Python and hybrid timings. The median margin defaults to 2 ms
(`--hybrid-margin-ms`). The hook floor still applies. The explicit proxy
and standalone TS fold timings include startup and are informational.
