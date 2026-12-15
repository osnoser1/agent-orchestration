import { spawn } from "node:child_process";
import { once } from "node:events";
import { chmodSync, existsSync, lstatSync, unlinkSync } from "node:fs";
import { createServer, type Socket } from "node:net";
import process from "node:process";
import { createInterface } from "node:readline";
import { DatabaseSync } from "node:sqlite";

import { engineVersion, socketPath } from "./daemon-client.ts";
import { assets, bridge, settings } from "./dispatcher.ts";
import { sqliteCode } from "./projection/sqlite.ts";

function worker() {
  const child = spawn("python3", ["-I", bridge, "--serve"], { stdio: ["pipe", "pipe", "inherit"] });
  const lines = createInterface({ input: child.stdout })[Symbol.asyncIterator]();
  child.stdin.on("error", () => child.kill());
  child.on("error", () => child.stdout.destroy());
  return {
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

type Frame = {
  jsonrpc?: unknown;
  id?: unknown;
  method?: unknown;
  engine_version?: unknown;
  cwd?: unknown;
  assets?: unknown;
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

async function serve(socket: Socket, path: string, dispatch: (line: string) => Promise<string>) {
  let first = true;
  let acknowledge = false;
  for await (const line of createInterface({ input: socket, crlfDelay: Infinity })) {
    const request = frame(line);
    const header = { jsonrpc: "2.0", id: request.id ?? null };
    if (
      first &&
      (request.engine_version !== engineVersion ||
        (request.cwd !== undefined && request.cwd !== process.cwd()) ||
        (request.assets !== undefined && request.assets !== assets()))
    ) {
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
        pid: process.pid,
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
    throw new Error("Invalid idle seconds");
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
      if (!lstatSync(path).isSocket()) throw new Error("Expected a socket");
      unlinkSync(path);
    }
    await listen(path, idle);
  } finally {
    lock.close();
  }
  return 0;
}

async function listen(path: string, idle: number) {
  const dispatcher = worker();
  const clients = new Set<Socket>();
  const stop = () => {
    server.close();
    for (const client of clients) client.destroy();
  };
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
    void serve(socket, path, dispatch).catch(() => socket.destroy());
  });
  try {
    server.listen(path);
    await once(server, "listening");
    chmodSync(path, 0o600);
    process.once("SIGTERM", stop);
    process.once("SIGINT", stop);
    console.log("listening", path);
    await once(server, "close");
  } finally {
    clearTimeout(timer);
    process.off("SIGTERM", stop);
    process.off("SIGINT", stop);
    dispatcher.close();
  }
}
