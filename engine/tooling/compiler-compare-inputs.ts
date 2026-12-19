import { createHash } from "node:crypto";
import { cpSync, existsSync, lstatSync, readFileSync, writeFileSync } from "node:fs";
import { join, sep } from "node:path";
import { diff } from "node:util";

const pins = [
  "engine/package.json",
  "engine/pnpm-lock.yaml",
  "engine/pnpm-workspace.yaml",
  "engine/tooling/cross/package.json",
  "engine/tooling/cross/pnpm-lock.yaml",
];
export const cross = "engine/tooling/cross";

const read = (root: string, file: string) => readFileSync(join(root, file), "utf8");
const json = (value: unknown) => JSON.stringify(value, null, 2) + "\n";

export function digest(root: string): Record<string, string> {
  return Object.fromEntries(
    pins.map((file) => [
      file,
      createHash("sha256")
        .update(readFileSync(join(root, file)))
        .digest("hex"),
    ]),
  );
}

export function copySources(root: string, dest: string): void {
  for (const path of ["engine", "skills/agent-orchestration", "tests", "tools", ".nvmrc"]) {
    const source = join(root, path);
    if (!existsSync(source)) continue;
    cpSync(source, join(dest, path), {
      recursive: true,
      filter: (file) => {
        const name = file.split(sep).at(-1);
        if (
          name === undefined ||
          ["node_modules", "__pycache__", ".scriptc", ".venv"].includes(name)
        )
          return false;
        if (lstatSync(file).isSymbolicLink()) throw new Error("Symlink in build inputs: " + file);
        return true;
      },
    });
  }
}

type Manifest = { devDependencies: Record<string, string> };
export function manifest(root: string, file: string): Manifest {
  return JSON.parse(read(root, file)) as Manifest;
}

export function stageCandidate(root: string, baseline: string, version: string): void {
  const engine = "engine/package.json";
  const packs = cross + "/package.json";
  const workspace = "engine/pnpm-workspace.yaml";
  const enginePackage = manifest(root, engine);
  enginePackage.devDependencies.scriptc = version;
  const crossPackage = manifest(root, packs);
  for (const name of Object.keys(crossPackage.devDependencies)) {
    if (name.startsWith("@scriptc/runtime-")) crossPackage.devDependencies[name] = version;
  }
  const policy = read(root, workspace);
  const approved = "  scriptc@" + baseline + ": true";
  if (!policy.split("\n").includes(approved))
    throw new Error("Missing pinned scriptc allowBuilds entry in " + workspace);
  writeFileSync(join(root, engine), json(enginePackage));
  writeFileSync(join(root, packs), json(crossPackage));
  writeFileSync(join(root, workspace), policy.replace(approved, "  scriptc@" + version + ": true"));
}

function hunks(before: string, after: string): string[] {
  const lines = (text: string) => text.match(/[^\n]*\n|[^\n]+$/gu) ?? [];
  const edits = diff(lines(before), lines(after));
  const ranges: { start: number; end: number }[] = [];
  for (const [index, [op]] of edits.entries()) {
    if (op === 0) continue;
    const start = Math.max(0, index - 3);
    const end = Math.min(edits.length, index + 4);
    const previous = ranges.at(-1);
    if (previous && start <= previous.end) previous.end = end;
    else ranges.push({ start, end });
  }
  return ranges.flatMap(({ start, end }) => {
    const prior = edits.slice(0, start);
    const hunk = edits.slice(start, end);
    const range = (ignored: -1 | 1) => {
      const count = hunk.filter(([op]) => op !== ignored).length;
      const offset = prior.filter(([op]) => op !== ignored).length;
      return `${offset + Number(count !== 0)},${count}`;
    };
    const body = hunk.map(([op, line]) => {
      const prefix = op === 1 ? "-" : op === -1 ? "+" : " ";
      return (
        prefix + (line.endsWith("\n") ? line.slice(0, -1) : line + "\n\\ No newline at end of file")
      );
    });
    return [`@@ -${range(-1)} +${range(1)} @@`, ...body];
  });
}

export function proposal(original: string, candidate: string): string {
  return pins
    .map((file) => {
      const edits = hunks(read(original, file), read(candidate, file));
      return edits.length === 0 ? "" : [`--- a/${file}`, `+++ b/${file}`, ...edits, ""].join("\n");
    })
    .join("");
}
