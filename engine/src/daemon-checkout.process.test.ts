import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { once } from "node:events";
import {
  appendFileSync,
  cpSync,
  existsSync,
  lstatSync,
  mkdirSync,
  renameSync,
  utimesSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { createConnection } from "node:net";
import process from "node:process";
import test, { type TestContext } from "node:test";

import { client, direct, isolate, query } from "../tooling/daemon-fixture.ts";
import {
  remote as localRemote,
  socketPath,
  engineId,
  scriptsId,
  engineRoot,
  engineVersion,
} from "./daemon-checkout.ts";
import { settings } from "./daemon-rpc.ts";

async function launchCopy(t: TestContext, edit = false) {
  const { dir, start, cli } = isolate(t);
  writeFileSync(
    dir + "/assets.yaml",
    "preferences:\n  daemon:\n    mode: on\n    idle_exit_seconds: 60\n",
  );
  const source = dir + "/engine/src/daemon.ts";
  const future = new Date(Date.now() + 60000);
  utimesSync(source, future, future);
  if (edit) {
    writeFileSync(
      cli,
      `
      import { appendFileSync, utimesSync } from "node:fs";
      appendFileSync("${source}", " ");
      utimesSync("${source}", 1, 1);
    ` + readFileSync(cli, "utf8"),
    );
  }
  assert.equal(existsSync(dir + "/skills/agent-orchestration/scripts/__pycache__"), false);
  const child = start(null);
  const message: unknown = (
    await once(child.stdout, "data", { signal: AbortSignal.timeout(10000) })
  )[0];
  assert.ok(String(message).startsWith("listening "));
  return { dir, cli, child };
}

async function startCopy(t: TestContext) {
  const { dir, cli, child } = await launchCopy(t);
  const input = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "daemon.health" });
  const result = spawnSync(process.execPath, [cli, "--rpc"], { input, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
  assert.ok(result.stdout.includes('"pid":' + String(child.pid)), result.stdout);
  return { dir, child, cli, input };
}

await test("a matching version in another checkout still falls back locally", async (t) => {
  await startCopy(t);
  const input = JSON.stringify({
    jsonrpc: "2.0",
    id: 1,
    method: "query",
    params: { command: "severity" },
  });
  assert.equal(await localRemote(input), undefined);
  const socket = createConnection(socketPath());
  t.after(() => {
    socket.destroy();
  });
  const hello = {
    jsonrpc: "2.0",
    id: 0,
    method: "daemon.hello",
    engine_id: engineId,
    scripts_id: scriptsId,
    engine_root: engineRoot,
    engine_version: engineVersion,
  };
  socket.write(JSON.stringify(hello) + "\n");
  const line: unknown = (await once(socket, "data"))[0];
  assert.ok(String(line).includes('"code":-32001'));
});

for (const file of ["/engine/src/cli.ts", "/skills/agent-orchestration/scripts/orch.py"]) {
  await test("editing a loaded source stops the daemon: " + file, async (t) => {
    const { dir, child } = await startCopy(t);
    const closed = once(child, "close", { signal: AbortSignal.timeout(10000) });
    appendFileSync(dir + file, "\n");
    await closed;
    assert.ok(
      child.errors.includes("Source changed at " + JSON.stringify(dir + file)),
      child.errors,
    );
    assert.equal(child.exitCode, 0);
    assert.equal(existsSync(socketPath()), false);
  });
}

await test("a source modified during startup stops the listener", async (t) => {
  const { child } = await launchCopy(t, true);
  await once(child, "close", { signal: AbortSignal.timeout(3000) });
  assert.equal(child.exitCode, 0);
  assert.equal(existsSync(socketPath()), false);
});

await test("a fresh checkout stays up with configured idle time and future mtimes", async (t) => {
  const { child } = await startCopy(t);
  assert.equal(child.exitCode, null);
});

await test("SIGTERM before listening waits for the worker before removing its directory", async (t) => {
  const { dir, start } = isolate(t);
  const daemon = dir + "/engine/src/daemon.ts";
  writeFileSync(
    daemon,
    readFileSync(daemon, "utf8").replace(
      "server.listen(path);",
      `
    console.log(dispatcher.child.pid);
    await once(process, "SIGTERM");
    server.listen(path);
  `,
    ),
  );
  const marker = dir + "/worker/done";
  writeFileSync(
    dir + "/engine/bridge.py",
    `
import pathlib, sys
sys.stdin.read()
done = pathlib.Path("${marker}")
done.parent.mkdir(exist_ok=True)
done.touch()
`,
  );
  const child = start();
  const signal = AbortSignal.timeout(10000);
  const pid = Number((await once(child.stdout, "data", { signal }))[0]);
  assert.ok(Number.isSafeInteger(pid) && pid > 0);
  const closed = once(child, "close", { signal });
  child.kill();
  await closed;
  assert.equal(child.exitCode, 0);
  assert.throws(() => process.kill(pid, 0), { code: "ESRCH" });
  assert.ok(existsSync(marker));
  rmSync(dir, { recursive: true });
  assert.equal(existsSync(dir), false);
});

for (const folder of ["engine", "skills"]) {
  await test("replacing " + folder + " at the same path forces local dispatch", async (t) => {
    const { dir, cli, input, child } = await startCopy(t);
    const copy = await client(dir);
    assert.ok((await copy.remote(query(1))) !== undefined);
    const closed = once(child, "close", { signal: AbortSignal.timeout(10000) });
    renameSync(dir + "/" + folder, dir + "/previous");
    cpSync(dir + "/previous", dir + "/" + folder, { recursive: true });
    const result = spawnSync(process.execPath, [cli, "--rpc"], { input, encoding: "utf8" });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout.includes('"pid":' + String(child.pid)), false);
    assert.equal(existsSync(socketPath() + ".fallbacks"), true);
    await closed;
  });
}

await test("off and kill switch never connect, auto and on fall back directly", async (t) => {
  const { dir } = isolate(t, false);
  const input = query(1);
  const expected = direct(input);
  assert.equal((await settings()).enabled, false);
  for (const mode of ["off", "auto", "on"]) {
    writeFileSync(
      dir + "/assets.yaml",
      `preferences:\n  daemon:\n    mode: ${mode}\n    idle_exit_seconds: 42\n`,
    );
    assert.deepEqual(await settings(true), {
      enabled: mode !== "off",
      idle: 42,
      capacity: 4096,
      delay: 2,
      durable: false,
    });
    for (const disable of ["1", "0"]) {
      const result = spawnSync(process.execPath, ["src/cli.ts", "--rpc"], {
        env: { ...process.env, AO_NO_DAEMON: disable },
        input,
        encoding: "utf8",
      });
      assert.equal(result.stdout, expected, result.stderr);
    }
  }
  assert.equal(lstatSync(socketPath() + ".fallbacks").size, 2);
});

await test("off mode loads no daemon-only module", (t) => {
  const { dir } = isolate(t, false);
  writeFileSync(dir + "/assets.yaml", "preferences:\n  daemon:\n    mode: off\n");
  writeFileSync(
    dir + "/hooks.mjs",
    `import { registerHooks } from "node:module";
const seen = new Set();
registerHooks({ resolve(specifier, context, next) { const result = next(specifier, context); seen.add(result.url); return result; } });
process.on("exit", () => process.stderr.write(JSON.stringify([...seen].filter((url) => url === "node:http" || url.split("/").pop().startsWith("daemon-")))));
`,
  );
  const result = spawnSync(
    process.execPath,
    ["--import", dir + "/hooks.mjs", "src/cli.ts", "--rpc"],
    {
      input: query(1),
      encoding: "utf8",
    },
  );
  assert.equal(result.stdout, direct(query(1)), result.stderr);
  const loaded = JSON.parse(result.stderr) as string[];
  assert.deepEqual(
    loaded.map((url) => url.split("/").pop()),
    ["daemon-rpc.ts"],
  );
});

await test("Python creating __pycache__ during startup is harmless", async (t) => {
  const { dir, start, cli } = isolate(t);
  writeFileSync(
    cli,
    `import { mkdirSync } from "node:fs";
    mkdirSync("${dir}/skills/agent-orchestration/scripts/__pycache__");
  ` + readFileSync(cli, "utf8"),
  );
  const child = start();
  await once(child.stdout, "data");
  const { remote } = await client(dir);
  assert.equal(await remote(query(1)), direct(query(1)), child.errors);
});

await test("watch exhaustion inside a recursive callback shuts down with one repair", async (t) => {
  const { dir, start } = isolate(t);
  const daemon = dir + "/engine/src/daemon.ts";
  writeFileSync(
    daemon,
    readFileSync(daemon, "utf8").replace(
      "if (file === null",
      `if (file === "watch-limit") throw Object.assign(new Error("watch limit"), {code:"ENOSPC", syscall:"watch", path});
      if (file === null`,
    ),
  );
  const child = start();
  await once(child.stdout, "data");
  const closed = once(child, "close", { signal: AbortSignal.timeout(10000) });
  writeFileSync(dir + "/engine/src/watch-limit", "");
  await closed;
  assert.equal(child.exitCode, 0, child.errors);
  assert.equal(child.errors.trim().split("\n").length, 1);
  assert.ok(child.errors.includes("action: raise fs.inotify.max_user_watches"), child.errors);
  assert.equal(existsSync(socketPath()), false);
});

await test("other errors inside a recursive watch callback exit 1 with one repair", async (t) => {
  const { dir, start } = isolate(t);
  const denied = dir + "/engine/src/__pycache__";
  writeFileSync(
    dir + "/watch-denied.cjs",
    `const fs = require("node:fs");
const watch = fs.watch;
fs.watch = function (file, ...rest) {
  if (file === ${JSON.stringify(denied)})
    throw Object.assign(new Error("EACCES: permission denied"), { code: "EACCES", syscall: "watch", path: file });
  return watch.call(this, file, ...rest);
};
`,
  );
  process.env.NODE_OPTIONS = "--require=" + dir + "/watch-denied.cjs";
  const child = start();
  await once(child.stdout, "data");
  const closed = once(child, "close", { signal: AbortSignal.timeout(10000) });
  mkdirSync(denied);
  await closed;
  assert.equal(child.exitCode, 1, child.errors);
  assert.equal(child.errors.trim().split("\n").length, 1, child.errors);
  assert.ok(child.errors.includes("EACCES") && child.errors.includes("; action: "), child.errors);
  assert.equal(existsSync(socketPath()), false);
});

await test("settings survive CLI restarts and follow the next assets revision", (t) => {
  const { dir } = isolate(t, false);
  const path = dir + "/assets.yaml";
  const marker = dir + "/starts";
  writeFileSync(
    dir + "/python3",
    `#!/bin/sh
printf x >> "${marker}"
PATH="$ORIGINAL_PATH" exec python3 "$@"
`,
    { mode: 0o700 },
  );
  process.env.ORIGINAL_PATH = process.env.PATH;
  process.env.PATH = dir + ":" + (process.env.PATH ?? "");
  const run = () => {
    const result = spawnSync(
      process.execPath,
      [
        "--input-type=module",
        "-e",
        'import {settings} from "./src/daemon-rpc.ts"; console.log(JSON.stringify(await settings()))',
      ],
      { encoding: "utf8" },
    );
    assert.equal(result.status, 0, result.stderr);
    return JSON.parse(result.stdout) as unknown;
  };
  for (const [mode, idle] of [
    ["on", 42],
    ["auto", 43],
    ["auto", 44],
  ] as const) {
    writeFileSync(
      path,
      `preferences:\n  daemon:\n    mode: ${mode}\n    idle_exit_seconds: ${idle}\n`,
    );
    utimesSync(path, 1, 1);
    assert.deepEqual(run(), { enabled: true, idle, capacity: 4096, delay: 2, durable: false });
    assert.deepEqual(run(), { enabled: true, idle, capacity: 4096, delay: 2, durable: false });
  }
  writeFileSync(path, "preferences:\n  daemon:\n    mode: off\n");
  assert.deepEqual(run(), { enabled: false, idle: 1800, capacity: 4096, delay: 2, durable: false });
  assert.equal(readFileSync(marker, "utf8"), "xxx");
});

await test("worker parses once, invalidates on edits and replacements and handles removal", async (t) => {
  const { dir, start } = isolate(t);
  const path = dir + "/assets.yaml";
  const source = dir + "/skills/agent-orchestration/scripts/orch_assets.py";
  const marker = dir + "/parses";
  writeFileSync(
    source,
    readFileSync(source, "utf8").replace(
      "assets = load_yaml(text, diagnostics=diagnostics)",
      `with open("${marker}", "a") as log:
        log.write("x")
    assets = load_yaml(text, diagnostics=diagnostics)`,
    ),
  );
  const child = start();
  await once(child.stdout, "data");
  const { remote } = await client(dir);
  for (const label of ["first", "other", "third"]) {
    const target = label === "third" ? path + ".new" : path;
    const levels = Array.from({ length: 5 }, (_, i) => `    P${i}: ${label} ${i}`).join("\n");
    writeFileSync(target, "preferences:\n  severity_scale:\n" + levels + "\n");
    utimesSync(target, 1, 1);
    if (target !== path) renameSync(target, path);
    const expected = direct(query(1));
    assert.ok(expected.includes(label));
    assert.equal(await remote(query(1)), expected);
    assert.equal(await remote(query(1)), expected);
  }
  assert.equal(readFileSync(marker, "utf8"), "xxx");
  rmSync(path);
  assert.equal(await remote(query(1)), direct(query(1)));
});

await test("reject malformed or mismatched callers without exposing their environment", async (t) => {
  const { dir, child } = await startCopy(t);
  const { interpreter } = await import("./daemon-path.ts");
  const copy = await client(dir);
  const hello = {
    jsonrpc: "2.0",
    id: 1,
    method: "daemon.hello",
    engine_id: copy.engineId,
    scripts_id: copy.scriptsId,
    engine_root: copy.engineRoot,
    engine_version: copy.engineVersion,
    python: interpreter()?.id,
    cwd: process.cwd(),
    assets: dir + "/assets.yaml",
  };

  const env = { ...process.env, PRIVATE: "redaction-marker" };
  const valid = createConnection(socketPath());
  valid.write(JSON.stringify({ ...hello, context: { env, umask: 0 } }) + "\n");
  const reply: unknown = (await once(valid, "data"))[0];
  valid.destroy();
  assert.ok(String(reply).includes('"result":'));
  for (const context of [
    { env, umask: -1 },
    { env, umask: 512 },
    { env, umask: 1.1 },
    { env, umask: "22" },
    { env: { ...env, invalid: 1 }, umask: 0 },
    { env: { ...env, "a=b": "c" }, umask: 0 },
    { env: { ...env, key: "\0" }, umask: 0 },
    { env: { ...env, key: "x".repeat(128 * 1024) }, umask: 0 },
    { env: [], umask: 0 },
    { env, umask: 0, extra: true },
  ]) {
    const socket = createConnection(socketPath());
    socket.write(JSON.stringify({ ...hello, context }) + "\n");
    const line: unknown = (await once(socket, "data"))[0];
    socket.destroy();
    assert.ok(String(line).includes('"code":-32001'));
    assert.ok(!String(line).includes(env.PRIVATE));
  }
  process.env.AGENT_ORCHESTRATION_ASSETS = dir + "/other";
  assert.equal(await copy.remote(query(1)), undefined);
  process.env.AGENT_ORCHESTRATION_ASSETS = hello.assets;
  const result = spawnSync(process.execPath, [dir + "/engine/src/cli.ts", "--rpc"], {
    cwd: dir,
    input: query(1),
    encoding: "utf8",
  });
  assert.equal(result.status, 0, result.stderr);
  assert.equal(lstatSync(socketPath() + ".fallbacks").size, 2);
  assert.equal(await copy.remote(query(1)), direct(query(1)));
  assert.ok(!child.errors.includes(env.PRIVATE));
});
