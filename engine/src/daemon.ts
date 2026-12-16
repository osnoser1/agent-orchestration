import { once } from "node:events";
import { chmodSync, existsSync, lstatSync, readdirSync, unlinkSync, watch } from "node:fs";
import { createServer, type Socket } from "node:net";
import process from "node:process";
import { DatabaseSync } from "node:sqlite";

import {
  deadlineMs,
  directoryId,
  socketPath,
  runtimePath,
  scriptsId,
  scriptsRoot,
  engineId,
  engineRoot,
  engineVersion,
} from "./daemon-checkout.ts";
import { frames, FrameOverflow, maxRequest, oversizeReply, validContext } from "./daemon-frames.ts";
import { assets, settings } from "./daemon-rpc.ts";
import { workerProcess } from "./daemon-worker.ts";
import { sqliteCode } from "./projection/sqlite.ts";

type EventBus = import("./daemon-events.ts").EventBus;
type Frame = {
  jsonrpc?: unknown;
  id?: unknown;
  params?: unknown;
  method?: unknown;
  engine_version?: unknown;
  engine_id?: unknown;
  scripts_id?: unknown;
  engine_root?: unknown;
  cwd?: unknown;
  assets?: unknown;
  python?: unknown;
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

// Python and the loader read these only at startup.
const startupOnly = ["LANG", "LC_ALL", "LC_CTYPE", "LD_LIBRARY_PATH", "LD_PRELOAD", "PYTHONTZPATH"];
function sameStartup(context: unknown): boolean {
  return validContext(context) && startupOnly.every((key) => context.env[key] === process.env[key]);
}

function matchesCaller(request: Frame, python: string | undefined): boolean {
  return (
    request.engine_version === engineVersion &&
    request.engine_id === engineId &&
    request.scripts_id === scriptsId &&
    request.engine_root === engineRoot &&
    (request.context === undefined ||
      (request.cwd !== undefined &&
        request.assets !== undefined &&
        python !== undefined &&
        request.python === python &&
        sameStartup(request.context))) &&
    (request.cwd === undefined || request.cwd === process.cwd()) &&
    (request.assets === undefined || request.assets === assets())
  );
}

function controlFrame(request: Frame) {
  return (
    request.jsonrpc === "2.0" &&
    (request.method === "daemon.hello" || request.method === "daemon.health")
  );
}

type Respond = (
  line: string,
  context: string,
  skew?: boolean,
  request?: Frame,
  signal?: AbortSignal,
  budget?: number,
) => Promise<string>;
function responder(
  path: string,
  worker: ReturnType<typeof workerProcess>,
  timer: NodeJS.Timeout,
  events: EventBus,
  dispatch: (line: string, batch: unknown) => Promise<string>,
): Respond {
  return async (line, context, skew = false, request = frame(line), signal, budget) => {
    const header = { jsonrpc: "2.0", id: request.id ?? null };
    if (skew)
      return JSON.stringify({ ...header, error: { code: -32001, message: "VERSION_SKEW" } });
    if (request.jsonrpc === "2.0" && request.method === "daemon.events") {
      return "id" in request
        ? JSON.stringify({
            ...header,
            ...(await events.reply(request.params, budget ?? deadlineMs, signal)),
          })
        : "";
    }
    timer.refresh();
    if (controlFrame(request)) {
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
      return "id" in request ? JSON.stringify({ ...header, result }) : "";
    }
    const reply = await dispatch(context + "\t" + line, request);
    events.committed(request, reply);
    return reply;
  };
}

async function serve(
  socket: Socket,
  python: string | undefined,
  currentEngine: () => boolean,
  respond: Respond,
) {
  let context: string | undefined;
  let acknowledge = false;
  const closed = new AbortController();
  socket.once("close", () => closed.abort());
  for await (const line of frames(socket, maxRequest)) {
    const request = frame(line);
    if (context === undefined || request.method === "daemon.hello") {
      if (!currentEngine()) return;
      if (!matchesCaller(request, python)) {
        socket.end((await respond(line, "null", true, request)) + "\n");
        return;
      }
      context = JSON.stringify(request.context ?? null);
    }
    const control = controlFrame(request);
    if (control) acknowledge = request.cwd !== undefined;
    const reply = await respond(line, context, false, request, closed.signal);
    if (reply || (acknowledge && !control)) socket.write(reply + "\n");
  }
}

export async function daemon(seconds?: string, httpPort?: string): Promise<number> {
  const config = await settings(true);
  const idle = Number(seconds ?? config.idle);
  const port = httpPort === undefined ? config.port : Number(httpPort);
  if (
    port !== undefined &&
    (!Number.isInteger(port) ||
      port < 0 ||
      port > 65535 ||
      (httpPort !== undefined && String(port) !== httpPort))
  )
    throw new Error(
      "Invalid HTTP port; action: set --http-port or preferences.daemon.http_port to an integer from 0 to 65535",
    );
  if (!Number.isSafeInteger(idle) || idle <= 0 || idle > 2147483)
    throw new Error(
      "Invalid idle seconds; action: set --idle-seconds or preferences.daemon.idle_exit_seconds to an integer from 1 to 2147483",
    );
  const { EventBus } = await import("./daemon-events.ts");
  const events = new EventBus(config.capacity);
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
    const runtime = runtimePath(path);
    // Only the socket lock holder may retire a crashed instance's discovery file.
    for (const file of [runtime, runtime + ".tmp"])
      if (lstatSync(file, { throwIfNoEntry: false })) unlinkSync(file);
    return await listen(path, idle, runtime, events, config, port);
  } finally {
    lock.close();
  }
}

function changedDuringStartup(path: string): string | undefined {
  const stat = lstatSync(path);
  if (stat.ctimeMs >= performance.timeOrigin) {
    // mkdir can timestamp the parent later than the child. Still scan every source below.
    const cache =
      path === scriptsRoot && stat.isDirectory()
        ? lstatSync(path + "/__pycache__", { throwIfNoEntry: false })
        : undefined;
    if (cache?.isDirectory() !== true || cache.birthtimeMs < performance.timeOrigin) return path;
  }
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

async function listen(
  path: string,
  idle: number,
  runtime: string,
  events: EventBus,
  config: { delay: number; durable: boolean },
  port?: number,
): Promise<number> {
  const clients = new Set<Socket>();
  const server = createServer();
  const sources = new AbortController();
  const stop = () => {
    events.close();
    sources.abort();
    if (!server.listening) return;
    server.close();
    setImmediate(() => {
      for (const client of clients) client.destroy();
    });
  };
  let status = 0;
  // Node can throw synchronously while adding a recursive watch inside its callback.
  function uncaught(error: NodeJS.ErrnoException) {
    const watching = error.syscall === "watch";
    if (watching && sources.signal.aborted) return;
    if (!watching || error.code !== "ENOSPC") {
      status = 1;
      process.exitCode = 1;
    }
    console.error(
      watching
        ? watchFailure(error.path ?? engineRoot, error).message
        : `Daemon failed: ${JSON.stringify(String(error))}; action: restart daemon --foreground`,
    );
    stop();
  }
  process.on("uncaughtException", uncaught);
  process.on("SIGHUP", stop);
  process.on("SIGTERM", stop);
  process.on("SIGINT", stop);
  try {
    watchSources(sources.signal, stop);
    const dispatcher = workerProcess(stop, config);
    try {
      await runServer(
        server,
        path,
        idle,
        dispatcher,
        clients,
        stop,
        sources.signal,
        runtime,
        events,
        port,
      );
    } finally {
      dispatcher.close();
      if (dispatcher.alive()) await once(dispatcher.child, "exit");
    }
  } finally {
    stop();
    process.off("uncaughtException", uncaught);
    process.off("SIGHUP", stop);
    process.off("SIGTERM", stop);
    process.off("SIGINT", stop);
  }
  return status;
}

async function runServer(
  server: ReturnType<typeof createServer>,
  path: string,
  idle: number,
  dispatcher: ReturnType<typeof workerProcess>,
  clients: Set<Socket>,
  stop: () => void,
  signal: AbortSignal,
  runtime: string,
  events: EventBus,
  port?: number,
) {
  let pending = 0;
  const timer = setTimeout(() => {
    if (pending === 0) stop();
  }, idle * 1000);
  async function dispatch(line: string, batch: unknown) {
    pending++;
    try {
      return await dispatcher.dispatch(line, batch);
    } finally {
      if (--pending === 0) timer.refresh();
    }
  }
  function currentEngine() {
    try {
      if (directoryId(engineRoot) === engineId && directoryId(scriptsRoot) === scriptsId)
        return true;
    } catch {
      // A missing checkout is stale too.
    }
    stop();
    return false;
  }
  const respond = responder(path, dispatcher, timer, events, dispatch);
  server.on("connection", (socket) => {
    clients.add(socket);
    socket.once("close", () => clients.delete(socket));

    void serve(socket, dispatcher.python, currentEngine, respond).catch((error: unknown) => {
      if (error instanceof FrameOverflow) {
        socket.end(oversizeReply);
      } else socket.destroy();
    });
  });
  try {
    await once(dispatcher.child, "spawn");
    server.listen(path);
    await once(server, "listening");
    chmodSync(path, 0o600);
    const closed = once(server, "close");
    if (port !== undefined) {
      const { startHttp } = await import("./daemon-http.ts");
      if (!signal.aborted) await startHttp(port, path, runtime, signal, currentEngine, respond);
    }
    console.log("listening", path);
    if (signal.aborted) stop();
    await closed;
  } finally {
    stop();
    clearTimeout(timer);
  }
}
