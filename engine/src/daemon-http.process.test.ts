import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import { once } from "node:events";
import { cpSync, renameSync, existsSync, lstatSync, readFileSync, writeFileSync } from "node:fs";
import { request } from "node:http";
import process from "node:process";
import test from "node:test";

import { client, direct, isolate, mutation, query } from "../tooling/daemon-fixture.ts";
import { runtimePath, socketPath, engineVersion } from "./daemon-checkout.ts";
import { maxRequest } from "./daemon-frames.ts";

type Start = ReturnType<typeof isolate>["start"];
type Runtime = {
  pid: number;
  engine_version: string;
  skill_version: string;
  schema_hash: string;
  uds_path: string;
  http_url: string;
  token: string;
  started_at: string;
};
const file = () => runtimePath(socketPath());
async function ready(child: ReturnType<Start>) {
  const signal = AbortSignal.timeout(10000);
  await once(child.stdout, "data", { signal });
  const data = JSON.parse(readFileSync(file(), "utf8")) as Runtime;
  assert.equal(data.pid, child.pid);
  return data;
}
async function stop(child: ReturnType<Start>, signal: NodeJS.Signals = "SIGTERM") {
  const closed = once(child, "close", { signal: AbortSignal.timeout(10000) });
  child.kill(signal);
  await closed;
  if (signal !== "SIGKILL") assert.equal(child.exitCode, 0, child.errors);
}
function send(
  data: Runtime,
  headers: Record<string, string | string[] | null> = {},
  raw: string | Buffer = query(7),
  method = "POST",
  path = "/mcp",
) {
  const fields: Record<string, string | string[]> = {
    Authorization: "Bearer " + data.token,
    "X-Orch-Client-Version": data.engine_version,
  };
  for (const [key, value] of Object.entries(headers)) {
    if (value === null) delete fields[key];
    else fields[key] = value;
  }
  return new Promise<{ status: number | undefined; body: string }>((resolve, reject) => {
    const req = request(
      data.http_url,
      { headers: fields, method, path, agent: false, signal: AbortSignal.timeout(10000) },
      (res) => {
        let body = "";
        res.setEncoding("utf8").on("data", (chunk: string) => {
          body += chunk;
        });
        res.once("end", () => resolve({ status: res.statusCode, body }));
        res.once("error", reject);
      },
    );
    req.once("error", reject);
    req.end(raw);
  });
}

await test("only authenticated loopback POSTs reach the worker", async (t) => {
  const { start } = isolate(t);
  const child = start("60", "0");
  const data = await ready(child);
  const { host, origin, port } = new URL(data.http_url);
  const valid = "Bearer " + data.token;
  const denied = { status: 403, body: "" };
  for (const headers of [
    { Authorization: null },
    { Authorization: valid.slice(0, -1) },
    { Authorization: valid + "0" },
    { Authorization: "Bearer " },
    { Authorization: "Bearer " + "x".repeat(64) },
    { Authorization: "Basic " + data.token },
    { Authorization: [valid, valid] },
    { Host: "127.0.0.1.invalid:" + port },
    { Host: "127.0.0.1:0" },

    { Origin: "null" },
    { Origin: origin + "@invalid.test" },
    { Origin: "https://" + host },
    { Origin: [origin, origin] },
    { Origin: "http://localhost:" + port },
  ])
    assert.deepEqual(await send(data, headers), denied);
  assert.deepEqual(await send(data, {}, query(7), "PUT"), denied);
  assert.deepEqual(await send(data, {}, query(7), "POST", "/other"), denied);
  for (const version of [null, "wrong", [data.engine_version, data.engine_version]]) {
    const response = await send(data, { "X-Orch-Client-Version": version });
    assert.deepEqual(JSON.parse(response.body), {
      jsonrpc: "2.0",
      id: 7,
      error: { code: -32001, message: "VERSION_SKEW" },
    });
  }
  assert.equal((await send(data, { Origin: origin })).status, 200);
  assert.equal(
    (await send(data, { Host: "localhost:" + port, Origin: "http://localhost:" + port })).status,
    200,
  );
  await stop(child);
  assert.ok(!child.errors.includes(data.token));
});

await test("HTTP and UDS share query, control, batch and notification replies", async (t) => {
  const { dir, start } = isolate(t);
  const data = await ready(start("60", "0"));
  const { remote, engineId, engineRoot, scriptsId } = await client(dir);
  for (const raw of [
    query(7),
    "[\n" + query(1) + "," + query(2) + "\n]",
    '{"jsonrpc":"2.0","id":3,"method":"daemon.health"}',
    JSON.stringify({
      jsonrpc: "2.0",
      id: 3,
      method: "daemon.hello",
      engine_version: engineVersion,
      engine_id: engineId,
      engine_root: engineRoot,
      scripts_id: scriptsId,
    }),
    '{"jsonrpc":"2.0","method":"query","params":{"command":"severity"}}',
  ]) {
    const reply = await remote(raw);
    assert.ok(reply !== undefined);
    assert.deepEqual(await send(data, {}, raw), { status: reply === "" ? 202 : 200, body: reply });
  }
  for (const raw of [Buffer.from([255]), Buffer.from("\uFEFF" + query(7))]) {
    const parseError = direct(raw);
    assert.ok(parseError.includes("-32700"));
    const { createConnection } = await import("node:net");
    const socket = createConnection(socketPath());
    try {
      const { frames } = await import("./daemon-frames.ts");
      const lines = frames(socket);
      socket.write(
        JSON.stringify({
          jsonrpc: "2.0",
          id: 1,
          method: "daemon.hello",
          engine_version: engineVersion,
          engine_id: engineId,
          engine_root: engineRoot,
          scripts_id: scriptsId,
        }) + "\n",
      );
      await lines.next();
      socket.write(raw);
      socket.write("\n");
      assert.equal((await lines.next()).value, parseError.trim());
    } finally {
      socket.destroy();
    }
    assert.deepEqual(await send(data, {}, raw), { status: 400, body: parseError });
  }
  const full = query(7).padEnd(maxRequest);
  assert.equal((await send(data, {}, full)).status, 200);
  assert.equal((await send(data, {}, full + " ")).status, 413);
  assert.equal((await send(data, {}, query(7) + "\n" + query(8))).status, 400);
  assert.equal((await send(data)).body, await remote(query(7)));
});

await test("atomic private discovery records the actual listener and rotates after a crash", async (t) => {
  const { dir, start } = isolate(t);
  writeFileSync(
    dir + "/observe.cjs",
    `
    const net=require("node:net"), fs=require("node:fs");
    const listen=net.Server.prototype.listen, rename=fs.renameSync;
    net.Server.prototype.listen=function(...args) {
      this.once("listening",()=>{
        const a=this.address();
        if(typeof a==="object" && a) fs.writeFileSync("${dir}/bound",a.address+":"+a.port);
      });
      return listen.apply(this,args);
    };
    fs.renameSync=function(from,to) {
      if(to.endsWith("orchd.runtime.json")) {
        JSON.parse(fs.readFileSync(from,"utf8"));
        fs.writeFileSync("${dir}/published",String(fs.statSync(from).ino));
      }
      return rename(from,to);
    };
  `,
  );
  process.env.NODE_OPTIONS = "--require=" + dir + "/observe.cjs";
  const first = start("60", "0");
  const data = await ready(first);
  assert.equal(lstatSync(file()).mode & 0o777, 0o600);
  assert.equal(String(lstatSync(file()).ino), readFileSync(dir + "/published", "utf8"));
  assert.equal(data.uds_path, socketPath());
  assert.equal(data.engine_version, engineVersion);
  assert.equal(data.skill_version, engineVersion);
  assert.equal(data.schema_hash.length, 64);
  assert.ok(Number.isFinite(Date.parse(data.started_at)));
  assert.equal(data.token.length, 64);
  const bound = readFileSync(dir + "/bound", "utf8");
  assert.ok(bound.startsWith("127.0.0.1:"));
  assert.equal(data.http_url, "http://" + bound + "/mcp");
  assert.equal((await send(data)).status, 200);
  await stop(first, "SIGKILL");
  assert.ok(existsSync(file()));
  writeFileSync(file() + ".tmp", "stale");
  const plain = start();
  await once(plain.stdout, "data");
  assert.ok(!existsSync(file()) && !existsSync(file() + ".tmp"));
  await stop(plain);
  const next = start("60", "0");
  const fresh = await ready(next);

  assert.ok(fresh.token !== data.token);
  assert.equal((await send({ ...fresh, token: data.token })).status, 403);
  assert.equal((await send(fresh)).status, 200);
  await stop(next);
  assert.ok(!existsSync(file()));
  await assert.rejects(send(fresh));
});

await test("HTTP is opt-in, supports preferences and honors the kill switch", async (t) => {
  const { dir, start } = isolate(t);
  const child = start();
  await once(child.stdout, "data");
  assert.ok(!existsSync(file()));
  await stop(child);
  const path = dir + "/assets.yaml";
  writeFileSync(path, "preferences:\n  daemon:\n    http_port: 0\n");
  const enabled = start();
  assert.equal((await send(await ready(enabled))).status, 200);
  await stop(enabled);
  writeFileSync(path, "preferences:\n  daemon:\n    http_port: 65536\n");
  const invalid = start();
  await once(invalid, "close");
  assert.equal(invalid.exitCode, 1);
  assert.ok(invalid.errors.includes("preferences.daemon.http_port"));
  const override = start("60", "0");
  await ready(override);
  await stop(override);
  process.env.AO_NO_DAEMON = "1";
  const disabled = start("60", "0");
  await once(disabled, "close", { signal: AbortSignal.timeout(10000) });
  assert.equal(disabled.exitCode, 0);
  assert.ok(!existsSync(file()) && !existsSync(socketPath()));
});

await test("a malformed dispatcher reply never reaches HTTP clients", async (t) => {
  const { dir, start } = isolate(t);
  writeFileSync(
    dir + "/engine/bridge.py",
    'import sys\nfor line in sys.stdin: print("invalid",flush=True)\n',
  );
  const data = await ready(start("60", "0"));
  assert.deepEqual(await send(data), { status: 502, body: "" });
});

await test("an occupied port leaves neither discovery nor a running UDS server", async (t) => {
  const { start } = isolate(t);
  const { createServer } = await import("node:net");
  const blocker = createServer();
  blocker.listen(0, "127.0.0.1");
  t.after(() => {
    blocker.close();
  });
  await once(blocker, "listening");
  const bound = blocker.address();
  assert.ok(bound !== null && typeof bound === "object");
  const child = start("60", String(bound.port));
  await once(child, "close", { signal: AbortSignal.timeout(10000) });
  assert.equal(child.exitCode, 1);
  assert.ok(child.errors.includes("EADDRINUSE"));
  assert.ok(!existsSync(file()) && !existsSync(socketPath()));
});

await test("HTTP enforces the shared client deadline even during worker dispatch", async (t) => {
  const { dir, start } = isolate(t);
  const source = dir + "/engine/src/daemon-client.ts";
  writeFileSync(
    source,
    readFileSync(source, "utf8").replace("deadlineMs = 5000", "deadlineMs = 250"),
  );
  writeFileSync(dir + "/engine/bridge.py", "import sys\nsys.stdin.read()\n");
  const child = start("60", "0");
  const data = await ready(child);
  await assert.rejects(send(data), { code: "ECONNRESET" });
  await stop(child);
});

await test("SIGHUP removes discovery and the socket", async (t) => {
  const { start } = isolate(t);
  const child = start("60", "0");
  await ready(child);
  await stop(child, "SIGHUP");
  assert.ok(!existsSync(file()) && !existsSync(socketPath()));
});

await test("HTTP retires a replaced scripts checkout before dispatch", async (t) => {
  const { dir, start } = isolate(t);
  const child = start("60", "0");
  const data = await ready(child);
  const closed = once(child, "close", { signal: AbortSignal.timeout(10000) });
  assert.equal((await send(data)).status, 200);
  renameSync(dir + "/skills", dir + "/skills.old");
  cpSync(dir + "/skills.old", dir + "/skills", { recursive: true });
  await assert.rejects(send(data));
  await closed;
  assert.equal(child.exitCode, 0, child.errors);
  assert.ok(!existsSync(file()));
});

await test("HTTP ignores caller context after a UDS overlay", async (t) => {
  const { dir, start } = isolate(t);
  const levels = Array.from({ length: 5 }, (_, i) => "        P" + i + ": overlay " + i).join("\n");
  writeFileSync(
    dir + "/assets.yaml",
    "harnesses:\n  t3:\n    preferences:\n      severity_scale:\n" + levels + "\n",
  );
  const data = await ready(start("60", "0"));
  const expected = direct(query(7));
  process.env.T3CODE_THREAD_ID = "only-uds";
  const { remote } = await client(dir);
  const caller = direct(query(7));
  assert.notEqual(caller, expected);
  assert.equal(await remote(query(7)), caller);
  const raw = JSON.stringify({
    ...(JSON.parse(query(7)) as object),
    context: { env: process.env, umask: 0 },
  });
  assert.equal((await send(data, {}, raw)).body, expected);
});

function events(params: object = {}) {
  return JSON.stringify({
    jsonrpc: "2.0",
    id: 8,
    method: "daemon.events",
    params: { since_seq: 0, ...params },
  });
}

function page(raw: string | undefined) {
  assert.ok(raw !== undefined);
  return (
    JSON.parse(raw) as {
      result: {
        epoch: string;
        next_seq: number;
        truncated: boolean;
        events: { seq: number; kind: string; ref?: string; at: string }[];
      };
    }
  ).result;
}

// A registration barrier avoids races between transports and signal delivery.
function observeWaiters(dir: string) {
  const source = dir + "/engine/src/daemon-events.ts";
  writeFileSync(
    source,
    readFileSync(source, "utf8").replace(
      "this.waiters.add(wake);",
      'this.waiters.add(wake); console.log("waiting");',
    ),
  );
}

await test("UDS commits wake HTTP readers and restart invalidates the cursor", async (t) => {
  const { dir, start } = isolate(t);
  observeWaiters(dir);
  const { remote } = await client(dir);
  const child = start("60", "0");
  const data = await ready(child);
  const write = mutation(dir + "/log.jsonl");
  assert.ok((await remote(write.replace("--risk", "--bad-flag")))?.includes('"error"') === true);
  await remote(query(1));
  const empty = page(await remote(events({ wait_ms: 10 })));
  assert.equal(empty.next_seq, 0);
  const registered = once(child.stdout, "data", { signal: AbortSignal.timeout(10000) });
  const waiting = send(data, {}, events({ wait_ms: 60000, kinds: ["log"] })).then((response) => ({
    response,
    end: Date.now(),
  }));
  await registered;
  assert.ok((await remote(write))?.includes('"status":0') === true);
  const { response, end } = await waiting;
  const result = page(response.body);
  assert.equal(result.events.length, 1);
  const first = result.events[0];
  assert.ok(first);
  assert.equal(first.ref, "sample");
  t.diagnostic("commit to HTTP reader (ms) " + (end - Date.parse(first.at)));
  assert.equal(response.body, await remote(events()));
  await stop(child);
  const next = start("60", "0");
  await ready(next);
  const reset = page(await remote(events({ epoch: empty.epoch })));
  assert.notEqual(reset.epoch, empty.epoch);
  assert.equal(reset.truncated, true);
});

for (const exit of ["SIGTERM", "idle", "crash"]) {
  await test("waiting readers receive a final snapshot on " + exit, async (t) => {
    const { dir, start } = isolate(t);
    observeWaiters(dir);
    const child = start(exit === "idle" ? "1" : "60", "0");
    const data = await ready(child);
    const { remote } = await client(dir);
    const closed = once(child, "close", { signal: AbortSignal.timeout(10000) });
    const registered = once(child.stdout, "data", { signal: AbortSignal.timeout(10000) });
    const waiting = remote(events({ wait_ms: 4000 }));
    await registered;
    const second = once(child.stdout, "data", { signal: AbortSignal.timeout(10000) });
    const http = send(data, {}, events({ wait_ms: 4000 }));
    await second;
    if (exit === "SIGTERM") child.kill();
    if (exit === "crash") {
      const health = await send(data, {}, '{"jsonrpc":"2.0","id":1,"method":"daemon.health"}');
      const { result } = JSON.parse(health.body) as { result: { worker_pid: number } };
      process.kill(result.worker_pid, "SIGKILL");
    }
    assert.equal(page(await waiting).next_seq, 0);
    assert.equal(page((await http).body).next_seq, 0);
    await closed;
    assert.equal(child.exitCode, 0, child.errors);
  });
}

await test("excess long polls receive an error while existing readers drain", async (t) => {
  const { start } = isolate(t);
  const child = start("60", "0");
  const data = await ready(child);
  const calls = Array.from({ length: 65 }, () => send(data, {}, events({ wait_ms: 4000 })));
  assert.ok((await Promise.race(calls)).body.includes("-32002"));
  await stop(child);
  const replies = await Promise.all(calls);
  assert.equal(replies.filter((reply) => reply.body.includes("-32002")).length, 1);
});

await test("invalid event capacity gives one repair", async (t) => {
  const { dir, start } = isolate(t);
  writeFileSync(dir + "/assets.yaml", "preferences:\n  daemon:\n    event_capacity: 0\n");
  const child = start();
  await once(child, "close", { signal: AbortSignal.timeout(10000) });
  assert.equal(child.exitCode, 1);
  assert.equal(child.errors.trim().split("\n").length, 1);
  assert.ok(child.errors.includes("action: set preferences.daemon.event_capacity"));
});

await test("an active trickle cannot extend the HTTP response deadline", async (t) => {
  const { dir, start } = isolate(t);
  const source = dir + "/engine/src/daemon-http.ts";
  // Shorten only the response timer so Node's independent header/body limits cannot mask it.
  writeFileSync(
    source,
    readFileSync(source, "utf8").replace("res.destroy(), deadlineMs", "res.destroy(), 250"),
  );
  const data = await ready(start("60", "0"));
  const req = request(data.http_url, {
    method: "POST",
    agent: false,
    headers: {
      Authorization: "Bearer " + data.token,
      "X-Orch-Client-Version": data.engine_version,
    },
    signal: AbortSignal.timeout(10000),
  });
  const response = once(req, "response");
  req.write("{");
  const drip = setInterval(() => req.write(" "), 50);

  try {
    await assert.rejects(response, { code: "ECONNRESET" });
  } finally {
    clearInterval(drip);
    req.destroy();
  }
});

await test("slow HTTP headers expire and the server still accepts requests", async (t) => {
  const { dir, start } = isolate(t);
  const source = dir + "/engine/src/daemon-http.ts";
  writeFileSync(
    source,
    readFileSync(source, "utf8").replace("headersTimeout: deadlineMs", "headersTimeout: 250"),
  );
  const data = await ready(start("60", "0"));
  const { createConnection } = await import("node:net");
  const socket = createConnection(Number(new URL(data.http_url).port), "127.0.0.1");
  try {
    socket.write("POST /mcp HTTP/1.1\r\nHost: ");
    const raw: unknown = (await once(socket, "data", { signal: AbortSignal.timeout(10000) }))[0];
    assert.ok(String(raw).includes("408"));
  } finally {
    socket.destroy();
  }
  assert.equal((await send(data)).status, 200);
});

await test("a worker reply after the HTTP deadline still publishes", async (t) => {
  const { dir, start } = isolate(t);
  const source = dir + "/engine/src/daemon-client.ts";
  writeFileSync(
    source,
    readFileSync(source, "utf8").replace("deadlineMs = 5000", "deadlineMs = 500"),
  );
  const { createServer } = await import("node:net");
  const gate = createServer();
  gate.listen(dir + "/gate");
  t.after(() => {
    gate.close();
  });
  await once(gate, "listening");
  writeFileSync(
    dir + "/engine/bridge.py",
    `import socket, sys
with socket.socket(socket.AF_UNIX) as s:
    s.connect("${dir}/gate")
    for line in sys.stdin:
        s.recv(1)
        print('{"jsonrpc":"2.0","id":2,"result":{"status":0,"stdout":"","stderr":""}}',flush=True)
`,
  );
  const connected = once(gate, "connection", { signal: AbortSignal.timeout(10000) });
  const data = await ready(start("60", "0"));
  const socket = (await connected)[0] as import("node:net").Socket;
  t.after(() => {
    socket.destroy();
  });
  await assert.rejects(send(data, {}, mutation(dir + "/ledger")), { code: "ECONNRESET" });
  socket.write("ab");
  const { remote } = await client(dir);
  assert.ok((await remote(query(2))) !== undefined);
  assert.equal(page(await remote(events())).next_seq, 1);
});
