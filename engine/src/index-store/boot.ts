import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";

import { pythonRegex } from "../parity/regex.ts";

const uuid = pythonRegex(
  "^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\\Z",
);
const time = pythonRegex("^\\{ sec = ([1-9][0-9]{0,10}), usec = ([0-9]{1,6}) \\}");
export type Boot = { kind: string; value: string };
function read(name: string) {
  try {
    return (
      name === "linux"
        ? readFileSync("/proc/sys/kernel/random/boot_id", "utf8")
        : execFileSync("/usr/sbin/sysctl", ["-n", name], { encoding: "utf8", timeout: 1000 })
    ).trim();
  } catch {
    return "";
  }
}
export function boot(platform: string = process.platform, lookup = read): Boot | null {
  if (platform !== "linux" && platform !== "darwin") return null;
  const kind = platform === "linux" ? "linux" : "kern.bootsessionuuid";
  const value = lookup(kind);
  if (uuid.test(value)) return { kind, value };
  if (platform === "linux") return null;
  const match = time.exec(lookup("kern.boottime"));
  return match
    ? { kind: "kern.boottime", value: match[1] + "." + String(match[2]).padStart(6, "0") }
    : null;
}
