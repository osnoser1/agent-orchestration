import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import {
  chmodSync,
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { createServer, type Socket } from "node:net";
import process from "node:process";
import { test, type TestContext } from "node:test";

import { remote, checkoutIdentity, singleLine, socketPath } from "../src/daemon-client.ts";
import { frames } from "../src/daemon-frames.ts";
import { helloMismatch, direct, isolate, mutation, query } from "./daemon-fixture.ts";

const binary = process.argv[2];
const options = {
  skip: binary === undefined && "run pnpm test:daemon-native to build the native RPC executable",
};
const raw = query(1);
const identity = checkoutIdentity(process.cwd());
const hello = (result = identity, id = 0) => JSON.stringify({ jsonrpc: "2.0", id, result }) + "\n";

function fixture(t: TestContext, mode = "on") {
  const { dir, start } = isolate(t, false);
  if (mode)
    writeFileSync(dir + "/assets.yaml", "preferences:\n  daemon:\n    mode: " + mode + "\n");
  const path = socketPath();
  const counter = path + ".fallbacks";
  const calls = dir + "/calls";
  const replay = dir + "/stdin";
  const env = {
    ...process.env,
    ORIGINAL_PATH: process.env.PATH,
    PATH: dir + ":" + process.env.PATH,
  };
  writeFileSync(
    dir + "/python3",
    `#!/bin/sh
PATH="$ORIGINAL_PATH"
if [ "$#" = 2 ] && [ "$1" = -I ]; then
  echo rpc >> "${calls}"
  cat > "${replay}"
  exec python3 "$@" < "${replay}"
fi
exec python3 "$@"
`,
    { mode: 0o700 },
  );
  const count = () =>
    existsSync(calls) ? readFileSync(calls, "utf8").trim().split("\n").length : 0;
  async function run(
    input: string | Buffer = raw,
    extra: NodeJS.ProcessEnv = {},
    args = ["--rpc"],
  ) {
    assert.ok(binary !== undefined);
    const child = spawn(binary, args, { env: { ...env, ...extra }, timeout: 10000 });
    const out: Buffer[] = [];
    const err: Buffer[] = [];
    child.stdout.on("data", (b: Buffer) => out.push(b));
    child.stderr.on("data", (b: Buffer) => err.push(b));
    let writeError: NodeJS.ErrnoException | undefined;
    child.stdin.on("error", (error: NodeJS.ErrnoException) => {
      writeError = error;
    });
    child.stdin.end(input);
    await once(child, "close");
    // A rejected environment or a non-RPC command can exit before reading stdin.
    if (
      writeError &&
      (writeError.code !== "EPIPE" || (args[0] === "--rpc" && child.exitCode !== 2))
    )
      throw writeError;
    return {
      code: child.exitCode,
      stdout: Buffer.concat(out).toString(),
      stderr: Buffer.concat(err).toString(),
    };
  }
  const accepted: string[] = [];
  let connections = 0;
  async function listen(reply: (request: string) => string | undefined, endpoint = path) {
    const server = createServer((socket) => {
      connections++;
      void serve(socket).catch(() => socket.destroy());
    });
    async function serve(socket: Socket) {
      for await (const line of frames(socket)) {
        accepted.push(line);
        if (accepted.length % 2 === 0) {
          const data = reply(line);
          if (data !== undefined) socket.end(data);
        }
      }
    }
    server.listen(endpoint);
    await once(server, "listening");
    t.after(() => server.close());
    return server;
  }
  function witness(request: string, local: number, failures: number) {
    assert.equal(connections, 1);
    assert.equal(accepted.length, 2);
    const greeting = JSON.parse(accepted[0] ?? "") as Record<string, unknown>;
    assert.equal(greeting.method, "daemon.hello");
    assert.equal(greeting.id, 0);
    for (const [key, value] of Object.entries(identity)) assert.equal(greeting[key], value);
    assert.equal(accepted[1], singleLine(request));
    assert.equal(count(), local);
    assert.equal(existsSync(counter) ? readFileSync(counter).length : 0, failures);
  }
  return {
    dir,
    start,
    path,
    counter,
    replay,
    count,
    run,
    listen,
    witness,
    connections: () => connections,
    accepted,
  };
}

const success = (stdout: string) => ({ code: 0, stdout, stderr: "" });

for (const mode of ["on", "auto"]) {
  void test("A2 native remote " + mode, options, async (t) => {
    const f = fixture(t, mode);
    let workers = 0;
    await f.listen((request) => {
      workers++;
      return hello() + direct(request);
    });
    const result = await f.run();
    f.witness(raw, 0, 0);
    assert.equal(workers, 1);
    assert.deepEqual(result, success(direct(raw)));
  });

  void test("A8 native kill switch " + mode, options, async (t) => {
    const f = fixture(t, mode);
    await f.listen(() => "");
    const kill = { AO_NO_DAEMON: "1" };
    assert.deepEqual(await f.run(raw, kill), success(direct(raw)));
    assert.notEqual((await f.run("", kill, ["daemon", "--foreground"])).code, null);
    assert.equal(f.count(), 1);
    assert.equal(f.connections(), 0);
    assert.equal(existsSync(f.path + ".settings"), false);
  });
}

for (const mode of ["", "off", "on"]) {
  void test("A1 native direct routes " + (mode || "absent"), options, async (t) => {
    const f = fixture(t, mode);
    await f.listen(() => "");
    if (mode !== "on") assert.deepEqual(await f.run(), success(direct(raw)));
    assert.deepEqual(await f.run("{}", {}, ["hook", "probe"]), success(""));
    const stream = { AO_INTERNAL_STREAM: "contracts" };
    assert.deepEqual(
      await f.run("{}", stream, []),
      await f.run("{}", { ...stream, AO_NO_DAEMON: "1" }, []),
    );
    assert.equal(f.connections(), 0);
  });
}

for (const failure of ["A3 missing", "A4 refused", "A5 denied"]) {
  void test(
    failure,
    {
      ...options,
      skip:
        options.skip !== false
          ? options.skip
          : failure === "A5 denied" && process.getuid?.() === 0 && "requires unprivileged user",
    },
    async (t) => {
      const f = fixture(t);
      if (failure !== "A3 missing") {
        const server = await f.listen(() => "");
        if (failure === "A4 refused") {
          renameSync(f.path, f.path + ".old");
          server.close();
          renameSync(f.path + ".old", f.path);
        } else {
          const denied = f.dir + "/denied";
          mkdirSync(denied);
          renameSync(f.path, denied + "/socket");
          symlinkSync(denied + "/socket", f.path);
          chmodSync(denied, 0);
          mkdirSync(f.counter);
        }
      }
      try {
        assert.deepEqual(await f.run(), success(direct(raw)));
      } finally {
        if (failure === "A5 denied") chmodSync(f.dir + "/denied", 0o700);
      }
      assert.equal(f.count(), 1);
      assert.equal(f.connections(), 0);
      if (failure !== "A5 denied") assert.equal(readFileSync(f.counter).length, 1);
      if (failure === "A3 missing") assert.equal(existsSync(f.path), false);
    },
  );
}

const skew =
  JSON.stringify({ jsonrpc: "2.0", id: 0, error: { code: -32001, message: "VERSION_SKEW" } }) +
  "\n";
const invalid = {
  "A6 version skew": skew,
  "A6 handshake id": hello(identity, 1),
  ...Object.fromEntries(
    Object.keys(identity).map((key) => ["A6 " + key, hello({ ...identity, [key]: "wrong" })]),
  ),
  "A10 malformed": hello() + "invalid\n",
  "A10 reply id":
    hello() +
    JSON.stringify({ jsonrpc: "2.0", id: 7, error: { code: -32603, message: "wrong" } }) +
    "\n",
  "A10 timeout": undefined,
};
for (const [name, prefix] of Object.entries(invalid)) {
  void test(name, options, async (t) => {
    const f = fixture(t);
    const expected = direct(raw);
    await f.listen(() => (prefix === undefined ? undefined : prefix + expected));
    assert.deepEqual(await f.run(), success(expected));
    f.witness(raw, 1, 1);
  });
}

void test("A7 keyed commit then EOF replays original bytes", options, async (t) => {
  const f = fixture(t);
  const ledger = f.dir + "/ledger.jsonl";
  const input = "\r\n" + mutation(ledger) + "\n";
  let receipt = "";
  let committed: Buffer | undefined;
  await f.listen((request) => {
    receipt = direct(request);
    committed = readFileSync(ledger);
    return hello() + receipt.slice(0, -5);
  });
  const result = await f.run(input);
  f.witness(input, 1, 1);
  assert.match(receipt, /"status":0/u);
  assert.deepEqual(result, success(receipt));
  assert.deepEqual(readFileSync(f.replay), Buffer.from(input));
  assert.deepEqual(readFileSync(ledger), committed);
});

void test("A9 unsafe inputs stay local", options, async (t) => {
  const f = fixture(t);
  await f.listen(() => "");
  const unkeyed = mutation(f.dir + "/ledger")
    .replace(',"--idempotency-key","test-write"', "")
    .replace('"log"', '"unknown"');
  for (const input of [unkeyed, "[" + raw + "," + unkeyed + "]", "{", Buffer.from([255])]) {
    assert.deepEqual(await f.run(input), await f.run(input, { AO_NO_DAEMON: "1" }));
  }
  const rejected = await f.run(raw, { BAD: "�" });
  assert.equal(rejected.code, 2);
  assert.equal(rejected.stdout, "");
  assert.match(rejected.stderr, /^action: use UTF-8 arguments and environment without U\+FFFD/u);
  assert.deepEqual(rejected, await f.run(raw, { BAD: "�", AO_NO_DAEMON: "1" }));
  assert.equal(f.connections(), 0);
  assert.equal(f.count(), 8);
});

async function diagnose(f: ReturnType<typeof fixture>, health: string) {
  const counted = existsSync(f.counter);
  const node = await remote(health, identity);
  const runtime = f.dir + "/probe";
  mkdirSync(runtime + "/ao", { recursive: true, mode: 0o700 });
  await f.listen(() => "", runtime + "/ao/d.sock");
  await f.run(health, { PATH: process.env.PATH, XDG_RUNTIME_DIR: runtime });
  const line = f.accepted[0];
  const info = {
    socketBytes: Buffer.byteLength(f.path),
    socket: existsSync(f.path),
    counted,
    nodeAccepted: node !== undefined,
  };
  if (line === undefined) return { ...info, failure: "no native hello" };
  return { ...info, ...helloMismatch(line, identity) };
}

void test("A11 native query matches a live foreground daemon", options, async (t) => {
  const f = fixture(t);
  const child = f.start();
  await once(child.stdout, "data", { signal: AbortSignal.timeout(10000) });
  const health = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "daemon.health" });
  const env = { PATH: process.env.PATH };
  const result = await f.run(health, env);
  if (!result.stdout.includes('"pid":' + String(child.pid)))
    assert.fail(
      JSON.stringify({
        health: result,
        serverExit: child.exitCode,
        serverErrors: child.errors,
        ...(await diagnose(f, health)),
      }),
    );
  assert.deepEqual(await f.run(raw, env), success(direct(raw)));
  assert.equal(existsSync(f.counter), false);
});

void test("A11 PATH lookup checks the actual parent of a symlink target", options, async (t) => {
  const f = fixture(t);
  const child = f.start();
  await once(child.stdout, "data", { signal: AbortSignal.timeout(10000) });
  const health = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "daemon.health" });
  const local = success(direct(health));
  mkdirSync(f.dir + "/target/leaf", { recursive: true });
  symlinkSync(f.dir + "/target/leaf", f.dir + "/link");
  const env = { PATH: f.dir + "/link/..:" + process.env.PATH };
  const first = await f.run(health, env);
  if (process.platform === "darwin") {
    assert.ok(first.stdout.includes('"pid":' + String(child.pid)), first.stdout);
    assert.equal(existsSync(f.counter), false);
  } else assert.deepEqual(first, local);
  symlinkSync(f.dir + "/python3", f.dir + "/target/python3");
  assert.deepEqual(await f.run(health, env), local);
  assert.equal(f.count(), 1);
  assert.equal(readFileSync(f.counter).length, process.platform === "darwin" ? 1 : 2);
});
