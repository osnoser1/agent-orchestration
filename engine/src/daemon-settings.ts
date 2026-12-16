import { spawnSync } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { readFileSync, renameSync, statSync, unlinkSync, writeFileSync } from "node:fs";

import { assets } from "./assets-path.ts";
import { record } from "./contracts.ts";
import { socketPath } from "./daemon-path.ts";
import { bridge } from "./dispatcher.ts";

type Settings = {
  enabled: boolean;
  idle: number;
  capacity: number;
  delay: number;
  durable: boolean;
  port?: number;
};

function portSetting(value: unknown) {
  if (value === undefined || value === null) return {};
  return { port: typeof value === "number" ? value : -1 };
}

function cacheKey(input: string) {
  const { dev, ino, size, mtimeNs, ctimeNs } = statSync(assets(), { bigint: true });
  // Bind the snapshot to the bytes read even if the path changed before stat.
  return [
    "groups-v1",
    dev,
    ino,
    size,
    mtimeNs,
    ctimeNs,
    createHash("sha256").update(input).digest("hex"),
  ].join(":");
}

function cached(key: string): Settings | undefined {
  try {
    const data: unknown = JSON.parse(readFileSync(socketPath() + ".settings", "utf8"));
    if (
      record(data) &&
      data.key === key &&
      typeof data.enabled === "boolean" &&
      typeof data.delay === "number" &&
      Number.isInteger(data.delay) &&
      data.delay >= 0 &&
      data.delay <= 25 &&
      typeof data.durable === "boolean" &&
      typeof data.capacity === "number" &&
      typeof data.idle === "number"
    )
      return {
        enabled: data.enabled,
        capacity: data.capacity,
        delay: data.delay,
        durable: data.durable,
        idle: data.idle,
        ...portSetting(data.port),
      };
  } catch {
    // A missing or unusable cache is a cold start.
  }
  return undefined;
}

function remember(key: string, value: Settings) {
  try {
    const path = socketPath() + ".settings";
    const temp = path + "." + randomUUID();
    writeFileSync(temp, JSON.stringify({ key, ...value }), { mode: 0o600, flag: "wx" });
    try {
      renameSync(temp, path);
    } catch {
      unlinkSync(temp);
    }
  } catch {
    // Cache writes are optional on read-only runtime directories.
  }
}

export function parsedSettings(input: string): Settings {
  const key = cacheKey(input);
  const hit = cached(key);
  if (hit) return hit;
  const { stdout } = spawnSync("python3", ["-I", "-B", bridge, "--settings"], {
    input,
    encoding: "utf8",
  });
  const parsed: unknown = JSON.parse(stdout);
  if (!Array.isArray(parsed)) throw new Error("Invalid daemon settings");
  const mode: unknown = parsed[0];
  const idle: unknown = parsed[1];
  const value = {
    enabled: mode === "auto" || mode === "on",
    ...portSetting(parsed[2]),
    delay: typeof parsed[4] === "number" ? parsed[4] : -1,
    durable: parsed[5] === "on",
    capacity: typeof parsed[3] === "number" ? parsed[3] : -1,
    idle: typeof idle === "number" ? idle : Number.NaN,
  };
  if (parsed[5] !== "on" && parsed[5] !== "off")
    throw new Error("Invalid durability; action: set preferences.daemon.durability to off or on");
  if (!Number.isInteger(value.delay) || value.delay < 0 || value.delay > 25)
    throw new Error(
      "Invalid delay; action: set preferences.daemon.group_commit_ms to an integer from 0 to 25",
    );
  remember(key, value);
  return value;
}
