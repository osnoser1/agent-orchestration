import assert from "node:assert/strict";
import { getEventListeners } from "node:events";
import test from "node:test";

import fc from "fast-check";

import { EventBus } from "./daemon-events.ts";

await test("a gap or restart requires a refresh, even for an empty filter", async () => {
  const bus = new EventBus(2);
  for (const repo of ["a", "b", "c"]) bus.publish({ repo, kind: "log" });
  const gap = await bus.read({ since_seq: 0 });
  assert.ok(gap);
  assert.deepEqual(
    gap.events.map((event) => event.seq),
    [2, 3],
  );
  assert.equal(gap.oldest_seq, 2);
  assert.equal(gap.truncated, true);
  assert.equal((await bus.read({ since_seq: 9 }))?.truncated, true);
  const filtered = await bus.read({ since_seq: 1, repo: "b", kinds: ["log"] });
  assert.ok(filtered);
  assert.equal(filtered.truncated, false);
  assert.equal(filtered.next_seq, 3);
  assert.deepEqual(
    filtered.events.map((event) => event.repo),
    ["b"],
  );
  assert.deepEqual((await bus.read({ since_seq: 1, kinds: ["item"] }))?.events, []);
  assert.equal((await bus.read({ epoch: "old", since_seq: 3, kinds: [] }))?.truncated, true);
});

await test("interleaved reads return exactly the retained suffix in sequence order", async () => {
  await fc.assert(
    fc.asyncProperty(
      fc.integer({ min: 1, max: 8 }),
      fc.array(fc.oneof(fc.constant(null), fc.nat(20)), { minLength: 1, maxLength: 100 }),
      async (capacity, ops) => {
        const bus = new EventBus(capacity);
        const model: number[] = [];
        for (const op of [...ops, 0]) {
          if (op === null) {
            model.push(model.length + 1);
            bus.publish({ repo: null, kind: "item" });
          } else {
            const since = Math.min(model.length, op);
            const result = await bus.read({ since_seq: since });
            assert.ok(result);
            assert.equal(result.truncated, since < model.length - capacity);
            assert.deepEqual(
              result.events.map((event) => event.seq),
              model.slice(-capacity).filter((seq) => seq > since),
            );
          }
        }
      },
    ),
  );
});

await test("mixed batches publish all mutation results without payloads", async () => {
  const bus = new EventBus(10);
  const request = {
    jsonrpc: "2.0",
    id: 1,
    method: "mutate",
    params: { command: "log", argv: ["--repo=a/b", "--ref", "topic", "--note", "private"] },
  };
  const success = { jsonrpc: "2.0", id: 1, result: { status: 0, stderr: "", stdout: "private" } };
  const items = [
    request,
    { jsonrpc: "2.0", method: "mutate", params: request.params },
    { method: "mutate" },
    { ...request, method: "query" },
    request,
    request,
    { method: "mutate", id: 1 },
  ];
  bus.committed(
    items,
    JSON.stringify([
      success,
      { jsonrpc: "2.0", id: null, error: { code: -32600, message: "Invalid Request" } },
      success,
      { ...success, result: { ...success.result, status: 1 } },
      { id: 1, error: { code: -32602 } },
      success,
    ]),
  );
  const result = await bus.read({ since_seq: 0 });
  assert.ok(result);
  assert.deepEqual(
    result.events.map(({ seq, kind, repo, ref }) => ({ seq, kind, repo, ref })),
    [
      { seq: 1, kind: "log", repo: "a/b", ref: "topic" },
      { seq: 2, kind: "log", repo: "a/b", ref: "topic" },
      { seq: 3, kind: "mutate", repo: null, ref: undefined },
    ],
  );
  assert.ok(!JSON.stringify(result).includes("private"));
});

await test("bad cursors fail before consuming a waiter", async () => {
  const bus = new EventBus(1);
  for (const params of [
    null,
    {},
    { since_seq: -1 },
    { since_seq: 0, wait_ms: -1 },
    { since_seq: 0, wait_ms: 1.5 },
    { since_seq: 0, kinds: [1] },
  ])
    assert.deepEqual(await bus.reply(params), {
      error: { code: -32602, message: "Invalid event cursor" },
    });
});

await test("routing stops at -- and drops oversized labels and mismatched replies", async () => {
  const bus = new EventBus(3);
  const item = {
    method: "mutate",
    id: 1,
    params: { command: "log", argv: ["--ref", "a".repeat(257), "--", "--repo", "ignored"] },
  };
  const result = { jsonrpc: "2.0", id: 1, result: { status: 0, stdout: "", stderr: "" } };
  bus.committed(item, JSON.stringify({ ...result, id: 2 }));
  bus.committed(item, JSON.stringify(result));
  const page = await bus.read({ since_seq: 0 });
  assert.equal(page?.next_seq, 1);
  assert.equal(page.events[0]?.repo, null);
  assert.equal(page.events[0].ref, undefined);
});

await test("4500 ms waits cap at 4000 ms and leave response budget", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  for (const [budget, limit] of [
    [5000, 4000],
    [500, 400],
  ] as const) {
    const bus = new EventBus(1);
    let answered = false;
    const pending = bus.reply({ since_seq: 0, wait_ms: 4500 }, budget).then((reply) => {
      answered = true;
      return reply;
    });
    t.mock.timers.tick(limit - 1);
    await new Promise<void>((resolve) => setImmediate(resolve));
    assert.equal(answered, false);
    t.mock.timers.tick(1);
    await new Promise<void>((resolve) => setImmediate(resolve));
    assert.equal(answered, true);
    assert.ok("result" in (await pending));
  }
});

await test("URL labels drop userinfo, queries and fragments from every listed URL", async () => {
  const token = "x-access-token:ghs_SECRET789@";
  const shapes: [string, string][] = [
    ["https://u:p@ss@h/x", "https://h/x"],
    ["//u:p@h/x", "//h/x"],
    [" //u:p@h/x ", "//h/x"],
    ["https://u:p@h?x#y", "https://h"],
    ["https://h/x?a=1;access_token=SECRET", "https://h/x"],
    ["o/r?next=https://u:p@h/x", "o/r"],
    ["o/r#12", "o/r#12"],
    [`https://github.com/o/r/pull/5, https://${token}github.com/o/r/pull/6`, "two"],
    [`https://${token}github.com/o/r/pull/5?t=SECRET#a, https://github.com/o/r/pull/6`, "two"],
    ["[a](https://u:SECRET@h/x?t=1), [b](https://v:q@h/y#f)", "[a](https://h/x), [b](https://h/y)"],
  ];
  const bus = new EventBus(shapes.length);
  for (const [id, [ref]] of shapes.entries())
    bus.committed(
      { method: "mutate", id, params: { command: "item", argv: ["--ref", ref] } },
      JSON.stringify({ jsonrpc: "2.0", id, result: { status: 0, stdout: "", stderr: "" } }),
    );
  const two = "https://github.com/o/r/pull/5, https://github.com/o/r/pull/6";
  assert.deepEqual(
    (await bus.read({ since_seq: 0 }))?.events.map((event) => event.ref),
    shapes.map(([, label]) => (label === "two" ? two : label)),
  );
});

await test("reads drop their abort listener and answer an aborted signal at once", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const bus = new EventBus(4);
  const { signal } = new AbortController();
  for (const [seq, timer] of [
    [0, true],
    [0, false],
    [1, true],
    [1, false],
  ] as const) {
    const reading = bus.read({ since_seq: seq, wait_ms: 4000 }, signal);
    if (timer) t.mock.timers.tick(4000);
    else bus.publish({ repo: null, kind: "item" });
    assert.equal((await reading)?.next_seq, timer ? seq : seq + 1);
  }
  assert.equal(getEventListeners(signal, "abort").length, 0);
  let answered = false;
  const aborted = bus.read({ since_seq: 2, wait_ms: 4000 }, AbortSignal.abort()).then(() => {
    answered = true;
  });
  await new Promise<void>((resolve) => setImmediate(resolve));
  assert.equal(answered, true);
  await aborted;
});
