import assert from "node:assert/strict";
import { spawn, spawnSync, type ChildProcess, type ChildProcessByStdio } from "node:child_process";
import { once } from "node:events";
import { cpSync, mkdtempSync, rmSync } from "node:fs";
import process from "node:process";
import type { Readable } from "node:stream";
import type { TestContext } from "node:test";

import { validContext } from "../src/daemon-frames.ts";
import { interpreter } from "../src/daemon-path.ts";

function copyCheckout(dir: string, retries = 3): string {
  try {
    return copySources(dir);
  } catch (error) {
    if (retries === 0 || !(error instanceof Error && "code" in error && error.code === "ENOENT"))
      throw error;
    return copyCheckout(dir, retries - 1);
  }
}

function copySources(dir: string) {
  cpSync("src", dir + "/engine/src", {
    recursive: true,
    filter: (path) => !path.startsWith("src/regex-fixture-"),
  });
  cpSync("contracts/wire-v1.json", dir + "/engine/contracts/wire-v1.json");
  cpSync("bridge.py", dir + "/engine/bridge.py");
  cpSync("package.json", dir + "/engine/package.json");
  const skill = "/skills/agent-orchestration/";
  cpSync(".." + skill + "SKILL.md", dir + skill + "SKILL.md");
  cpSync(".." + skill + "scripts", dir + skill + "scripts", {
    recursive: true,
    filter: (path) => !path.endsWith("__pycache__"),
  });
  return dir + "/engine/src/cli.ts";
}

export function isolate(
  t: TestContext,
  copy = true,
): {
  dir: string;
  cli: string;
  start: (
    idle?: string | null,
    port?: string,
  ) => ChildProcessByStdio<null, Readable, Readable> & { errors: string };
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
  const cli = copy ? copyCheckout(dir) : "src/cli.ts";
  function start(idle: string | null = "60", port?: string) {
    const args = [cli, "daemon", "--foreground"];
    if (idle !== null) args.push("--idle-seconds", idle);
    if (port !== undefined) args.push("--http-port", port);
    const child = Object.assign(
      spawn(process.execPath, args, {
        stdio: ["ignore", "pipe", "pipe"],
      }),
      { errors: "" },
    );
    child.stderr.on("data", (chunk) => {
      child.errors += String(chunk);
    });
    t.after(() => {
      assert.doesNotMatch(child.errors, /Traceback|BrokenPipeError/u);
    });
    children.push(child);
    return child;
  }
  return { dir, cli, start };
}

export const query = (id: number): string =>
  JSON.stringify({ id, jsonrpc: "2.0", method: "query", params: { command: "severity" } });
export function direct(input: string | Uint8Array): string {
  const result = spawnSync("python3", ["-I", "bridge.py"], { input, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
  return result.stdout;
}

export async function client(dir: string): Promise<typeof import("../src/daemon-checkout.ts")> {
  return (await import(
    dir + "/engine/src/daemon-checkout.ts"
  )) as typeof import("../src/daemon-checkout.ts");
}

export function mutation(ledger: string): string {
  return JSON.stringify({
    jsonrpc: "2.0",
    id: 2,
    method: "mutate",
    params: {
      command: "log",
      argv: [
        "--ledger",
        ledger,
        "--ref",
        "sample",
        "--complexity",
        "standard",
        "--risk",
        "low",
        "--provider",
        "codex",
        "--model",
        "gpt-6.2-sol",
        "--effort",
        "low",
        "--idempotency-key",
        "test-write",
      ],
    },
  });
}

export function helloMismatch(
  line: string,
  identity: Record<string, string>,
): Record<string, unknown> {
  const request = JSON.parse(line) as Record<string, unknown>;
  const expected = {
    ...identity,
    cwd: process.cwd(),
    assets: process.env.AGENT_ORCHESTRATION_ASSETS,
  };
  const mismatch = Object.entries(expected)
    .filter(([key, value]) => request[key] !== value)
    .map(([key]) => key);
  const python = interpreter()?.id;
  if (python === undefined || request.python !== python) mismatch.push("python");
  const context = request.context;
  if (!validContext(context)) mismatch.push("context");
  else
    for (const key of [
      "LANG",
      "LC_ALL",
      "LC_CTYPE",
      "LD_LIBRARY_PATH",
      "LD_PRELOAD",
      "PYTHONTZPATH",
    ])
      if (context.env[key] !== process.env[key]) mismatch.push(key);
  return {
    mismatch,
    unsafePath: process.env.PATH?.split(":").findIndex(
      (dir) => !dir.startsWith("/") || dir.split("/").includes(".."),
    ),
    nodePython: python ?? "missing",
    nativePython: request.python ?? "missing",
  };
}
