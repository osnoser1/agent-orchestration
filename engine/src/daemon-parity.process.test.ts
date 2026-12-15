import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import test from "node:test";

import fc from "fast-check";

import { isolate } from "../tooling/daemon-fixture.ts";
import { groupQueue } from "./daemon-group.ts";
import { keyed } from "./daemon-rpc.ts";

function request(ledger: string, write: boolean, id: number) {
  const argv = ["--ledger", ledger];
  if (write)
    argv.push(
      "--event",
      "friction",
      "--category",
      "navigation",
      "--ref",
      "task-" + id,
      "--note",
      "Test",
      "--severity",
      "P2",
      "--unlinked",
      "--idempotency-key",
      "key-" + id,
      "--now",
      "2026-01-01T00:00:00Z",
    );
  return {
    jsonrpc: "2.0",
    method: write ? "mutate" : "query",
    id,
    params: { command: write ? "log" : "history", argv },
  };
}

await test("1–64 concurrent arrivals match serial worker replies and exact JSONL", async (t) => {
  const { dir } = isolate(t);
  const ledger = dir + "/ledger";
  const bridge = dir + "/engine/bridge.py";
  writeFileSync(
    bridge,
    readFileSync(bridge, "utf8").replace(
      "def main():",
      `
import itertools, uuid
os.environ["AO_HOST_ID"]="fixture"
ids = itertools.count(1)
uuid.uuid4 = lambda: uuid.UUID(int=next(ids))
def main():`,
    ),
  );
  function run(lines: string[]) {
    rmSync(ledger, { force: true });
    rmSync(dir + "/.idempotency", { recursive: true, force: true });
    const child = spawnSync("python3", ["-I", bridge, "--serve", "--durable"], {
      input: lines.join("\n") + "\n",
      encoding: "utf8",
      timeout: 15000,
    });
    assert.equal(child.status, 0, child.stderr);
    assert.equal(child.stdout.split('"status":0').length - 1, lines.length);
    return { replies: child.stdout, bytes: existsSync(ledger) ? readFileSync(ledger) : null };
  }
  await fc.assert(
    fc.asyncProperty(fc.array(fc.boolean(), { minLength: 1, maxLength: 64 }), async (flags) => {
      const lines: string[] = [];
      const { submit, flush } = groupQueue(2, (line) => {
        lines.push(line);
        return Promise.resolve(line);
      });
      const requests = flags.map((write, id) => request(ledger, write, id));
      const arrivals = requests.map((item) => "null\t" + JSON.stringify(item));
      const replies = arrivals.map((line, index) => submit(line, keyed(requests[index])));
      flush();
      assert.deepEqual(await Promise.all(replies), lines);
      assert.deepEqual(run(lines), run(arrivals.map((line) => "1\t" + line)));
    }),
    {
      endOnFailure: true,
      numRuns: 8,
      examples: [[Array.from({ length: 64 }, (_, i) => i % 3 !== 0)]],
    },
  );
});
