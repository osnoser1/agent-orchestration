import assert from "node:assert/strict";
import { once } from "node:events";
import { existsSync, lstatSync, readFileSync, writeFileSync } from "node:fs";
import { request } from "node:http";
import process from "node:process";
import test from "node:test";

import { client, isolate, query } from "../tooling/daemon-fixture.ts";
import { engineVersion, runtimePath, socketPath } from "./daemon-client.ts";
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
  if (signal === "SIGTERM") assert.equal(child.exitCode, 0, child.errors);
}
function send(
  data: Runtime,
  headers: Record<string, string | string[] | null> = {},
  raw = query(7),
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
