import assert from "node:assert/strict";
import test from "node:test";

import { groupQueue } from "./daemon-group.ts";
import { keyed } from "./daemon-rpc.ts";

function capture(delay: number) {
  const lines: string[] = [];
  const queue = groupQueue(delay, (line) => {
    lines.push(line);
    return Promise.resolve(line);
  });
  return { lines, ...queue };
}

await test("flush at the first deadline, at 128 or before a query", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const { lines, submit } = capture(25);
  const first = submit("a", true);
  t.mock.timers.tick(24);
  const second = submit("b", true);
  assert.equal(lines.length, 0);
  t.mock.timers.tick(1);
  assert.deepEqual(lines, ["2\ta", "b"]);
  assert.deepEqual(await Promise.all([first, second]), lines);
  const clients = Array.from({ length: 127 }, () => submit("write", true));
  assert.equal(lines.length, 2);
  clients.push(submit("last", true));
  assert.equal(lines.length, 130);
  assert.equal(lines[2], "128\twrite");
  clients.push(submit("next", true), submit("query", false));
  assert.deepEqual(lines.slice(-2), ["1\tnext", "1\tquery"]);
  await Promise.all(clients);
});

await test("zero delay passes through and unkeyed requests are barriers", async () => {
  const { lines, submit } = capture(0);
  const each = [submit("a", true), submit("b", true)];
  assert.deepEqual(lines, ["1\ta", "1\tb"]);
  await Promise.all(each);
  const params = { argv: ["--idempotency-key=abc"] };
  assert.ok(keyed({ method: "mutate", params }));
  assert.ok(!keyed({ method: "query", params }));
  assert.ok(!keyed({ method: "mutate", params: { argv: [] } }));
});
