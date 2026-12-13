import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

interface RuntimeManifest {
  devEngines: {
    runtime: { name: string; version: string; onFail: string };
  };
  engines: { node: string };
}

export function checkRuntimePin(
  pin: string,
  manifest: RuntimeManifest,
  runningVersion: string,
  workspace: string,
): void {
  const major = /^([1-9]\d*)\.\d+\.\d+$/u.exec(pin)?.[1];
  assert.ok(major !== undefined && major !== "", ".nvmrc must contain an exact Node version");
  assert.deepEqual(
    manifest.devEngines.runtime,
    { name: "node", version: pin, onFail: "download" },
    "package.json devEngines.runtime must download the Node version in .nvmrc",
  );
  assert.equal(
    manifest.engines.node,
    `>=${pin} <${Number(major) + 1}`,
    "package.json engines.node must start at .nvmrc and end before the next major",
  );
  const allowBuilds = /^allowBuilds:\s*\n((?:[ \t]+[^\n]*\n?)*)/mu.exec(workspace)?.[1] ?? "";
  const runtimeKeys = [...allowBuilds.matchAll(/^[ \t]+node@runtime:([^:\s]+):\s*true\s*$/gmu)].map(
    (match) => match[1],
  );
  assert.deepEqual(
    runtimeKeys,
    [pin],
    "pnpm-workspace.yaml allowBuilds must allow the pinned Node runtime",
  );
  assert.equal(runningVersion, pin, "Run pnpm check:runtime with the workspace's pinned Node");
}

if (import.meta.main) {
  const pin = readFileSync(new URL("../../.nvmrc", import.meta.url), "utf8").trim();
  const manifest = JSON.parse(
    readFileSync(new URL("../package.json", import.meta.url), "utf8"),
  ) as RuntimeManifest;

  const workspace = readFileSync(new URL("../pnpm-workspace.yaml", import.meta.url), "utf8");
  checkRuntimePin(pin, manifest, process.versions.node, workspace);
  console.log(`Node ${pin} matches the workspace pin`);
}
