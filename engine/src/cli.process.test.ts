import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import process from "node:process";
import test from "node:test";
import { fileURLToPath } from "node:url";

const cli = new URL("./cli.ts", import.meta.url);

await test("Node fallback probes JSON objects within the input limit", () => {
  for (const [input, status] of [
    ['{"event":"probe"}', 0],
    ["[]", 1],
    ["{", 1],
    ["{}", 0],
    ["{}".padEnd(16_384), 0],
    ["{}".padEnd(16_385), 1],
    [`{"event":"${"🚀".repeat(16_372)}"}`, 0],
  ] as const) {
    const result = spawnSync(process.execPath, [fileURLToPath(cli), "hook", "probe"], {
      input,
      encoding: "utf8",
    });
    assert.deepEqual([result.status, result.stdout, result.stderr], [status, "", ""]);
  }
});

await test("the CLI exits immediately on Windows with the supported platforms", () => {
  const source = `
    Object.defineProperty(process, "platform", { value: "win32" });
    await import(${JSON.stringify(cli.href)});
  `;
  const result = spawnSync(
    process.execPath,
    ["--input-type=module", "--eval", source, "hook", "probe"],
    {
      encoding: "utf8",
    },
  );
  assert.equal(result.status, 2);
  assert.equal(result.stdout, "");
  assert.equal(
    result.stderr.trim(),
    "Windows is not supported; supported platforms are Linux and macOS",
  );
});

await test("Node entry preserves Python command, batch and signal behavior", () => {
  const checks = fileURLToPath(new URL("../tooling/bridge_checks.py", import.meta.url));
  const result = spawnSync("python3", ["-I", checks, process.execPath, fileURLToPath(cli)], {
    encoding: "utf8",
  });
  assert.equal(result.status, 0, result.stderr);
});

await test("a pending signal cancels dispatch before Python starts", () => {
  const dispatcher = new URL("./dispatcher.ts", import.meta.url);
  for (const [name, number] of [
    ["SIGINT", 2],
    ["SIGTERM", 15],
    ["SIGHUP", 1],
  ] as const) {
    const source = `
      import childProcess from "node:child_process";
      import { syncBuiltinESMExports } from "node:module";
      childProcess.spawn = () => { throw new Error("unexpected spawn"); };
      syncBuiltinESMExports();
      const { dispatch } = await import(${JSON.stringify(dispatcher.href)});
      dispatch(["severity"]);
      process.kill(process.pid, "${name}");
    `;
    const result = spawnSync(process.execPath, ["--input-type=module", "--eval", source], {
      encoding: "utf8",
    });
    assert.deepEqual([result.status, result.stdout, result.stderr], [128 + number, "", ""]);
  }
});

await test("synchronous spawn failure returns one RPC error", () => {
  const source = `
    import childProcess from "node:child_process";
    import { syncBuiltinESMExports } from "node:module";
    childProcess.spawn = () => { throw new Error("cannot spawn"); };
    syncBuiltinESMExports();
    const { dispatch } = await import(${JSON.stringify(new URL("./dispatcher.ts", import.meta.url).href)});
    dispatch(["--rpc"]);
  `;
  const result = spawnSync(process.execPath, ["--input-type=module", "--eval", source], {
    encoding: "utf8",
  });
  assert.equal(result.status, 1);
  assert.deepEqual(JSON.parse(result.stdout), {
    jsonrpc: "2.0",
    id: null,
    error: { code: -32603, message: "Cannot start Python dispatcher" },
  });
});
