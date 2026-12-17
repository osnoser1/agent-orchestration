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

### Compare a compiler candidate

From `engine/`, choose an exact scriptc version and a new report directory
outside the checkout:

```sh
node tooling/compiler-compare.ts <version> /tmp/ao-compiler-report
```

This opt-in comparison needs Node, pnpm, Python, a native linker and access to
the package registry. It installs the candidate and matching cross-runtime
packs into disposable copies, builds for the host and runs coverage, bridge,
daemon and projection parity checks. The report records SHA-256 hashes of the
source pins, build and parity times in milliseconds, and the outcomes of one
baseline and two independent candidate trials. Setup time is excluded.

| Result           | Exit | Output alongside `report.json`                                                                      |
| ---------------- | ---- | --------------------------------------------------------------------------------------------------- |
| `green`          | 0    | `candidate.patch` with the matching package, policy and lock edits for review                       |
| `parity-failure` | 1    | `minimal-repro.json` and `upstream-issue.md` for a repeatable divergence against a passing baseline |
| `inconclusive`   | 2    | Reason for interruption, setup or tool failure, or disagreement between trials                      |

Review a green patch before applying it. The command writes only to its report
directory and files no issues. The default engine suite uses offline fixtures
to exercise these decisions. Set `AO_TEST_COMPILER_COMPARE` to a different exact version when
running the process test to opt into a real comparison. The CLI exits 2 when
the requested version equals the baseline.

## Local JSON-RPC daemon

Run `node /path/to/engine/src/cli.ts daemon --foreground` in the caller's working directory.
The flag is required until automatic startup is available.
Source edits stop the server on local Linux filesystems. File watching is
unverified on macOS, remote filesystems such as NFS, and container bind mounts.
Restart the daemon after changing the checkout on those systems.
Each CLI call sends its environment and umask over the private user socket.
The worker applies them under the execution lock, re-reads `TZ` and `TMPDIR`
and restores its state after the request. The CLI runs locally when the working
directory, assets path or engine identity differs, when the context exceeds
128 KiB, when its `PATH` finds another `python3` (path, resolved file or file
identity) or when `LANG`, `LC_ALL`, `LC_CTYPE`, `LD_LIBRARY_PATH`,
`LD_PRELOAD` or `PYTHONTZPATH` differ from the daemon's, because they are read
only at startup. Use the daemon only within one trusted execution environment.
It cannot reproduce a caller's sandbox, mount namespace or groups. Use
`AO_NO_DAEMON=1` across those boundaries.

The CLI caches daemon settings in `d.sock.settings` beside the socket.
The worker caches one parsed assets file in memory. Both check device,
inode, size, mtime, ctime and a SHA-256 of the text on the next call.
Restart to change the running server's idle timeout. Both the native executable
and the Node CLI use the same RPC client. Set `preferences.daemon.mode` in
assets to `auto` or `on` for `--rpc` to try that server. Both fall back locally without
starting it. The default is `off`. `AO_NO_DAEMON=1` disables both endpoints.
`--idle-seconds N` overrides `preferences.daemon.idle_exit_seconds` (1800).
Send one JSON-RPC document per line (up to 1 MiB), with `engine_version`,
`engine_root` (the absolute, resolved engine directory), `engine_id`
(the directory's decimal `dev:ino`) and `scripts_id` (the decimal `dev:ino` of
`skills/agent-orchestration/scripts`) on the first request.
For a forwarded context include `cwd`, the absolute `assets` path, `python`
and `context` with a string-to-string `env` map and integer `umask` (0–511) on
`daemon.hello`. `python` is a string holding the JSON array of the `python3`
path found on `PATH`, its resolved path and its decimal
`dev:ino:size:mtime_ns`. Each subsequent request uses that context until the
next hello. Raw clients omitting context use the server's environment and
umask.
Use `daemon.hello` before batches and `daemon.health` for daemon and
worker PIDs, worker liveness and the approximate fallback count (capped at
65535). The CLI keeps unkeyed mutations local so a lost reply
cannot cause a second write.

### Optional loopback HTTP

Run `node src/cli.ts daemon --foreground --http-port 0` from `engine/` for
an ephemeral port. Use 1–65535 for a fixed port. The flag overrides
`preferences.daemon.http_port` (default `null`, disabled). Restart to change
the binding. The foreground command is explicit even with CLI routing set
to `off`. `AO_NO_DAEMON=1` prevents startup.

After `listening`, read `orchd.runtime.json` beside `d.sock`. The daemon state
directory is `$XDG_RUNTIME_DIR/ao` or `/tmp/ao-$UID` when unset. The daemon
publishes the file atomically with mode 0600 in that user-owned 0700 directory.
Check the directory, file ownership and permissions and verify the live
`pid` against UDS health before using the file. Ignore stale records after a
crash. Each start generates a fresh token and normal shutdown removes the file.
The record includes `started_at` (UTC), `uds_path`, `http_url`, `token`,
`engine_version`, `skill_version` (the same release), and `schema_hash`
(SHA-256 of `contracts/wire-v1.json`).

Send one JSON-RPC document (up to 1 MiB) per POST to
`http://127.0.0.1:<port>/mcp`. Set `Authorization: Bearer <token>` and
`X-Orch-Client-Version: <engine_version>` on each request. Keep the token
out of logs and command lines. Use `127.0.0.1` or `localhost` with the bound
port for Host. If present, Origin must equal `http://<Host>`. A missing or
different version returns `VERSION_SKEW` (-32001). Notifications receive
an empty 202. HTTP uses the daemon's working directory, environment and
umask for every request. Only grant access to clients trusted to run the
dispatcher with those privileges. A five-second timeout or invalid reply
can follow a committed write. Check history or reuse the idempotency key
before retrying.

### Durable daemon writes

With the default `preferences.daemon.durability: off`, requests go straight
to the worker. Replaying a key returns its stored result without a sync,
even if a previous run used `on`. This applies to the daemon, local
`--rpc`, `AO_NO_DAEMON=1` and the CLI. Ledger maintenance, including
migration and rotation, syncs its own output in either mode.
If `ledger-check --migrate` reports unconfirmed durability after replacing
segments, restore directory access and rerun the command. It retries the
directory sync even when all aliases have already been applied.

Set `preferences.daemon.durability: on` to sync keyed mutations before
success on every transport. Start or restart the daemon with
`daemon --foreground` to load the setting. The CLI, local `--rpc`,
`AO_NO_DAEMON=1` and daemon-down fallback use the same barrier with one
command per group. Each process reads durability once from the global
assets file (`AGENT_ORCHESTRATION_ASSETS` or the default path).
Neither `--assets` nor a harness override changes durability.
If preferences are unreadable, replay falls back to the default `off`.
Each command takes its usual locks. Local writers can run between commands.

Keyed mutations wait up to `preferences.daemon.group_commit_ms` (0–25 ms,
default 2). Zero runs each request alone. Up to 128 requests share a group,
limited to a quarter of the worker's soft file descriptor limit. Large
arrays and multi-file commands can force earlier syncs. Queries, unkeyed
mutations and JSON-RPC arrays close the previous group and run alone.
Only keyed mutations participate, including those inside arrays.

The worker holds a duplicate of the writer descriptor for each active
stream and each replacement. It syncs those descriptors even after
unlink, then the affected directories up to the caller's home, working directory,
temporary directory, `XDG_STATE_HOME` or `XDG_CONFIG_HOME`. For an external path outside those roots, it stops
at the top-level directory. Appends share a sync only
when the two open descriptors refer to the same file. Each key
still needs a separate receipt sync.

If a sync fails, only affected commands fail. Restore storage access and
retry with the same key. With `on`, a replay syncs the active and retained
segments, the order file if present, the receipt and directories under
the ledger lock before returning a stored stream result. It syncs atomic
outputs by path. Replay skips outputs removed by design, including a consumed
queue attempt, a cleaned landing receipt, the gate index removed by
`prod-check --landed` and tick state consumed when all items close.
Restore other missing outputs or a missing stream before retrying.

New receipts in both modes save the resolved ledger path, written streams
and atomic outputs. Changing a symlink later leaves replay pointed at the
original stream. Old receipts lack this information. Replay syncs today's
stream and the receipt and cannot verify other outputs. Keep ledger links
stable until those receipts expire.

An unacknowledged write can be read by other processes before its group fsync, the same as today. Only acknowledged writes are durable.

The normal reader skips malformed JSON. An append starts a fresh line after
a torn tail. Validation can still report the damaged line. A crash before a
result receipt is complete leaves a reservation for manual inspection.

Run the full crash series from `engine/` with
`AO_CHAOS_RUNS=50 node --test src/daemon-group.process.test.ts`.
The regular suite runs one kill per process type. The test inserts its
pre-sync barrier only in a disposable copy.

### Reading committed events

Send a standalone JSON-RPC request on either transport, for example
`{"jsonrpc":"2.0","id":1,"method":"daemon.events","params":{"since_seq":0,"kinds":["log"],"wait_ms":2000}}`.
The result contains `epoch`, `events`, `next_seq`, `oldest_seq` and `truncated`.
Save the random startup `epoch` and send it with `since_seq` set to the previous
`next_seq`. This cursor advances across filtered events too. Start a new cursor
when changing filters. If the epoch changed, the cursor is ahead, or the next
event predates `oldest_seq`, the daemon returns the retained matches with
`truncated: true`. Re-read authoritative state before continuing.

The daemon keeps the last `preferences.daemon.event_capacity` events in memory
(default 4096, range 1–65536). Each event contains a sequence number `seq`
starting at 1, UTC timestamp `at`, command name `kind`, `repo` (null if
unknown) and optional `ref`. Only the routing flags `--repo` and `--ref`
supply labels, up to 256 characters each. From every URL in a label, such as
each entry of a ref list, the daemon removes user information, query and
fragment before storing the label. A repo label
reflects the supplied flag and may differ from the ledger identity.
Use optional `repo` (a string or null) and `kinds` (an array of strings)
for exact matches. Invalid cursors return -32602.

Each `mutate` item with a worker `result` invalidates state, alone or in a
JSON-RPC batch. This includes nonzero statuses such as a recorded gate hold,
late results and results after a client disconnect. An invalidation can also
follow a replay or a command that wrote nothing. Queries, JSON-RPC errors,
notifications without a reply and crashes before a reply produce no events.
Local writes, including sandbox fallbacks and `AO_NO_DAEMON=1`, bypass the
bus. Reconcile periodically even when a cursor remains current.

`wait_ms` defaults to zero. With no matches or gaps, a positive integer waits
up to 4000 ms within the five-second request budget. Idle exit and shutdown
answer pending reads with the current snapshot. At most 64 readers can wait
across both transports. Error -32002 means retry later with the same cursor.
Disconnecting releases the waiting slot. HTTP limits headers, requests and
idle sockets to five seconds. SIGHUP, SIGINT and SIGTERM remove the socket
and HTTP discovery file.

### Daemon client probe

From `engine/`, run `pnpm test:daemon-native` with the native build tools
installed. The test builds a stripped probe with Node islands disabled, runs
it outside the source directory and checks the two frames at a private socket.
It also builds the native CLI and checks dispatch, fallback and keyed replay.
The regular `pnpm test` run skips these checks when the binaries are absent.

Run `pnpm bench:daemon-client` for three interleaved Node and compiled runs at
niceness 19 against the foreground daemon. Each run discards 100 warmups,
times 1,000 fresh UDS connections and checks the replies against direct
dispatch. The script reports nearest-rank p50, p95 and p99 in milliseconds,
with separate 20-sample startup and one-shot RPC timings. The warm p50 must be
below 1 ms in each run. The probe takes an explicit matching engine directory
and a mode (`identity`, `startup`, `request` or `bench`). For a custom run
pass the JSON-RPC request, sample count and warmup count as positional
arguments after `bench` (defaults are one sample and zero warmups).

## Private hybrid diagnostic

All public commands entered through `orch.py` stay in Python. The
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

## Ledger point reads and the write promotion gate

Python owns both ledger locks, layout switches, rotation and every JSONL append.
A private helper can replay the current generation and return candidates under
those locks. Python checks the source revision and the returned byte ranges,
then applies the existing predicates. A failed preparation goes back to the
scanner. Once an append starts, a missing finish reply never retries it.

The Python engine is the default. Hybrid and TS can use an executable
`orch-native` beside `orch.py` or an absolute native build supplied by the
embedding caller. The helper must be a regular, executable host binary owned
by the user or root with no group or other write access.
Build it as described in the `pnpm build:native` paragraph above;
place it beside `orch.py` as `orch-native`, or supply its absolute path to the
embedding caller. The development fallback uses only the checkout's pinned Node
for `query_ref`. Attempt lookups
use native code or the scanner. Node never prepares an append. Installed
writes still use the scanner because the integrated latency gate remains open.

`preferences.ledger.index` defaults to true when eligible. A false value, a
Python engine pin or `AO_LEDGER_INDEX=0` disables index work on the next
command and leaves existing files untouched. An empty override inherits and
`1` requests eligible reads. Invalid values warn once and scan. The positive
integer settings under `preferences.ledger` are `index_timeout_ms` (5000),
`index_retry_min_us` (50), `index_retry_max_us` (500) and
`index_rebuild_attempts` (2). The minimum cannot exceed the maximum.

The private generation directory is
`${XDG_CACHE_HOME:-~/.cache}/agent-orchestration/ledger/<sha256>/v1`,
keyed by the resolved ledger path. Keep the permanent SQLite lock files
beside the ledger in place. Re-enabling the index checks the current boot,
generation and source manifest before using candidates.

Run the integration suite from the repository root with
`ORCH_BIN=/absolute/path/to/orch python3 -m unittest tests.test_index_settings tests.test_index_handoff`.
For the offline promotion benchmark, run
`nice -n 19 python3 -I tools/performance.py --ledger-index /absolute/path/to/orch <release-tag>`.
It exercises the candidate write route in a temporary home, compares both
scanners on the same two-million-row fixtures and fails on silent fallback.
Each pair of timings gives the median and nearest-rank p95 in milliseconds.
The calibration factor is 5.11 ms divided by the median of 31 Python startup
samples. The cold build uses a separate 300-second admission allowance.
