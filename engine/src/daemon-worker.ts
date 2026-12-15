import { spawn } from "node:child_process";

import { frames } from "./daemon-frames.ts";
import { groupQueue } from "./daemon-group.ts";
import { interpreter } from "./daemon-path.ts";
import { keyed } from "./daemon-rpc.ts";
import { bridge } from "./dispatcher.ts";

export function workerProcess(
  stop: () => void,
  config: { delay: number; durable: boolean },
): Worker {
  const python = interpreter();
  const child = spawn(
    python?.path ?? "python3",
    ["-I", bridge, "--serve", ...(config.durable ? ["--durable"] : [])],
    {
      stdio: ["pipe", "pipe", "inherit"],
    },
  );
  const lines = frames(child.stdout);
  child.stdin.on("error", () => child.kill());
  child.once("exit", stop);
  child.once("error", stop);
  const queue = groupQueue(config.delay, async (line) => {
    child.stdin.write(line + "\n");
    const reply = await lines.next();
    if (reply.done === true) throw new Error("Dispatcher stopped");
    return reply.value;
  });
  return {
    child,
    python: python?.id,
    alive() {
      return child.pid !== undefined && child.exitCode === null && child.signalCode === null;
    },
    dispatch: (line, request) => queue.submit(line, keyed(request)),
    close() {
      queue.flush();
      child.stdin.end();
    },
  };
}
type Worker = {
  child: import("node:child_process").ChildProcess;
  python: string | undefined;
  alive: () => boolean;
  dispatch: (line: string, batch: unknown) => Promise<string>;
  close: () => void;
};
