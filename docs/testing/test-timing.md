# Test timing and isolation

`pnpm -C engine lint` warns about timing and isolation hazards in `*.test.ts` files; warnings do not change its exit status. It checks for real timers, wall-clock assertions, polling for a file, fixed listen ports, child processes in unit tests, short test timeouts, long fixed sleeps, and skipped, focused, or todo Node tests. The rules recognize named aliases of Node timer and filesystem imports and `node:test` bindings. Dynamic expressions cannot always be resolved statically.

`pnpm -C engine test` runs unit test files concurrently, then runs `*.process.test.ts` files one at a time. Put tests that launch child processes or require real timers or fixed ports in a process-test file. Prefer fake clocks, explicit completion signals, and port `0` where possible. Long fixed sleeps and skipped tests are still reported in the process lane.

An explicit positive Node test timeout below 5000 ms warns by default. Set `AO_TEST_MIN_TIMEOUT_MS` to a positive number of milliseconds to change the threshold. Fixed sleeps of 1000 ms or longer warn by default; set `AO_TEST_MAX_FIXED_SLEEP_MS` to a positive number of milliseconds to change that threshold. These settings affect warnings, not test runner timeouts.

For an intentional finding, add one JSON fragment under `engine/tooling/test-timing/exemptions/`. Set `path` to the test path relative to `engine`, `rule` to the rule name without the `test-timing/` prefix, `line` to the finding's line number, and `request` to the reviewed issue or request authorizing it. For example:

```json
{"path":"src/example.test.ts","rule":"no-skipped-node-tests","line":12,"request":"#123"}
```

An invalid or unmatched fragment warns with the next action. Update the line when code moves, or remove the fragment when the finding is gone.
