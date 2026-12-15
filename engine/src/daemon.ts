import { once } from "node:events";
import { chmodSync, existsSync, lstatSync, readdirSync, unlinkSync, watch } from "node:fs";
import { createServer, type Socket } from "node:net";
import process from "node:process";
import { DatabaseSync } from "node:sqlite";

import { contextDigest, engineId, engineRoot, engineVersion, socketPath } from "./daemon-client.ts";
import { frames, FrameOverflow, maxRequest } from "./daemon-frames.ts";
import { assets, settings } from "./daemon-rpc.ts";
import { workerProcess } from "./daemon-worker.ts";
import { sqliteCode } from "./projection/sqlite.ts";

type Frame = {
  jsonrpc?: unknown;
  id?: unknown;
  method?: unknown;
  engine_version?: unknown;
  engine_id?: unknown;
  engine_root?: unknown;
  cwd?: unknown;
  assets?: unknown;
  context?: unknown;
};
function frame(line: string): Frame {
  try {
    const value: unknown = JSON.parse(line);
    if (value !== null && typeof value === "object") return value;
  } catch {
    /* The dispatcher reports parse errors. */
  }
  return {};
}

function matchesCaller(request: Frame, context: string): boolean {
  return (
    request.engine_version === engineVersion &&
    request.engine_id === engineId &&
    request.engine_root === engineRoot &&
    (request.context === undefined || request.context === context) &&
    (request.cwd === undefined || request.cwd === process.cwd()) &&
    (request.assets === undefined || request.assets === assets())
  );
}

async function serve(
  socket: Socket,
  path: string,
  worker: ReturnType<typeof workerProcess>,
  dispatch: (line: string) => Promise<string>,
) {
  let first = true;
  let acknowledge = false;
  for await (const line of frames(socket, maxRequest)) {
    const request = frame(line);
    const header = { jsonrpc: "2.0", id: request.id ?? null };
    if (first && !matchesCaller(request, worker.context)) {
      socket.end(
        JSON.stringify({ ...header, error: { code: -32001, message: "VERSION_SKEW" } }) + "\n",
      );
      return;
    }
    first = false;
    if (
      request.jsonrpc === "2.0" &&
      (request.method === "daemon.hello" || request.method === "daemon.health")
    ) {
      acknowledge = request.cwd !== undefined;
      const counter = path + ".fallbacks";
      const result = {
        engine_version: engineVersion,
        engine_id: engineId,
        engine_root: engineRoot,
        pid: process.pid,
        worker_pid: worker.child.pid,
        worker_alive: worker.alive(),
        fallbacks:
          request.method === "daemon.health"
            ? existsSync(counter)
              ? lstatSync(counter).size
              : 0
            : undefined,
      };
      if ("id" in request) socket.write(JSON.stringify({ ...header, result }) + "\n");
    } else {
      const reply = await dispatch(line);
      if (reply || acknowledge) socket.write(reply + "\n");
    }
  }
}

export async function daemon(seconds?: string): Promise<number> {
  const idle = Number(seconds ?? settings(true).idle);
  if (!Number.isSafeInteger(idle) || idle <= 0 || idle > 2147483)
    throw new Error(
      "Invalid idle seconds; action: set --idle-seconds or preferences.daemon.idle_exit_seconds to an integer from 1 to 2147483",
    );
  const path = socketPath();
  const lock = new DatabaseSync(path + ".lock.sqlite");
  try {
    lock.exec("BEGIN IMMEDIATE");
  } catch (error) {
    lock.close();
    if (sqliteCode(error) === 5) return 0;
    throw error;
  }
  try {
    if (existsSync(path)) {
      if (!lstatSync(path).isSocket())
        throw new Error(`Expected a socket; action: move the non-socket file at ${path} and retry`);
      unlinkSync(path);
    }
    await listen(path, idle);
  } finally {
    lock.close();
  }
  return 0;
}

function changedDuringStartup(path: string): boolean {
  const stat = lstatSync(path);
  if (stat.mtimeMs >= performance.timeOrigin) return true;
  return (
    stat.isDirectory() &&
    readdirSync(path).some(
      (name) => name !== "__pycache__" && changedDuringStartup(path + "/" + name),
    )
  );
}

function watchFailure(error: unknown) {
  if (error instanceof Error && "code" in error && error.code === "ENOSPC")
    return new Error(
      "Source watch limit reached; action: raise fs.inotify.max_user_watches or set preferences.daemon.mode to off",
      { cause: error },
    );
  return error;
}

function watchSources(signal: AbortSignal, stop: () => void) {
  const paths = [
    engineRoot + "/src",
    engineRoot + "/../skills/agent-orchestration/scripts",
    engineRoot + "/bridge.py",
  ];
  try {
    for (const path of paths) {
      watch(path, { recursive: !path.endsWith("/bridge.py"), signal }, (_, file) => {
        if (file === null || !file.split("/").includes("__pycache__")) stop();
      }).on("error", (error) => {
        stop();
        console.error(String(watchFailure(error)));
      });
    }
  } catch (error) {
    throw watchFailure(error);
  }
  if (paths.some(changedDuringStartup)) stop();
}

async function listen(path: string, idle: number) {
  const clients = new Set<Socket>();
  const state = { stopRequested: false };
  const stop = () => {
    state.stopRequested = true;
    if (!server.listening) return;
    server.close();
    for (const client of clients) client.destroy();
  };
  const dispatcher = workerProcess(stop, contextDigest(path));
  let pending = 0;
  const timer = setTimeout(() => {
    if (pending === 0) stop();
  }, idle * 1000);
  async function dispatch(line: string) {
    pending++;
    timer.refresh();
    try {
      return await dispatcher.dispatch(line);
    } finally {
      if (--pending === 0) timer.refresh();
    }
  }
  const server = createServer((socket) => {
    clients.add(socket);
    socket.once("close", () => clients.delete(socket));
    socket.on("data", () => timer.refresh());
    void serve(socket, path, dispatcher, dispatch).catch((error: unknown) => {
      if (error instanceof FrameOverflow) {
        socket.end(
          JSON.stringify({
            jsonrpc: "2.0",
            id: null,
            error: { code: -32600, message: "Request exceeds 1 MiB" },
          }) + "\n",
        );
      } else socket.destroy();
    });
  });
  const sources = new AbortController();
  try {
    watchSources(sources.signal, stop);
    await once(dispatcher.child, "spawn");
    server.listen(path);
    await once(server, "listening");
    chmodSync(path, 0o600);
    process.once("SIGTERM", stop);
    process.once("SIGINT", stop);
    console.log("listening", path);
    const closed = once(server, "close");
    if (state.stopRequested) stop();
    await closed;
  } finally {
    stop();
    sources.abort();
    clearTimeout(timer);
    process.off("SIGTERM", stop);
    process.off("SIGINT", stop);
    dispatcher.close();
  }
}
