import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import {
  chmodSync,
  existsSync,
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

import { remote, socketPath, engineRoot, engineVersion } from "./daemon-client.ts";
import { settings } from "./daemon-rpc.ts";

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
      engine_root: engineRoot,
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
  const raw = mutation(ledger);
  const reply = await remote(raw);
  const committed = readFileSync(ledger);
  assert.equal(direct(raw), reply);
  assert.deepEqual(readFileSync(ledger), committed);
});

function mutation(ledger: string) {
  return JSON.stringify({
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
}

await test("a different caller context uses local state and creation permissions", async (t) => {
  const dir = isolate(t);
  process.env.AO_HOST_ID = "daemon-host";
  const original = process.umask(0o022);
  t.after(() => {
    process.umask(original);
  });
  const child = start(t);
  await once(child.stdout, "data");
  writeFileSync(dir + "/assets.yaml", "preferences:\n  daemon:\n    mode: on\n");
  for (const key of ["_", "SHLVL", "OLDPWD", "PWD"]) process.env[key] = "changed";
  assert.equal(await remote(query(5)), direct(query(5)));
  for (const key of ["AO_HOST_ID", "T3CODE_THREAD_ID", "CODEX_THREAD_ID", "XDG_STATE_HOME"]) {
    const env = process.env;
    process.env = { ...env, [key]: dir + "/client" };
    assert.equal(await remote(query(5)), undefined);
    process.env = env;
  }
  process.umask(0o077);
  assert.equal(await remote(query(5)), undefined);
  process.env.AO_HOST_ID = "client-host";
  process.env.XDG_STATE_HOME = dir + "/state";
  const ledger = dir + "/client.jsonl";
  const input = mutation(ledger);
  const result = spawnSync(process.execPath, ["src/cli.ts", "--rpc"], { input, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout, direct(input));
  const row = JSON.parse(readFileSync(ledger, "utf8")) as { host_id: string };
  assert.equal(row.host_id, "client-host");
  assert.equal(lstatSync(ledger).mode & 0o077, 0);
});

await test("EOF during a reply retries the original keyed CLI request locally", async (t) => {
  const dir = isolate(t);
  writeFileSync(dir + "/assets.yaml", "preferences:\n  daemon:\n    mode: on\n");
  const ledger = dir + "/ledger.jsonl";
  const input = mutation(ledger);
  const expected = direct(input);
  const committed = readFileSync(ledger);
  const server = createServer((socket) => {
    socket.once("data", () => {
      const hello = {
        jsonrpc: "2.0",
        id: 0,
        result: { engine_version: engineVersion, engine_root: engineRoot },
      };
      socket.end(JSON.stringify(hello) + "\n" + expected.slice(0, -5));
    });
  });
  server.listen(socketPath());
  await once(server, "listening");
  t.after(() => {
    server.close();
  });
  const child = spawn(process.execPath, ["src/cli.ts", "--rpc"]);
  let output = "";
  child.stdout.on("data", (chunk) => {
    output += String(chunk);
  });
  child.stdin.end(input);
  await once(child, "close");
  assert.equal(child.exitCode, 0, output);
  assert.equal(output, expected);
  assert.deepEqual(readFileSync(ledger), committed);
  assert.equal(lstatSync(socketPath() + ".fallbacks").size, 1);
});

await test("health identifies the worker and its death removes the socket", async (t) => {
  isolate(t);
  const child = start(t);
  await once(child.stdout, "data");
  const health = await remote(JSON.stringify({ jsonrpc: "2.0", id: 3, method: "daemon.health" }));
  assert.ok(health !== undefined);
  const { result } = JSON.parse(health) as {
    result: { worker_alive: boolean; worker_pid: number; pid: number };
  };
  assert.equal(result.pid, child.pid);
  assert.equal(result.worker_alive, true);
  const closed = once(child, "close");
  process.kill(result.worker_pid, "SIGKILL");
  await closed;
  assert.equal(existsSync(socketPath()), false);
  assert.equal(await remote(query(3)), undefined);
});

await test("a worker exiting mid-frame cannot turn its tail into a reply", async (t) => {
  const dir = isolate(t);
  writeFileSync(dir + "/python3", "#!/bin/sh\nread -r line\nprintf '{\"jsonrpc\":'\n", {
    mode: 0o700,
  });
  process.env.PATH = dir + ":" + (process.env.PATH ?? "");
  const child = start(t);
  await once(child.stdout, "data");
  const closed = once(child, "close");
  assert.equal(await remote(query(5)), undefined);
  await closed;
  assert.equal(existsSync(socketPath()), false);
});

await test("oversize requests fail before dispatch and the counter saturates", async (t) => {
  isolate(t);
  const path = socketPath();
  writeFileSync(path + ".fallbacks", "1".repeat(65535));
  assert.equal(await remote(query(1)), undefined);
  assert.equal(lstatSync(path + ".fallbacks").size, 65535);
  const child = start(t);
  await once(child.stdout, "data");
  const socket = createConnection(path);
  socket.write("x".repeat(1024 * 1024 + 1));
  const reply: unknown = (await once(socket, "data"))[0];
  assert.ok(String(reply).includes('"code":-32600'));
  socket.destroy();
  assert.equal(await remote(query(1)), direct(query(1)));
});

await test("daemon startup errors give a single actionable line", (t) => {
  const dir = isolate(t);
  writeFileSync(dir + "/assets.yaml", "preferences:\n  daemon:\n    idle_exit_seconds: abc\n");
  const invalid = spawnSync(process.execPath, ["src/cli.ts", "daemon"], {
    encoding: "utf8",
    timeout: 5000,
  });
  assert.equal(invalid.status, 1);
  assert.equal(invalid.stderr.trim().split("\n").length, 1);
  assert.ok(
    invalid.stderr.includes("action: set --idle-seconds or preferences.daemon.idle_exit_seconds"),
  );
  socketPath();
  chmodSync(dir + "/ao", 0o755);
  for (const [idle, repair] of [
    ["-1", "--idle-seconds"],
    ["42", "; action: chmod 700 " + dir + "/ao"],
  ] as const) {
    const result = spawnSync(process.execPath, ["src/cli.ts", "daemon", "--idle-seconds", idle], {
      encoding: "utf8",
    });
    assert.equal(result.status, 1);
    assert.equal(result.stderr.trim().split("\n").length, 1);
    assert.ok(result.stderr.includes("; action:") && result.stderr.includes(repair), result.stderr);
  }
});
