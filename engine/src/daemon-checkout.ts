import type { Socket } from "node:net";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { checkoutIdentity, remote as send } from "./daemon-client.ts";

const identity = checkoutIdentity(fileURLToPath(new URL("../", import.meta.url)));
export const engineRoot = identity.engine_root;
export const engineId = identity.engine_id;
export const scriptsRoot = join(engineRoot, "../skills/agent-orchestration/scripts");
export const scriptsId = identity.scripts_id;
export const engineVersion = identity.engine_version;

export {
  deadlineMs,
  directoryId,
  runtimePath,
  singleLine,
  socketPath,
  validReply,
} from "./daemon-client.ts";

export function remote(
  raw: string,
  connect?: (path: string) => Socket,
  timeout?: number,
): Promise<string | undefined> {
  return send(raw, identity, connect, timeout);
}
