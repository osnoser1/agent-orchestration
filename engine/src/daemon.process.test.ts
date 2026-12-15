import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import {
  chmodSync,
  lstatSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { createConnection, createServer } from "node:net";
import process from "node:process";
import test, { type TestContext } from "node:test";

import fc from "fast-check";

import { remote, socketPath, engineVersion } from "./daemon-client.ts";
import { settings } from "./dispatcher.ts";

function isolate(t: TestContext) {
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
  return dir;
}

const query = (id: number) =>
  JSON.stringify({ id, jsonrpc: "2.0", method: "query", params: { command: "severity" } });
function direct(input: string) {
  const result = spawnSync("python3", ["-I", "bridge.py"], { input, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
  return result.stdout;
}
function start(t: TestContext, idle = "60") {
  const child = spawn(process.execPath, [
    "src/cli.ts",
    "daemon",
    "--foreground",
    "--idle-seconds",
    idle,
  ]);
  t.after(() => {
    if (child.exitCode === null && child.signalCode === null) child.kill();
  });
  return child;
}

await test("dispatcher corpus and concurrent query streams are byte identical", async (t) => {
  const dir = isolate(t);
  const child = start(t);
  await once(child.stdout, "data");
  assert.equal(lstatSync(socketPath()).mode & 0o777, 0o600);
  writeFileSync(dir + "/assets.yaml", "preferences:\n  daemon:\n    mode: on\n");
  const health = spawnSync(process.execPath, ["src/cli.ts", "--rpc"], {
    input: JSON.stringify({ jsonrpc: "2.0", id: 3, method: "daemon.health" }),
    encoding: "utf8",
  });
  assert.equal(health.status, 0, health.stderr);
  assert.ok(health.stdout.includes('"pid":' + String(child.pid)), health.stdout);
  const wire = JSON.parse(readFileSync("contracts/wire-v1.json", "utf8")) as {
    rpc: { encoder_only?: boolean; request: unknown }[];
  };
  for (const item of wire.rpc) {
    if (item.encoder_only === true) continue;
    const raw = JSON.stringify(item.request);
    assert.equal(await remote(raw), direct(raw));
  }
  const history = (id: number) =>
    JSON.stringify({
      jsonrpc: "2.0",
      method: "query",
      id,
      params: { command: "history", argv: ["--ledger", dir + "/empty.jsonl"] },
    });
  const severityReply = direct(query(0));
  const historyReply = direct(history(0));
  await fc.assert(
    fc.asyncProperty(
      fc.array(fc.integer({ min: 1, max: 9999 }), { minLength: 1, maxLength: 32 }),
      async (ids) => {
        const replies = await Promise.all(
          ids.map((id) => remote(id % 2 === 0 ? query(id) : history(id))),
        );
        assert.deepEqual(
          replies,
          ids.map((id) =>
            (id % 2 === 0 ? severityReply : historyReply).replace('"id":0', '"id":' + id),
          ),
        );
      },
    ),
    { numRuns: 15, examples: [[Array.from({ length: 32 }, (_, i) => i + 1)]] },
  );
  const socket = createConnection(socketPath());
  socket.write(
    JSON.stringify({
      id: 1,
      jsonrpc: "2.0",
      method: "daemon.hello",
      engine_version: engineVersion + "x",
    }) + "\n",
  );
  const line: unknown = (await once(socket, "data"))[0];
  assert.ok(String(line).includes('"code":-32001'));
  socket.destroy();
});

await test("a stale socket is reclaimed by exactly one contender until idle", async (t) => {
  isolate(t);
  const stale = start(t);
  await once(stale.stdout, "data");
  stale.kill("SIGKILL");
  await once(stale, "exit");
  assert.ok(lstatSync(socketPath()).isSocket());
  assert.equal(await remote(query(1)), undefined);
  const contenders = [start(t, "1"), start(t, "1")];
  const outputs = await Promise.all(
    contenders.map(async (child) => {
      let data = "";
      child.stdout.on("data", (chunk) => {
        data += String(chunk);
      });
      const code: unknown = (await once(child, "exit"))[0];
      assert.equal(code, 0);
      return data;
    }),
  );
  assert.equal(outputs.filter(Boolean).length, 1);
});

await test("transport errors count once and never wait indefinitely", async (t) => {
  isolate(t);
  for (const code of ["EPERM", "EACCES", "ENOENT", "ECONNRESET", "ECONNREFUSED"]) {
    assert.equal(
      await remote(query(1), () => {
        throw Object.assign(new Error(code), { code });
      }),
      undefined,
    );
  }
  const path = socketPath();
  const server = createServer();
  server.listen(path);
  await once(server, "listening");
  t.after(() => {
    server.close();
  });
  server.once("connection", (socket) => socket.end());
  assert.equal(await remote(query(1)), undefined);
  server.once("connection", (socket) => socket.resume());
  assert.equal(await remote(query(1), createConnection, 50), undefined);
  server.once("connection", (socket) =>
    socket.end('{"jsonrpc":"2.0","id":0,"error":{"code":-32001,"message":"VERSION_SKEW"}}\n'),
  );
  assert.equal(await remote(query(1)), undefined);
  assert.equal(lstatSync(path + ".fallbacks").size, 8);
});

await test("both endpoints refuse insecure paths", async (t) => {
  const dir = isolate(t);
  symlinkSync(dir, dir + "/ao");
  assert.throws(socketPath);
  assert.equal(await remote(query(2)), undefined);
  rmSync(dir + "/ao");
  socketPath();
  chmodSync(dir + "/ao", 0o755);
  assert.throws(socketPath);
  process.env.XDG_RUNTIME_DIR = dir + "/" + "é".repeat(50);
  assert.throws(socketPath);
});

await test("off and kill switch never connect, auto and on fall back directly", (t) => {
  const dir = isolate(t);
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

await test("direct retry of a daemon mutation preserves the receipt and ledger bytes", async (t) => {
  const dir = isolate(t);
  const child = start(t);
  await once(child.stdout, "data");
  const ledger = dir + "/ledger.jsonl";
  const raw = JSON.stringify({
    jsonrpc: "2.0",
    id: 2,
    method: "mutate",
    params: {
      command: "log",
      argv: [
        "--ledger",
        ledger,
        "--ref",
        "sample",
        "--complexity",
        "standard",
        "--risk",
        "low",
        "--provider",
        "codex",
        "--model",
        "gpt-6.2-sol",
        "--effort",
        "low",
        "--idempotency-key",
        "test-write",
      ],
    },
  });
  const reply = await remote(raw);
  const committed = readFileSync(ledger);
  assert.equal(direct(raw), reply);
  assert.deepEqual(readFileSync(ledger), committed);
});
