// Keep this entry as JavaScript: TypeScript stripping starts before the compile cache.
import { readFileSync } from "node:fs";
import { enableCompileCache } from "node:module";
import { homedir } from "node:os";
import { join } from "node:path";

if (process.env.AO_CMD_GUARD !== "0") {
  enableCompileCache(
    join(process.env.XDG_CACHE_HOME || join(homedir(), ".cache"), "agent-orchestration", "node"),
  );
  const event = JSON.parse(readFileSync(0, "utf8"));
  const command = event?.tool_input?.command;
  if (["Bash", "Monitor"].includes(event?.tool_name) && typeof command === "string") {
    const { guard } = await import("./command.ts");
    const result = guard(command, process.env.AO_GITHUB_POLL === "user-requested");
    if (result !== "allow") {
      console.error(
        result === "process"
          ? "Shared host. Run pgrep -af <pattern>, verify ownership, then kill <literal PID you recorded>. Override with AO_CMD_GUARD=0 in the harness environment."
          : "Shared GitHub quota. Use the harness PR watch or run gh pr checks once when needed. For a user-requested poll, prepend export AO_GITHUB_POLL=user-requested;",
      );
      process.exitCode = 2;
    }
  }
}
