import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { createConnection, createServer, type Socket } from "node:net";
import test, { type TestContext } from "node:test";

import { client, isolate, mutation, query } from "../tooling/daemon-fixture.ts";
import { runtimePath, socketPath } from "./daemon-client.ts";

function events(wait_ms = 0) {
  return JSON.stringify({
    jsonrpc: "2.0",
    id: 8,
    method: "daemon.events",
    params: { since_seq: 0, wait_ms },
  });
}
function patch(path: string, before: string, after: string) {
  const code = readFileSync(path, "utf8");
  assert.ok(code.includes(before));
  writeFileSync(path, code.replace(before, after));
}
async function launch(t: TestContext, prepare?: (dir: string) => void, idle = "60") {
  const { dir, start } = isolate(t);
  prepare?.(dir);
  const child = start(idle, "0");
  const data = () => once(child.stdout, "data", { signal: AbortSignal.timeout(10000) });
  await data();
  const { http_url, token, engine_version } = JSON.parse(
    readFileSync(runtimePath(socketPath()), "utf8"),
  ) as { http_url: string; token: string; engine_version: string };
  const { remote } = await client(dir);
  async function post(body: string, signal = AbortSignal.timeout(10000)) {
    const res = await fetch(http_url, {
      method: "POST",
      body,
      signal,
      headers: {
        Authorization: "Bearer " + token,
        "X-Orch-Client-Version": engine_version,
        Connection: "close",
      },
    });
    assert.equal(res.status, 200);
    return res.text();
  }
  return { dir, child, data, remote, post, port: Number(new URL(http_url).port) };
}

await test("URL labels drop credentials and navigation on both transports", async (t) => {
  const { dir, remote, post } = await launch(t);
  const log = JSON.parse(mutation(dir + "/ledger")) as { params: { argv: string[] } };
  log.params.argv.push("--repo", "https://x-access-token:ghs_SECRET456@github.com/o/r.git");
  const raw = JSON.stringify(log).replace(
    "sample",
    "https://alice:ghp_SECRET123@github.com/o/r/pull/1?access_token=QSECRET#frag",
  );
  assert.ok((await remote(raw))?.includes('"status":0') === true);
  mkdirSync(dir + "/plans");
  writeFileSync(
    dir + "/plans/q.md",
    "# Q\n\n## Current state\n\n### Items\n| Item | What | State | PR / issue | Needs owner |\n" +
      "|---|---|---|---|---|\n| A | sample | pending | | no |\n",
  );
  const refs = "https://github.com/o/r/pull/5, https://github.com/o/r/pull/6";
  const secret = refs.replace("//github.com/o/r/pull/6", "//x:ghs_SECRET789@github.com/o/r/pull/6");
  const argv = ["q", "A", "--plans-dir", dir + "/plans", "--ref", secret];
  const item = { jsonrpc: "2.0", id: 3, method: "mutate", params: { command: "item", argv } };
  assert.ok((await remote(JSON.stringify(item)))?.includes('"status":0') === true);
  const body = await post(events());
  assert.equal(body, await remote(events()));
  for (const marker of ["@", "?", "#", "SECRET"]) assert.ok(!body.includes(marker));
  assert.ok(body.includes('"ref":"https://github.com/o/r/pull/1"'));
  assert.ok(body.includes(`"ref":"${refs}"`));
  assert.ok(body.includes('"repo":"https://github.com/o/r.git"'));
});

await test("authenticated HTTP still works with 300 idle connections", async (t) => {
  const { port, post } = await launch(t);
  const sockets = Array.from({ length: 300 }, () => createConnection(port, "127.0.0.1"));
  try {
    await Promise.all(sockets.map((socket) => once(socket, "connect")));
    assert.ok((await post(query(1))).includes('"status":0'));
  } finally {
    for (const socket of sockets) socket.destroy();
  }
});

await test("dispatch-check invalidates a gate hold with status 3", async (t) => {
  const { dir, remote, post } = await launch(t);
  const ledger = dir + "/ledger";
  const argv = [
    "--catalog",
    "../skills/agent-orchestration/catalog.yaml",
    "--ref",
    "item-a",
    "--expected",
    "pool-a:gpt-6.2-sol@high",
    "--provider",
    "pool-b",
    "--model",
    "gpt-6.2-sol",
    "--effort",
    "high",
    "--ledger",
    ledger,
    "--assets",
    dir + "/assets.yaml",
  ];
  const reply = await remote(
    JSON.stringify({
      jsonrpc: "2.0",
      id: 40,
      method: "mutate",
      params: { command: "dispatch-check", argv },
    }),
  );
  assert.ok(reply?.includes('"status":3') === true, reply);
  const rows = readFileSync(ledger, "utf8");
  assert.ok(rows.includes('"gate"') && rows.includes("settings-mismatch"));
  assert.ok((await post(events())).includes('"kind":"dispatch-check"'));
});

await test("queued writes survive HTTP disconnect and late UDS delivery", async (t) => {
  const gate = createServer();
  t.after(() => {
    gate.close();
  });
  const connection = once(gate, "connection", { signal: AbortSignal.timeout(10000) });
  const { dir, remote, post, data } = await launch(t, (root) => {
    gate.listen(root + "/gate");
    patch(
      root + "/engine/bridge.py",
      "for line in sys.stdin.buffer:",
      `import socket
        with socket.socket(socket.AF_UNIX) as gate:
            gate.connect("${root}/gate")
            gate.settimeout(10)
            gate.recv(1)
        for line in sys.stdin.buffer:`,
    );
    patch(
      root + "/engine/src/daemon-worker.ts",
      'child.stdin.write(line + "\\n");',
      'child.stdin.write(line + "\\n"); console.log("queued");',
    );
    patch(root + "/engine/src/daemon-client.ts", "deadlineMs = 5000", "deadlineMs = 500");
  });
  const socket = (await connection)[0] as Socket;
  try {
    const ledger = dir + "/ledger";
    const queued = data();
    const late = remote(mutation(ledger), createConnection, 10000);
    await queued;
    const next = data();
    const abort = new AbortController();
    const disconnected = assert.rejects(
      post(mutation(ledger).replace("test-write", "other"), abort.signal),
    );
    await next;
    abort.abort();
    await disconnected;
    await assert.rejects(post(query(5)));
    socket.end("x");
    assert.ok((await late)?.includes('"status":0') === true);
    await remote(query(7));
    assert.equal(readFileSync(ledger, "utf8").trim().split("\n").length, 2);
    assert.ok((await remote(events()))?.includes('"next_seq":2') === true);
  } finally {
    socket.destroy();
  }
});

for (const transport of ["UDS", "HTTP"]) {
  await test(transport + " disconnects release all 64 waiting slots", async (t) => {
    const { remote, post, data } = await launch(t, (dir) =>
      patch(
        dir + "/engine/src/daemon-events.ts",
        "this.waiters.add(wake);",
        'this.waiters.add(wake); if(this.waiters.size===64)console.log("full");',
      ),
    );
    const full = data();
    const sockets: Socket[] = [];
    const abort = new AbortController();
    const calls = Array.from({ length: 64 }, () =>
      transport === "HTTP"
        ? post(events(4000), abort.signal).catch(() => undefined)
        : remote(events(4000), () => {
            const socket = createConnection(socketPath());
            sockets.push(socket);
            return socket;
          }),
    );
    await full;
    abort.abort();
    for (const socket of sockets) socket.destroy();
    await Promise.all(calls);
    assert.ok((await post(events(10))).includes('"events":[]'));
  });
}

await test("repeated event reads allow idle exit", async (t) => {
  const { child, post } = await launch(t, undefined, "1");
  const closed = once(child, "close", { signal: AbortSignal.timeout(10000) });
  let reads = 0;
  for (; reads < 12; reads++) {
    try {
      await post(events(150));
    } catch {
      break;
    }
  }
  assert.ok(reads > 0 && reads < 12);
  await closed;
  assert.equal(child.exitCode, 0);
});
