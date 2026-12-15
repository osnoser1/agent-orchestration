import { Buffer } from "node:buffer";
import { createHash } from "node:crypto";
import {
  closeSync,
  constants,
  fstatSync,
  fsyncSync,
  linkSync,
  lstatSync,
  mkdirSync,
  mkdtempSync,
  openSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { dirname, join } from "node:path";

import { pythonRegex } from "./parity/regex.ts";

export type Pointer = { path: string; mode: string; sha256: string };
const digestPattern = pythonRegex(String.raw`^[a-f0-9]{64}\Z`);

function sha(bytes: Buffer): string {
  return createHash("sha256").update(bytes).digest("hex");
}

function privateDirectory(path: string): void {
  const info = lstatSync(path);
  if (!info.isDirectory() || (info.mode & 0o777) !== 0o700) {
    throw new Error("receipt directory must have mode 0700");
  }
}

export function readReport(directory: string, pointer: Pointer): Buffer {
  privateDirectory(directory);
  if (
    pointer.mode !== "0600" ||
    !digestPattern.test(pointer.sha256) ||
    pointer.path !== join(directory, pointer.sha256)
  ) {
    throw new Error("invalid report pointer");
  }
  const fd = openSync(
    pointer.path,
    constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK,
  );
  try {
    const info = fstatSync(fd);
    if (!info.isFile() || (info.mode & 0o777) !== 0o600) throw new Error("invalid report mode");
    const bytes = readFileSync(fd);
    if (sha(bytes) !== pointer.sha256) throw new Error("report hash mismatch");
    return bytes;
  } finally {
    closeSync(fd);
  }
}

function writePrivate(path: string, bytes: Buffer): void {
  const fd = openSync(path, "wx", 0o600);
  try {
    writeFileSync(fd, bytes);
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
}

function syncDirectory(path: string): void {
  const fd = openSync(path, constants.O_RDONLY | constants.O_DIRECTORY);
  try {
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
}

export function storeReport(directory: string, bytes: Buffer): Pointer {
  mkdirSync(dirname(directory), { recursive: true, mode: 0o700 });
  try {
    mkdirSync(directory, { mode: 0o700 });
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code !== "EEXIST") throw err;
  }
  privateDirectory(directory);
  syncDirectory(dirname(directory));
  const sha256 = sha(bytes);
  const pointer: Pointer = { path: join(directory, sha256), mode: "0600", sha256 };
  const staging = mkdtempSync(join(directory, ".report-"));
  const staged = join(staging, "report");
  try {
    writePrivate(staged, bytes);
    try {
      linkSync(staged, pointer.path);
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code !== "EEXIST") throw err;
      readReport(directory, pointer);
    }
    syncDirectory(directory);
    return pointer;
  } finally {
    rmSync(staging, { recursive: true });
  }
}
