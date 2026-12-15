import assert from "node:assert/strict";
import { spawn, spawnSync, type ChildProcess, type ChildProcessByStdio } from "node:child_process";
import { once } from "node:events";
import { mkdtempSync, rmSync } from "node:fs";
import process from "node:process";
import type { Readable } from "node:stream";
import type { TestContext } from "node:test";

export function isolate(t: TestContext): {
  dir: string;
  start: (idle?: string, cli?: string) => ChildProcessByStdio<null, Readable, null>;
} {
  const dir = mkdtempSync("/tmp/ao-test-");
  const env = process.env;
  process.env = {
    ...env,
    HOME: dir,
    XDG_RUNTIME_DIR: dir,
    AGENT_ORCHESTRATION_ASSETS: dir + "/assets.yaml",
    AO_NO_DAEMON: "0",
  };
  const children: ChildProcess[] = [];
  t.after(async () => {
    for (const child of children) {
      if (child.exitCode !== null || child.signalCode !== null) continue;
      const closed = once(child, "close", { signal: AbortSignal.timeout(10000) });
      child.kill();
      await closed;
    }
    process.env = env;
    rmSync(dir, { recursive: true, force: true });
  });
  function start(idle = "60", cli = "src/cli.ts") {
    const child = spawn(process.execPath, [cli, "daemon", "--foreground", "--idle-seconds", idle], {
      stdio: ["ignore", "pipe", "inherit"],
    });
    children.push(child);
    return child;
  }
  return { dir, start };
}

export const query = (id: number): string =>
  JSON.stringify({ id, jsonrpc: "2.0", method: "query", params: { command: "severity" } });
export function direct(input: string): string {
  const result = spawnSync("python3", ["-I", "bridge.py"], { input, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
  return result.stdout;
}
