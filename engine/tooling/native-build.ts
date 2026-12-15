import { Buffer } from "node:buffer";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import {
  chmodSync,
  copyFileSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  rmSync,
  statSync,
} from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import process from "node:process";

const targets = {
  "linux-x64-gnu": "x86_64-linux-gnu.2.34",
  "linux-x64-musl": "x86_64-linux-musl",
  "linux-arm64-gnu": "aarch64-linux-gnu.2.34",
  "linux-arm64-musl": "aarch64-linux-musl",
  "darwin-arm64": "aarch64-macos",
  "darwin-x64": "x86_64-macos",
};

type Target = keyof typeof targets;
type Diagnostic = {
  severity: string;
  code: string;
  message: string;
  file?: string;
  line?: number;
  column?: number;
  hint?: string;
};

function isTarget(value: string): value is Target {
  return Object.hasOwn(targets, value);
}

function hostTarget(): Target {
  const libc = process.report.getReport() as { header: { glibcVersionRuntime?: string } };
  const abi =
    process.platform === "linux"
      ? (libc.header.glibcVersionRuntime ?? "") !== ""
        ? "-gnu"
        : "-musl"
      : "";
  const host = `${process.platform}-${process.arch}${abi}`;
  if (!isTarget(host)) throw new Error(`Unsupported native build host: ${host}`);
  return host;
}

function inputDigest(): string {
  const files = readdirSync("src", { recursive: true, withFileTypes: true })
    .filter((entry) => entry.isFile())
    .map((entry) => join(entry.parentPath, entry.name))
    .concat(
      "package.json",
      "pnpm-lock.yaml",
      "pnpm-workspace.yaml",
      "tsconfig.json",
      "tooling/cross/pnpm-lock.yaml",
    );
  const hash = createHash("sha256");
  for (const file of files.sort()) {
    hash
      .update(file)
      .update("\0")
      .update(createHash("sha256").update(readFileSync(file)).digest());
  }
  return hash.digest("hex");
}

function verifyHeader(path: string, target: Target): void {
  const data = readFileSync(path);
  const arm = target.includes("arm64");
  let valid: boolean;
  if (target.startsWith("darwin")) {
    valid =
      data.readUInt32LE(0) === 0xfeedfacf &&
      data.readUInt32LE(4) === (arm ? 0x0100000c : 0x01000007) &&
      data.readUInt32LE(12) === 2; // MH_EXECUTE
  } else {
    valid =
      data.subarray(0, 7).equals(Buffer.from([0x7f, 0x45, 0x4c, 0x46, 2, 1, 1])) &&
      [2, 3].includes(data.readUInt16LE(16)) &&
      data.readUInt16LE(18) === (arm ? 183 : 62);
    if (valid) {
      let interpreter = "";
      const table = Number(data.readBigUInt64LE(32));
      const stride = data.readUInt16LE(54);
      const entries = data.readUInt16LE(56);
      for (let index = 0; index < entries; index++) {
        const header = table + index * stride;
        if (data.readUInt32LE(header) !== 3) continue; // PT_INTERP
        const start = Number(data.readBigUInt64LE(header + 8));
        const size = Number(data.readBigUInt64LE(header + 32));
        interpreter = data.toString("ascii", start, start + size - 1);
        break;
      }
      const gnuLoader = arm ? "/lib/ld-linux-aarch64.so.1" : "/lib64/ld-linux-x86-64.so.2";
      const muslLoader = arm ? "/lib/ld-musl-aarch64.so.1" : "/lib/ld-musl-x86_64.so.1";
      valid = target.endsWith("-gnu")
        ? interpreter === gnuLoader
        : interpreter === "" || interpreter === muslLoader;
    }
  }
  if (!valid) throw new Error(`${path}: executable header does not match ${target}`);
}

function compile(command: "coverage" | "build", args: string[], env: NodeJS.ProcessEnv): void {
  const result = spawnSync(
    "scriptc",
    [command, "src/native.ts", "--node-islands", "off", "--print", "diagnostics", ...args],
    { encoding: "utf8", env, maxBuffer: 16 * 1024 * 1024 },
  );
  if (result.error) throw result.error;
  if (result.stderr) process.stderr.write(result.stderr);
  let report: {
    schema: string;
    schemaVersion: number;
    command: string;
    success: boolean;
    diagnostics: Diagnostic[];
  };
  try {
    report = JSON.parse(result.stdout) as typeof report;
    if (
      report.schema !== "scriptc-diagnostics" ||
      report.schemaVersion !== 1 ||
      report.command !== command ||
      typeof report.success !== "boolean" ||
      !Array.isArray(report.diagnostics)
    )
      throw new Error("Unexpected diagnostics schema");
  } catch (error) {
    throw new Error(
      `scriptc ${command} returned invalid diagnostics (exit ${result.status}): ${result.stdout}`,
      { cause: error },
    );
  }
  const errors = report.diagnostics.filter((diagnostic) => diagnostic.severity === "error");
  if (result.status !== 0 || !report.success || errors.length > 0) {
    for (const diagnostic of errors.length ? errors : report.diagnostics) {
      const label =
        (diagnostic.file ?? "") !== ""
          ? `${diagnostic.file}:${diagnostic.line}:${diagnostic.column}`
          : "src/native.ts";
      console.error(`${label}: ${diagnostic.code}: ${diagnostic.message}`);
      if ((diagnostic.hint ?? "") !== "") console.error(diagnostic.hint);
    }
    throw new Error(
      `scriptc ${command} failed (exit ${result.status}, ${errors.length} error diagnostic(s))`,
    );
  }
  console.log(`scriptc ${command}: 0 error diagnostics`);
}

function main(): void {
  if (process.platform === "win32") {
    throw new Error("Windows is not supported; supported platforms are Linux and macOS");
  }
  const [requested, output, extra] = process.argv.slice(2);
  if (extra !== undefined || (requested === undefined) !== (output === undefined)) {
    throw new Error("Usage: pnpm check:native or pnpm build:native <native|target> <output>");
  }
  const host = hostTarget();
  const target = requested === undefined || requested === "native" ? host : requested;
  if (!isTarget(target)) {
    throw new Error(
      `Unsupported native target ${target}; choose from ${Object.keys(targets).join(", ")}`,
    );
  }
  const state = mkdtempSync(join(tmpdir(), "ao-scriptc-"));
  try {
    const env: NodeJS.ProcessEnv = {
      ...process.env,
      SCRIPTC_CHECKER_SERVER: "0",
      SCRIPTC_CODEGEN_SERVER: "0",
      SCRIPTC_STATE_DIR: join(state, "state"),
      SCRIPTC_CACHE_DIR: join(state, "cache"),
      SCRIPTC_CACHE_MAX_MB: "64",
      ZIG_LOCAL_CACHE_DIR: join(state, "zig"),
    };
    delete env.SCRIPTC_TARGET;
    delete env.SCRIPTC_RUNTIME_PACK;
    env.ZIG_GLOBAL_CACHE_DIR ??= join(state, "zig-global");
    const before = inputDigest();
    compile("coverage", ["--fail-on", "divergences"], env);
    if (output !== undefined) {
      if (target !== host) {
        const require = createRequire(new URL("./cross/package.json", import.meta.url));
        const pack = dirname(require.resolve(`@scriptc/runtime-${target}/runtime-pack.json`));
        Object.assign(env, { SCRIPTC_TARGET: targets[target], SCRIPTC_RUNTIME_PACK: pack });
      }
      const binary = join(state, "orch");
      compile("build", ["--strip", "--no-keep-llvm", "-o", binary], env);
      verifyHeader(binary, target);
      if (inputDigest() !== before)
        throw new Error("Native build inputs changed; rerun the build.");
      copyFileSync(binary, resolve(output));
      chmodSync(resolve(output), 0o755);
      console.log(`${target}: ${statSync(binary).size} bytes`);
    } else if (inputDigest() !== before) {
      throw new Error("Native coverage inputs changed; rerun the check.");
    }
  } finally {
    rmSync(state, { force: true, recursive: true });
  }
}

try {
  main();
} catch (error) {
  console.error(error instanceof Error ? error.message : error);
  process.exitCode = 1;
}
