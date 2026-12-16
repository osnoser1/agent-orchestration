import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { once } from "node:events";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { createServer, type Socket } from "node:net";
import process from "node:process";
import test, { type TestContext } from "node:test";

import { client, direct, isolate, mutation, query } from "../tooling/daemon-fixture.ts";
import { runtimePath, socketPath } from "./daemon-client.ts";

function write(dir: string, index: number, name = "ledger") {
  return mutation(dir + "/" + name)
    .replace("test-write", "write-" + index)
    .replace("sample", "row-" + index);
}

function fixture(t: TestContext, durable = true) {
  const setup = isolate(t);
  const { dir } = setup;
  writeFileSync(
    dir + "/assets.yaml",
    "preferences:\n  daemon:\n    mode: on\n    group_commit_ms: 25\n    durability: " +
      (durable ? "on" : "off") +
      "\n",
  );
  return setup;
}

function rows(dir: string) {
  return readFileSync(dir + "/ledger", "utf8")
    .trim()
    .split("\n")
    .map((line) => (JSON.parse(line) as { ref: string }).ref);
}

const timeout = () => ({ signal: AbortSignal.timeout(20000) });

function barrier(dir: string) {
  const path = dir + "/skills/agent-orchestration/scripts/orch_group.py";
  writeFileSync(
    path,
    readFileSync(path, "utf8").replace(
      "    def sync(self):",
      `    def sync(self):
        if self.files and os.path.exists(os.environ["HOME"] + "/armed"):
            import socket
            with socket.socket(socket.AF_UNIX) as gate:
                gate.settimeout(15)
                gate.connect(os.environ["HOME"] + "/barrier")
                gate.recv(1)`,
    ),
  );
}

async function crash(t: TestContext, worker: boolean) {
  const { dir, start } = fixture(t);
  barrier(dir);
  const gate = createServer();
  gate.listen(dir + "/barrier");
  t.after(() => {
    gate.close();
  });
  await once(gate, "listening", timeout());
  const child = start("60", "0");
  await once(child.stdout, "data", timeout());
  const { remote } = await client(dir);
  const health = await remote(JSON.stringify({ jsonrpc: "2.0", id: 1, method: "daemon.health" }));
  assert.ok(health !== undefined);
  const pid = (JSON.parse(health) as { result: { worker_pid: number } }).result.worker_pid;
  assert.ok((await remote(write(dir, 128)))?.includes('"status":0') === true);
  const connected = once(gate, "connection", timeout());
  writeFileSync(dir + "/armed", "");
  const batch = Array.from({ length: 128 }, (_, i) => write(dir, i));
  const pending = Promise.all(batch.map((raw) => remote(raw)));
  const socket = (await connected)[0] as Socket;
  const closed = once(child, "close", timeout());
  try {
    assert.ok(rows(dir).length > 1);
    if (worker) process.kill(pid, "SIGKILL");
    else {
      const exit = once(child, "exit", timeout());
      child.kill("SIGKILL");
      await exit;
    }
  } finally {
    socket.end();
  }
  await closed;
  const replies = await pending;
  assert.ok(replies.every((reply) => reply === undefined));
  const restarted = start("60", "0");
  await once(restarted.stdout, "data", timeout());
  assert.ok((await remote(query(1)))?.includes('"status":0') === true);
  assert.ok(rows(dir).includes("row-128"));
  assert.throws(() => process.kill(pid, 0), { code: "ESRCH" });
  const retries = direct("[" + batch.join(",") + "]");
  assert.equal(retries.split('"status":0').length - 1, 128);
  assert.deepEqual(rows(dir).sort(), Array.from({ length: 129 }, (_, i) => "row-" + i).sort());
  const done = once(restarted, "close", timeout());
  restarted.kill();
  await done;
  assert.ok(!existsSync(socketPath()) && !existsSync(runtimePath(socketPath())));
}

for (let i = 0; i < Number(process.env.AO_CHAOS_RUNS ?? 2); i++) {
  await test("SIGKILL before sync, retry all 128 writers " + i, async (t) => crash(t, i % 2 === 1));
}

await test("local append completes while a durable group is waiting to sync", async (t) => {
  const { dir, start } = fixture(t);
  barrier(dir);
  const gate = createServer();
  gate.listen(dir + "/barrier");
  t.after(() => {
    gate.close();
  });
  await once(gate, "listening", timeout());
  const child = start();
  await once(child.stdout, "data", timeout());
  const { remote } = await client(dir);
  const connected = once(gate, "connection", timeout());
  writeFileSync(dir + "/armed", "");
  const first = remote(write(dir, 0));
  const socket = (await connected)[0] as Socket;
  try {
    assert.ok(direct(write(dir, 1)).includes('"status":0'));
  } finally {
    socket.end();
  }
  assert.ok((await first)?.includes('"status":0') === true);
  assert.deepEqual(rows(dir), ["row-0", "row-1"]);
});

for (const durable of [true, false]) {
  await test(
    "count file and directory barriers and isolate errors, durable=" + String(durable),
    (t) => {
      const { dir } = fixture(t, durable);
      const bridge = dir + "/engine/bridge.py";
      const preload = `
real_sync = os.fsync
def count(fd):
    for name in ("ledger", "fail", "other", "."):
        path = os.path.join(os.environ["HOME"], name)
        if os.path.exists(path) and os.path.samestat(os.stat(path), os.fstat(fd)):
            print(name, file=sys.stderr)
            if name == "fail":
                raise OSError("forced")
    real_sync(fd)
os.fsync = count
`;
      writeFileSync(
        bridge,
        readFileSync(bridge, "utf8").replace("def main():", preload + "\ndef main():"),
      );
      const bad = write(dir, 1).replace("write-1", "!");
      const requests = [
        write(dir, 0),
        bad,
        write(dir, 2),
        write(dir, 3, "fail"),
        write(dir, 4, "other"),
      ];
      const lines = requests.map((raw) => "null\t" + raw + "\n").join("");
      const input = durable ? requests.length + "\t" + lines : lines;
      const result = spawnSync(
        "python3",
        ["-I", bridge, "--serve", ...(durable ? ["--durable"] : [])],
        { input, encoding: "utf8", timeout: 10000 },
      );
      assert.equal(result.status, 0, result.stderr);
      assert.deepEqual(
        result.stderr.trim().split("\n").filter(Boolean).sort(),
        durable ? [".", "fail", "ledger", "other"] : [],
      );
      const replies = result.stdout.trim().split("\n");
      assert.equal(replies.length, 5);
      for (const i of [0, 2, 4]) assert.ok(replies[i]?.includes('"status":0') === true);
      assert.equal(replies[1]?.includes("action: pass a 1"), durable);
      assert.ok(replies[3]?.includes(durable ? "action:" : '"status":0') === true);
      assert.deepEqual(rows(dir), ["row-0", "row-2"]);
    },
  );
}

await test("invalid group settings stop startup with one repair", async (t) => {
  const { dir, start } = fixture(t);
  for (const [key, value] of [
    ["group_commit_ms", "26"],
    ["durability", "maybe"],
  ] as const) {
    writeFileSync(
      dir + "/assets.yaml",
      "preferences:\n  daemon:\n    " + key + ": " + value + "\n",
    );
    const child = start();
    await once(child, "close", timeout());
    assert.equal(child.exitCode, 1);
    assert.equal(child.errors.trim().split("\n").length, 1);
    assert.ok(child.errors.includes("action: set preferences.daemon." + key));
  }
});

await test("only committed results publish and a failed sync cannot replay success", async (t) => {
  const { dir, start } = fixture(t);
  const bridge = dir + "/engine/bridge.py";
  const preload = `
real_sync = os.fsync
def fail_sync(fd):
    name = os.path.join(os.environ["HOME"], "broken")
    if os.path.exists(name) and os.path.samestat(os.stat(name), os.fstat(fd)):
        raise OSError("forced")
    real_sync(fd)
os.fsync = fail_sync
`;
  writeFileSync(
    bridge,
    readFileSync(bridge, "utf8").replace("def main():", preload + "\ndef main():"),
  );
  const child = start();
  await once(child.stdout, "data", timeout());
  const { remote } = await client(dir);
  const broken = write(dir, 1, "broken");
  const [first, error, last] = await Promise.all([
    remote(write(dir, 0)),
    remote(broken),
    remote(write(dir, 2)),
  ]);
  assert.ok(first?.includes('"status":0') === true && last?.includes('"status":0') === true);
  assert.ok(error?.includes("action:") === true);
  assert.equal(await remote(broken), error);
  const events = await remote(
    JSON.stringify({ jsonrpc: "2.0", id: 1, method: "daemon.events", params: { since_seq: 0 } }),
  );
  assert.ok(events?.includes('"next_seq":2') === true);
  assert.ok(direct(broken).includes('"status":0'));
  assert.equal(
    readFileSync(dir + "/broken", "utf8")
      .trim()
      .split("\n").length,
    1,
  );
});
