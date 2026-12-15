import { Buffer } from "node:buffer";
import { existsSync, lstatSync, mkdirSync } from "node:fs";
import { homedir } from "node:os";
import { join, resolve } from "node:path";
import process from "node:process";

export const assets = (): string =>
  resolve(
    process.env.AGENT_ORCHESTRATION_ASSETS ??
      join(homedir(), ".config/agent-orchestration/assets.yaml"),
  );

export function socketPath(): string {
  const uid = process.getuid?.();
  if (uid === undefined) throw new Error("Unix user required");
  const runtime = process.env.XDG_RUNTIME_DIR;
  const dir = runtime !== undefined && runtime !== "" ? join(runtime, "ao") : `/tmp/ao-${uid}`;
  const path = join(dir, "d.sock");
  if (Buffer.byteLength(path) > 96)
    throw new Error(
      "Daemon socket path exceeds 96 bytes; action: set XDG_RUNTIME_DIR to a shorter private directory",
    );
  if (!existsSync(dir)) {
    try {
      mkdirSync(dir, { mode: 0o700 });
    } catch (error) {
      if (!existsSync(dir)) throw error;
    }
  }
  const stat = lstatSync(dir);
  if (!stat.isDirectory() || stat.uid !== uid)
    throw new Error(
      `Unsafe daemon directory ${dir}; action: set XDG_RUNTIME_DIR to a private directory with a user-owned 0700 ao subdirectory`,
    );
  if ((stat.mode & 0o777) !== 0o700)
    throw new Error(`Unsafe daemon directory ${dir}; action: chmod 700 ${dir}`);
  return path;
}
