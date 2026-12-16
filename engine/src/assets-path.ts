import { homedir } from "node:os";
import { join, resolve } from "node:path";
import process from "node:process";

export const assets = (): string =>
  resolve(
    process.env.AGENT_ORCHESTRATION_ASSETS ??
      join(homedir(), ".config/agent-orchestration/assets.yaml"),
  );
