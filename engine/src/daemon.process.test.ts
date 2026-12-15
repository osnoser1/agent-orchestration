import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import {
  chmodSync,
  existsSync,
  lstatSync,
  mkdirSync,
  readFileSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { createConnection, createServer } from "node:net";
import process from "node:process";
import test from "node:test";

import fc from "fast-check";

import { client, direct, isolate, query } from "../tooling/daemon-fixture.ts";
import {
  remote as localRemote,
  socketPath,
  engineId,
  scriptsId,
  engineRoot,
  engineVersion,
} from "./daemon-client.ts";

await test("dispatcher corpus and concurrent query streams are byte identical", async (t) => {
  const { dir, start, cli } = isolate(t);
  const copy = await client(dir);
  const { remote } = copy;
  const child = start();
  await once(child.stdout, "data");
  assert.equal(lstatSync(socketPath()).mode & 0o777, 0o600);
  writeFileSync(dir + "/assets.yaml", "preferences:\n  daemon:\n    mode: on\n");
  const health = spawnSync(process.execPath, [cli, "--rpc"], {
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
      engine_version: copy.engineVersion + "x",
      engine_id: copy.engineId,
      scripts_id: copy.scriptsId,
      engine_root: copy.engineRoot,
    }) + "\n",
  );
  const line: unknown = (await once(socket, "data"))[0];
  assert.ok(String(line).includes('"code":-32001'));
  socket.destroy();
});

await test("a stale socket is reclaimed by exactly one contender until idle", async (t) => {
  const { dir, start } = isolate(t);
  const { remote } = await client(dir);
  const stale = start();
  await once(stale.stdout, "data");
  assert.ok((await remote(query(1))) !== undefined);
  stale.kill("SIGKILL");
  await once(stale, "exit");
  assert.ok(lstatSync(socketPath()).isSocket());
  assert.equal(await remote(query(1)), undefined);
  const contenders = [start("1"), start("1")];
  const outputs = await Promise.all(
    contenders.map(async (child) => {
      let data = "";
      child.stdout.on("data", (chunk) => {
        data += String(chunk);
      });
      const code: unknown = (await once(child, "close"))[0];
      assert.equal(code, 0);
      return data;
    }),
  );
  assert.equal(outputs.filter(Boolean).length, 1);
  assert.equal(
    contenders.filter((child) => child.errors.includes("daemon already running; action:")).length,
    1,
  );
});

await test("transport errors count once and never wait indefinitely", async (t) => {
  isolate(t, false);
  for (const code of ["EPERM", "EACCES", "ENOENT", "ECONNRESET", "ECONNREFUSED"]) {
    assert.equal(
      await localRemote(query(1), () => {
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
  assert.equal(await localRemote(query(1)), undefined);
  server.once("connection", (socket) => socket.resume());
  assert.equal(await localRemote(query(1), createConnection, 50), undefined);
  server.once("connection", (socket) =>
    socket.end('{"jsonrpc":"2.0","id":0,"error":{"code":-32001,"message":"VERSION_SKEW"}}\n'),
  );
  assert.equal(await localRemote(query(1)), undefined);
  assert.equal(lstatSync(path + ".fallbacks").size, 8);
});

await test("both endpoints refuse insecure paths", async (t) => {
  const { dir } = isolate(t, false);
  symlinkSync(dir, dir + "/ao");
  assert.throws(socketPath);
  assert.equal(await localRemote(query(2)), undefined);
  rmSync(dir + "/ao");
  socketPath();
  chmodSync(dir + "/ao", 0o755);
  assert.throws(socketPath);
  process.env.XDG_RUNTIME_DIR = dir + "/" + "é".repeat(50);
  assert.throws(socketPath);
});

await test("direct retry of a daemon mutation preserves the receipt and ledger bytes", async (t) => {
  const { dir, start } = isolate(t);
  const { remote } = await client(dir);
  const child = start();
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

await test("the worker uses each caller’s state and creation permissions", async (t) => {
  const { dir, start, cli } = isolate(t);
  const copy = await client(dir);
  const { remote } = copy;
  process.env.AO_HOST_ID = "daemon-host";
  process.env.TZ = "UTC0";
  const original = process.umask(0o022);
  t.after(() => {
    process.umask(original);
  });
  const child = start();
  await once(child.stdout, "data");
  writeFileSync(dir + "/assets.yaml", "preferences:\n  daemon:\n    mode: on\n");
  for (const key of ["_", "SHLVL", "OLDPWD", "PWD"]) process.env[key] = "changed";
  assert.equal(await remote(query(5)), direct(query(5)));
  for (const key of ["AO_HOST_ID", "T3CODE_THREAD_ID", "CODEX_THREAD_ID", "XDG_STATE_HOME"]) {
    const env = process.env;
    process.env = { ...env, [key]: dir + "/client" };
    assert.equal(await remote(query(5)), direct(query(5)));
    process.env = env;
  }
  process.umask(0o077);
  assert.equal(await remote(query(5)), direct(query(5)));
  process.env.AO_HOST_ID = "client-host";
  process.env.XDG_STATE_HOME = dir + "/state";
  process.env.TZ = "XXX-14";
  const ledger = dir + "/client.jsonl";
  const input = mutation(ledger);
  const result = spawnSync(process.execPath, [cli, "--rpc"], { input, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout, direct(input));
  assert.equal(existsSync(socketPath() + ".fallbacks"), false);
  const row = JSON.parse(readFileSync(ledger, "utf8")) as { host_id: string; ts: string };
  assert.equal(row.host_id, "client-host");
  assert.ok(row.ts.endsWith("+14:00"), row.ts);
  assert.equal(lstatSync(ledger).mode & 0o077, 0);
  const restored = dir + "/restored.jsonl";
  const socket = createConnection(socketPath());
  const request = JSON.parse(mutation(restored).replace("test-write", "restored-write")) as object;
  socket.write(
    JSON.stringify({
      ...request,
      engine_version: copy.engineVersion,
      engine_id: copy.engineId,
      scripts_id: copy.scriptsId,
      engine_root: copy.engineRoot,
    }) + "\n",
  );
  await once(socket, "data");
  socket.destroy();
  const restoredRow = JSON.parse(readFileSync(restored, "utf8")) as { host_id: string; ts: string };
  assert.equal(restoredRow.host_id, "daemon-host");
  assert.ok(restoredRow.ts.endsWith("+00:00"), restoredRow.ts);
  assert.equal(lstatSync(restored).mode & 0o077, 0o044);
});

await test("another interpreter or startup-only variable runs the caller locally", async (t) => {
  const { dir, start, cli } = isolate(t);
  const child = start();
  await once(child.stdout, "data");
  writeFileSync(dir + "/assets.yaml", "preferences:\n  daemon:\n    mode: on\n");
  const python = spawnSync(
    "python3",
    ["-I", "-c", "import os, sys; print(os.path.realpath(sys.executable))"],
    { encoding: "utf8" },
  ).stdout.trim();
  mkdirSync(dir + "/venv");
  symlinkSync(python, dir + "/venv/python3");
  const counter = socketPath() + ".fallbacks";
  const expected = direct(query(1));
  for (const [index, env] of [
    process.env,
    { ...process.env, PATH: dir + "/venv:" + (process.env.PATH ?? "") },
    { ...process.env, LC_ALL: process.env.LC_ALL === "C" ? "C.UTF-8" : "C" },
    { ...process.env, PYTHONTZPATH: dir },
  ].entries()) {
    const result = spawnSync(process.execPath, [cli, "--rpc"], {
      env,
      input: query(1),
      encoding: "utf8",
    });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout, expected);
    assert.equal(existsSync(counter) ? lstatSync(counter).size : 0, index);
  }
});

await test("relative PATH entries and .. through a symlink run the caller locally", async (t) => {
  const { dir, start, cli } = isolate(t);
  const expected = direct(query(1));
  const cwd = process.cwd();
  process.chdir(dir);
  t.after(() => process.chdir(cwd));
  const child = start();
  await once(child.stdout, "data");
  writeFileSync(dir + "/assets.yaml", "preferences:\n  daemon:\n    mode: on\n");
  mkdirSync(dir + "/bin/child", { recursive: true });
  mkdirSync(dir + "/real");
  symlinkSync(dir + "/bin/child", dir + "/real/link");
  const result = { status: 0, stdout: "CALLER PATH python3\n", stderr: "" };
  const reply = JSON.stringify({ jsonrpc: "2.0", id: 1, result });
  for (const path of [dir + "/bin/python3", dir + "/python3"])
    writeFileSync(path, `#!/bin/sh\ncat >/dev/null\nprintf '%s\\n' '${reply}'\n`, { mode: 0o700 });
  const counter = socketPath() + ".fallbacks";
  const run = (env: NodeJS.ProcessEnv) =>
    spawnSync(process.execPath, [cli, "--rpc"], { env, input: query(1), encoding: "utf8" });
  assert.equal(run(process.env).stdout, expected);
  assert.equal(existsSync(counter), false);
  for (const [index, entry] of [dir + "/real/link/..", "bin", "./bin", ""].entries()) {
    const env = { ...process.env, PATH: entry + ":" + (process.env.PATH ?? "") };
    const local = run({ ...env, AO_NO_DAEMON: "1" });
    assert.ok(local.stdout.includes("CALLER PATH python3"), entry + local.stdout + local.stderr);
    assert.equal(run(env).stdout, local.stdout, entry);
    assert.equal(lstatSync(counter).size, index + 1, entry);
  }
});

await test("EOF during a reply retries the original keyed CLI request locally", async (t) => {
  const { dir } = isolate(t, false);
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
        result: {
          engine_version: engineVersion,
          engine_id: engineId,
          scripts_id: scriptsId,
          engine_root: engineRoot,
        },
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
  const { dir, start } = isolate(t);
  const { remote } = await client(dir);
  const child = start();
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
  const { dir, start } = isolate(t);
  const { remote } = await client(dir);
  writeFileSync(dir + "/python3", "#!/bin/sh\nread -r line\nprintf '{\"jsonrpc\":'\n", {
    mode: 0o700,
  });
  process.env.PATH = dir + ":" + (process.env.PATH ?? "");
  const child = start();
  await once(child.stdout, "data");
  const closed = once(child, "close");
  assert.equal(await remote(query(5)), undefined);
  await closed;
  assert.equal(existsSync(socketPath()), false);
});

await test("oversize requests fail before dispatch and the counter saturates", async (t) => {
  const { dir, start } = isolate(t);
  const { remote } = await client(dir);
  const path = socketPath();
  writeFileSync(path + ".fallbacks", "1".repeat(65535));
  assert.equal(await remote(query(1)), undefined);
  assert.equal(lstatSync(path + ".fallbacks").size, 65535);
  const child = start();
  await once(child.stdout, "data");
  const socket = createConnection(path);
  socket.write("x".repeat(1024 * 1024 + 1));
  const reply: unknown = (await once(socket, "data"))[0];
  assert.ok(String(reply).includes('"code":-32600'));
  socket.destroy();
  assert.equal(await remote(query(1)), direct(query(1)));
});

await test("daemon startup errors give a single actionable line", (t) => {
  const { dir, cli } = isolate(t, false);
  writeFileSync(dir + "/assets.yaml", "preferences:\n  daemon:\n    idle_exit_seconds: abc\n");
  const background = spawnSync(process.execPath, [cli, "daemon"], {
    encoding: "utf8",
    timeout: 5000,
  });
  assert.equal(background.status, 1);
  assert.equal(
    background.stderr,
    "action: background mode arrives with automatic spawn; run daemon --foreground\n",
  );
  const invalid = spawnSync(process.execPath, [cli, "daemon", "--foreground"], {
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
    const result = spawnSync(
      process.execPath,
      [cli, "daemon", "--foreground", "--idle-seconds", idle],
      {
        encoding: "utf8",
      },
    );
    assert.equal(result.status, 1);
    assert.equal(result.stderr.trim().split("\n").length, 1);
    assert.ok(result.stderr.includes("; action:") && result.stderr.includes(repair), result.stderr);
  }
});

await test("source shutdown drains a keyed write despite SIGTERM", async (t) => {
  const { dir, start, cli } = isolate(t);
  const { remote } = await client(dir);
  const gate = createServer();
  gate.listen(dir + "/gate");
  await once(gate, "listening");
  t.after(() => {
    gate.close();
  });
  const bridge = dir + "/engine/bridge.py";
  writeFileSync(
    bridge,
    readFileSync(bridge, "utf8").replace(
      "reply = dispatch(raw, script, dispatcher)",
      `import socket
                with socket.socket(socket.AF_UNIX) as gate:
                    gate.settimeout(10)
                    gate.connect("${dir}/gate")
                    assert not sys.stdin.buffer.read()
                    gate.sendall(b"draining")
                    gate.recv(1)
                reply = dispatch(raw, script, dispatcher)`,
    ),
  );
  const child = start();
  const signal = AbortSignal.timeout(15000);
  await once(child.stdout, "data", { signal });
  const health = await remote(JSON.stringify({ jsonrpc: "2.0", id: 1, method: "daemon.health" }));
  assert.ok(health !== undefined);
  const { result } = JSON.parse(health) as { result: { worker_pid: number } };
  const closed = once(child, "close", { signal });
  const connected = once(gate, "connection", { signal });
  const ledger = dir + "/drain.jsonl";
  const pending = remote(mutation(ledger));
  const socket = (await connected)[0] as import("node:net").Socket;
  const draining = once(socket, "data", { signal });
  writeFileSync(cli, "\n", { flag: "a" });
  await draining;
  child.kill("SIGTERM");
  socket.end();
  await closed;
  await pending;
  assert.equal(child.exitCode, 0, child.errors);
  assert.throws(() => process.kill(result.worker_pid, 0), { code: "ESRCH" });
  assert.ok(existsSync(ledger));
  assert.ok(child.errors.includes("Source changed"));
  assert.ok(!child.errors.includes("BrokenPipeError"));
});

await test("rejected hellos cannot keep the daemon alive", async (t) => {
  const { start } = isolate(t);
  const child = start("1");
  const signal = AbortSignal.timeout(6000);
  await once(child.stdout, "data", { signal });
  const closed = once(child, "close", { signal });
  const send = () => {
    const socket = createConnection(socketPath());
    socket.on("error", () => socket.destroy());
    socket.resume();
    socket.end('{"jsonrpc":"2.0","id":0,"method":"daemon.hello"}\n');
  };
  send();
  const timer = setInterval(send, 100);
  try {
    await closed;
    assert.equal(child.exitCode, 0);
  } finally {
    clearInterval(timer);
  }
});
