import process from "node:process";
import { parseArgs } from "node:util";

import { main } from "./main.ts";

async function nodeMain(): Promise<number | undefined> {
  if (process.platform === "win32") return main();
  if (process.argv[2] === "daemon") {
    if (process.env.AO_NO_DAEMON === "1") return 0;
    try {
      const { daemon } = await import("./daemon.ts");
      const { values } = parseArgs({
        args: process.argv.slice(3),
        options: {
          foreground: { type: "boolean" },
          "idle-seconds": { type: "string" },
          "http-port": { type: "string" },
        },
      });
      if (values.foreground !== true)
        throw new Error(
          "action: background mode arrives with automatic spawn; run daemon --foreground",
        );
      return await daemon(values["idle-seconds"], values["http-port"]);
    } catch (error) {
      const message = String(error instanceof Error ? error.message : error)
        .replaceAll("\r", " ")
        .replaceAll("\n", " ");
      console.error(
        message.includes("action:")
          ? message
          : message +
              "; action: retry daemon --foreground with a writable private XDG_RUNTIME_DIR and python3 on PATH",
      );
      return 1;
    }
  }
  if (
    process.argv.length === 3 &&
    process.argv[2] === "--rpc" &&
    process.env.AO_NO_DAEMON !== "1"
  ) {
    const { rpcDispatch } = await import("./daemon-rpc.ts");
    return rpcDispatch();
  }
  return main();
}

process.exitCode = await nodeMain();
