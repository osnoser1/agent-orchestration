import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { once } from "node:events";
import {
  appendFileSync,
  cpSync,
  existsSync,
  lstatSync,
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
  engineId,
  scriptsId,
  engineRoot,
  engineVersion,
  remote,
  socketPath,
} from "./daemon-client.ts";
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
  assert.equal(await remote(input), undefined);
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
    if (folder === "engine") await closed;
  });
}

await test("off and kill switch never connect, auto and on fall back directly", (t) => {
  const { dir } = isolate(t);
  const input = query(1);
  const expected = direct(input);
  assert.equal(settings().enabled, false);
  for (const mode of ["off", "auto", "on"]) {
    writeFileSync(
      dir + "/assets.yaml",
      `preferences:\n  daemon:\n    mode: ${mode}\n    idle_exit_seconds: 42\n`,
    );
    assert.deepEqual(settings(true), { enabled: mode !== "off", idle: 42 });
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
