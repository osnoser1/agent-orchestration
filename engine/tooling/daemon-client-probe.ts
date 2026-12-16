import process from "node:process";

import { checkoutIdentity, remote } from "../src/daemon-client.ts";

const [root, command, raw, countArg, warmupArg] = process.argv.slice(2);
if (root === undefined) throw new Error("Usage: <engine-root> identity|startup|request|bench");
if (command !== "startup") {
  const identity = checkoutIdentity(root);
  if (command === "identity") {
    console.log(JSON.stringify(identity));
  } else {
    if (raw === undefined) throw new Error("A JSON-RPC request is required");
    const count = countArg === undefined ? 1 : Number(countArg);
    const warmups = warmupArg === undefined ? 0 : Number(warmupArg);
    const samples: number[] = [];
    let expected: string | undefined;
    for (let i = 0; i < count + warmups; i++) {
      const start = process.hrtime.bigint();
      const reply = await remote(raw, identity);
      const ns = Number(process.hrtime.bigint() - start);
      if (reply === undefined) throw new Error("Daemon transport failed");
      expected ??= reply;
      if (reply !== expected) throw new Error("Daemon returned inconsistent replies");
      if (i >= warmups) samples.push(ns);
    }
    if (command === "bench") console.log(JSON.stringify({ samples, reply: expected }));
    else process.stdout.write(expected ?? "");
  }
}
