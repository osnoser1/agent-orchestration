import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import {
  copyFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  realpathSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { createServer } from "node:net";
import process from "node:process";
import { after, before, test } from "node:test";

import { frames } from "../src/daemon-frames.ts";
import { direct, query } from "./daemon-fixture.ts";

const dir = realpathSync(mkdtempSync("/tmp/ao-native-client-"));
const engine = process.cwd();
const install = dir + "/install";
const binary = install + "/client";
const built = process.argv[2];
const env = { ...process.env, HOME: dir, XDG_RUNTIME_DIR: dir };
const scriptc = "node_modules/.bin/scriptc";
const flags = ["--node-islands", "off"];
const identity = (path: string): string => {
  const { dev, ino } = statSync(path, { bigint: true });
  return `${dev}:${ino}`;
};
const expected = {
  engine_root: engine,
  engine_id: identity(engine),
  scripts_id: identity("../skills/agent-orchestration/scripts"),
  engine_version: readFileSync("../skills/agent-orchestration/SKILL.md", "utf8")
    .split('version: "')[1]
    ?.split('"')[0],
};

after(() => rmSync(dir, { recursive: true, force: true }));
before(() => {
  if (built === undefined) return;
  mkdirSync(install);
  copyFileSync(built, binary);
});

void test(
  "scriptc covers the daemon client with Node islands off",
  { skip: built === undefined && "run pnpm test:daemon-native with scriptc installed" },
  () => {
    const result = spawnSync(
      scriptc,
      ["coverage", "src/daemon-client.ts", ...flags, "--fail-on", "divergences"],
      { env, encoding: "utf8" },
    );
    assert.equal(result.status, 0, result.stdout + result.stderr);
  },
);

if (built !== undefined) {
  void test("installed compiled probe resolves checkout identity outside the source cwd", () => {
    assert.ok(existsSync(binary), "installed identity probe executable is missing");
    const checkout = dir + "/other/engine";
    const skill = dir + "/other/skills/agent-orchestration";
    mkdirSync(checkout, { recursive: true });
    mkdirSync(skill + "/scripts", { recursive: true });
    writeFileSync(skill + "/SKILL.md", 'version: "fixture-version"\n');
    const result = spawnSync(binary, [checkout, "identity"], {
      cwd: install,
      env,
      encoding: "utf8",
    });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stderr, "");
    assert.deepEqual(JSON.parse(result.stdout), {
      engine_root: checkout,
      engine_id: identity(checkout),
      scripts_id: identity(skill + "/scripts"),
      engine_version: "fixture-version",
    });
  });

  void test("compiled probe sends hello and request to a live peer", async (t) => {
    assert.ok(existsSync(binary), "compiled transport probe executable is missing");
    const path = dir + "/ao/d.sock";
    mkdirSync(dir + "/ao", { mode: 0o700 });
    const raw = query(1);
    const reply = direct(raw);
    const accepted: string[] = [];
    let connections = 0;
    const server = createServer((socket) => {
      void serve(socket).catch(() => socket.destroy());
    });
    async function serve(socket: import("node:net").Socket): Promise<void> {
      connections += 1;
      for await (const line of frames(socket)) {
        accepted.push(line);
        if (accepted.length === 1) {
          socket.write(JSON.stringify({ jsonrpc: "2.0", id: 0, result: expected }) + "\n");
        } else {
          socket.end(reply);
        }
      }
    }
    server.listen(path);
    await once(server, "listening");
    t.after(() => server.close());
    const child = spawn(binary, [engine, "request", raw], { cwd: install, env });
    const stdout: Buffer[] = [];
    const stderr: Buffer[] = [];
    child.stdout.on("data", (chunk: Buffer) => stdout.push(chunk));
    child.stderr.on("data", (chunk: Buffer) => stderr.push(chunk));
    t.after(() => {
      if (child.exitCode === null && child.signalCode === null) child.kill();
    });
    await once(child, "close", { signal: AbortSignal.timeout(10000) });
    assert.equal(child.exitCode, 0, Buffer.concat(stderr).toString());
    assert.equal(Buffer.concat(stderr).toString(), "");
    assert.equal(Buffer.concat(stdout).toString(), reply);
    assert.equal(connections, 1);
    assert.equal(accepted.length, 2);
    const hello = JSON.parse(accepted[0] ?? "") as Record<string, unknown>;
    assert.equal(hello.method, "daemon.hello");
    assert.equal(hello.id, 0);
    for (const [key, value] of Object.entries(expected)) assert.equal(hello[key], value);
    assert.equal(accepted[1], raw);
  });
}
