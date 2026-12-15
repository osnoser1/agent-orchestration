import { spawn } from "node:child_process";

import { frames } from "./daemon-frames.ts";
import { interpreter } from "./daemon-path.ts";
import { bridge } from "./dispatcher.ts";

export function workerProcess(stop: () => void): Worker {
  const python = interpreter();
  const child = spawn(python?.path ?? "python3", ["-I", bridge, "--serve"], {
    stdio: ["pipe", "pipe", "inherit"],
  });
  const lines = frames(child.stdout);
  child.stdin.on("error", () => child.kill());
  child.once("exit", stop);
  child.once("error", stop);
  return {
    child,
    python: python?.id,
    alive() {
      return child.pid !== undefined && child.exitCode === null && child.signalCode === null;
    },
    async dispatch(this: void, line: string) {
      child.stdin.write(line + "\n");
      const reply = await lines.next();
      if (reply.done === true) throw new Error("Dispatcher stopped");
      return reply.value;
    },
    close() {
      child.stdin.end();
    },
  };
}
type Worker = {
  child: import("node:child_process").ChildProcess;
  python: string | undefined;
  alive: () => boolean;
  dispatch: (line: string) => Promise<string>;
  close: () => void;
};
