import { once } from "node:events";
import { chmodSync, existsSync, lstatSync, readdirSync, unlinkSync, watch } from "node:fs";
import { createServer, type Socket } from "node:net";
import process from "node:process";
import { DatabaseSync } from "node:sqlite";

import {
  contextDigest,
  directoryId,
  scriptsId,
  scriptsRoot,
  engineId,
  engineRoot,
  engineVersion,
  socketPath,
} from "./daemon-client.ts";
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
  scripts_id?: unknown;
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
    request.scripts_id === scriptsId &&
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
  currentEngine: () => boolean,
  timer: NodeJS.Timeout,
  dispatch: (line: string) => Promise<string>,
) {
  let first = true;
  let acknowledge = false;
  for await (const line of frames(socket, maxRequest)) {
    const request = frame(line);
    const header = { jsonrpc: "2.0", id: request.id ?? null };
    if (first || request.method === "daemon.hello") {
      if (!currentEngine()) return;
      if (!matchesCaller(request, worker.context)) {
        socket.end(
          JSON.stringify({ ...header, error: { code: -32001, message: "VERSION_SKEW" } }) + "\n",
        );
        return;
      }
    }
    timer.refresh();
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
        scripts_id: scriptsId,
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
    if (sqliteCode(error) === 5) {
      console.error(
        "daemon already running; action: use the existing daemon or stop it before restarting",
      );
      return 0;
    }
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

function changedDuringStartup(path: string): string | undefined {
  const stat = lstatSync(path);
  if (stat.ctimeMs >= performance.timeOrigin) return path;
  if (!stat.isDirectory()) return undefined;
  for (const name of readdirSync(path)) {
    if (name === "__pycache__") continue;
    const changed = changedDuringStartup(path + "/" + name);
    if (changed !== undefined) return changed;
  }
  return undefined;
}

function watchFailure(path: string, error: unknown) {
  const reason =
    error instanceof Error && "code" in error && error.code === "ENOSPC"
      ? "Source watch limit reached; action: raise fs.inotify.max_user_watches or set preferences.daemon.mode to off"
      : `${JSON.stringify(String(error))}; action: restart daemon --foreground`;
  return new Error(`${JSON.stringify(path)}: ${reason}`, { cause: error });
}

function watchSources(signal: AbortSignal, stop: () => void) {
  const paths = [engineRoot + "/src", scriptsRoot, engineRoot + "/bridge.py"];
  function changed(path: string) {
    if (signal.aborted) return;
    console.error(`Source changed at ${JSON.stringify(path)}; action: restart daemon --foreground`);
    stop();
  }
  for (const path of paths) {
    try {
      watch(path, { recursive: !path.endsWith("/bridge.py"), signal }, (_, file) => {
        if (file === null || !file.split("/").includes("__pycache__"))
          changed(file === null || path.endsWith("/bridge.py") ? path : path + "/" + file);
      }).on("error", (error) => {
        if (signal.aborted) return;
        console.error(watchFailure(path, error).message);
        stop();
      });
    } catch (error) {
      throw watchFailure(path, error);
    }
  }
  for (const path of paths) {
    const source = changedDuringStartup(path);
    if (source !== undefined) {
      changed(source);
      break;
    }
  }
}

async function listen(path: string, idle: number) {
  const clients = new Set<Socket>();
  const server = createServer();
  const sources = new AbortController();
  const stop = () => {
    sources.abort();
    if (!server.listening) return;
    server.close();
    for (const client of clients) client.destroy();
  };
  process.on("SIGTERM", stop);
  process.on("SIGINT", stop);
  try {
    watchSources(sources.signal, stop);
    const dispatcher = workerProcess(stop, contextDigest(path));
    try {
      await runServer(server, path, idle, dispatcher, clients, stop, sources.signal);
    } finally {
      dispatcher.close();
      if (dispatcher.alive()) await once(dispatcher.child, "exit");
    }
  } finally {
    stop();
    process.off("SIGTERM", stop);
    process.off("SIGINT", stop);
  }
}

async function runServer(
  server: ReturnType<typeof createServer>,
  path: string,
  idle: number,
  dispatcher: ReturnType<typeof workerProcess>,
  clients: Set<Socket>,
  stop: () => void,
  signal: AbortSignal,
) {
  let pending = 0;
  const timer = setTimeout(() => {
    if (pending === 0) stop();
  }, idle * 1000);
  async function dispatch(line: string) {
    pending++;
    try {
      return await dispatcher.dispatch(line);
    } finally {
      if (--pending === 0) timer.refresh();
    }
  }
  function currentEngine() {
    try {
      if (directoryId(engineRoot) === engineId) return true;
    } catch {
      // A missing checkout is stale too.
    }
    stop();
    return false;
  }
  server.on("connection", (socket) => {
    clients.add(socket);
    socket.once("close", () => clients.delete(socket));

    void serve(socket, path, dispatcher, currentEngine, timer, dispatch).catch((error: unknown) => {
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
  try {
    await once(dispatcher.child, "spawn");
    server.listen(path);
    await once(server, "listening");
    chmodSync(path, 0o600);
    console.log("listening", path);
    const closed = once(server, "close");
    if (signal.aborted) stop();
    await closed;
  } finally {
    stop();
    clearTimeout(timer);
  }
}
