import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import { appendFileSync, cpSync, existsSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createConnection } from "node:net";
import process from "node:process";
import test, { type TestContext } from "node:test";

import { engineRoot, engineVersion, remote, socketPath } from "./daemon-client.ts";

function copyCheckout(dir: string) {
  cpSync("src", dir + "/engine/src", { recursive: true });
  cpSync("bridge.py", dir + "/engine/bridge.py");
  cpSync("package.json", dir + "/engine/package.json");
  const skill = "/skills/agent-orchestration/";
  cpSync(".." + skill + "SKILL.md", dir + skill + "SKILL.md");
  cpSync(".." + skill + "scripts", dir + skill + "scripts", {
    recursive: true,
    filter: (path) => !path.endsWith("__pycache__"),
  });
  return dir + "/engine/src/cli.ts";
}

async function startCopy(t: TestContext) {
  const dir = mkdtempSync("/tmp/ao-test-");
  const env = process.env;
  process.env = {
    ...env,
    HOME: dir,
    XDG_RUNTIME_DIR: dir,
    AGENT_ORCHESTRATION_ASSETS: dir + "/assets.yaml",
    AO_NO_DAEMON: "0",
  };
  t.after(() => {
    process.env = env;
    rmSync(dir, { recursive: true, force: true });
  });
  const cli = copyCheckout(dir);
  writeFileSync(dir + "/assets.yaml", "preferences:\n  daemon:\n    mode: on\n");
  const child = spawn(process.execPath, [cli, "daemon", "--idle-seconds", "60"], {
    stdio: ["ignore", "pipe", "inherit"],
  });
  t.after(() => {
    if (child.exitCode === null && child.signalCode === null) child.kill();
  });
  await once(child.stdout, "data", { signal: AbortSignal.timeout(10000) });
  const input = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "daemon.health" });
  const result = spawnSync(process.execPath, [cli, "--rpc"], { input, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
  assert.ok(result.stdout.includes('"pid":' + String(child.pid)), result.stdout);
  return { dir, child };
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
