# Cross-engine testing

The Python CLI is the reference. Run Python tests as usual with `ORCH_BIN` unset or empty. To run eligible black-box tests against another engine, set `ORCH_BIN` to an executable path or a name on `PATH`:

```sh
ORCH_BIN=/path/to/orch python3 -m unittest tests.test_command_api.TestCommandApi.test_hook_probe
```

The value is one executable, with no embedded arguments. To test a Node source entry point, use an executable wrapper that runs the pinned Node with that entry point and forwards `"$@"`. Set `ORCH_BIN` on the test runner. The switch covers both subprocess and formerly in-process `orch.py` fixtures. Tests that patch Python engine internals still need Python, as do calls to repository tooling such as `repo.py`.

External runs require a working Bubblewrap sandbox on Linux or `sandbox-exec` on macOS. The runner stops if it cannot start the sandbox. It supplies the fixture HOME and masks host configuration. On Linux the child can write under the system temporary directory, so put writable test fixtures there. In ordinary Python mode the existing audit guard remains active.

Run the TypeScript checks from `engine/` with `pnpm format:check`, `pnpm lint`, `pnpm typecheck`, and `pnpm test`. The fixtures in `contracts/` cover the 16,384-byte schema-1 CLI envelope, JSON-RPC dispatcher replies and normalized domain events. The event samples use synthetic domain records and Python's current ledger line encoding. Existing Python writers continue using their current records.

The Python tests verify the shared wire and hazard fixtures. To update fixtures for an intentional contract change, run `python3 -m tests.test_engine_contracts` from the repository root and `pnpm format` from `engine/`. The parity helpers cover the Python operations and input forms exercised by these fixtures. Rewrite unsupported regex constructs explicitly, with a Python reference case for each rewrite.
