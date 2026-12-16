import { Buffer } from "node:buffer";
import {
  accessSync,
  constants,
  existsSync,
  lstatSync,
  mkdirSync,
  realpathSync,
  statSync,
} from "node:fs";
import { join, resolve } from "node:path";
import process from "node:process";
// Keep the path as found: a virtual environment links the binary but loads its own packages.
export function interpreter(): { path: string; id: string } | undefined {
  const search = process.env.PATH;
  if (search === undefined) return undefined;
  for (const dir of search.split(":")) {
    if (!dir.startsWith("/") || dir.split("/").includes("..")) {
      if (process.platform !== "darwin") return undefined;
      // Let the kernel follow symlinks before "..". Only a missing candidate is safe to skip.
      try {
        const candidate = dir === "" ? "python3" : dir + "/python3";
        if (lstatSync(candidate, { throwIfNoEntry: false }) === undefined) continue;
      } catch {
        return undefined;
      }
      return undefined;
    }
    const path = resolve(dir, "python3");
    try {
      accessSync(path, constants.X_OK);
      const stat = statSync(path, { bigint: true });
      if (!stat.isFile()) continue;
      return {
        path,
        id: JSON.stringify([
          path,
          realpathSync(path),
          `${stat.dev}:${stat.ino}:${stat.size}:${stat.mtimeNs}`,
        ]),
      };
    } catch {
      // Keep searching, as execvp does.
    }
  }
  return undefined;
}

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
