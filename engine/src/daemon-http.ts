import { Buffer } from "node:buffer";
import { createHash, randomBytes, timingSafeEqual } from "node:crypto";
import { once } from "node:events";
import { readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import process from "node:process";

import {
  deadlineMs,
  singleLine,
  validReply,
  engineRoot,
  engineVersion,
} from "./daemon-checkout.ts";
import { maxRequest, oversizeReply } from "./daemon-frames.ts";

type Handle = (
  line: string,
  context: string,
  skew: boolean,
  request: undefined,
  signal: AbortSignal,
  budget: number,
) => Promise<string>;

function authorized(req: IncomingMessage, expected: Buffer): boolean {
  const fields = req.headersDistinct;
  const host = fields.host?.[0];
  const port = req.socket.localPort;
  if (fields.host?.length !== 1 || (host !== "127.0.0.1:" + port && host !== "localhost:" + port))
    return false;
  if (fields.origin && (fields.origin.length !== 1 || fields.origin[0] !== "http://" + host))
    return false;
  if (fields.authorization?.length !== 1) return false;
  const supplied = Buffer.from(fields.authorization[0] ?? "");
  return supplied.length === expected.length && timingSafeEqual(supplied, expected);
}

async function body(req: IncomingMessage): Promise<Buffer | undefined> {
  const chunks: Buffer[] = [];
  let bytes = 0;
  for await (const chunk of req.iterator({ destroyOnReturn: false })) {
    if (!Buffer.isBuffer(chunk)) throw new Error("Expected binary stream");
    bytes += chunk.length;
    if (bytes > maxRequest) return undefined;
    chunks.push(chunk);
  }
  return Buffer.concat(chunks, bytes);
}

async function answer(
  req: IncomingMessage,
  res: ServerResponse,
  expected: Buffer,
  current: () => boolean,
  respond: Handle,
) {
  const deadline = performance.now() + deadlineMs;
  res.setHeader("Connection", "close");
  if (req.method !== "POST" || req.url !== "/mcp" || !authorized(req, expected)) {
    res.writeHead(403).end();
    return;
  }
  const bytes = await body(req);
  if (bytes === undefined) {
    res.writeHead(413, { "Content-Type": "application/json" }).end(oversizeReply);
    return;
  }
  if (res.destroyed || !current()) return;
  const versions = req.headersDistinct["x-orch-client-version"];
  const skew = versions?.length !== 1 || versions[0] !== engineVersion;
  let raw: string;
  try {
    raw = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes);
    JSON.parse(raw);
  } catch {
    res
      .writeHead(400, { "Content-Type": "application/json" })
      .end('{"jsonrpc":"2.0","id":null,"error":{"code":-32700,"message":"Parse error"}}\n');
    return;
  }
  const closed = new AbortController();
  res.once("close", () => closed.abort());
  const reply = await respond(
    singleLine(raw),
    "null",
    skew,
    undefined,
    closed.signal,
    deadline - performance.now(),
  );
  if (!skew && !validReply(raw, reply)) throw new Error("Invalid dispatcher reply");
  if (reply === "") res.writeHead(202).end();
  else res.writeHead(200, { "Content-Type": "application/json" }).end(reply + "\n");
}

export async function startHttp(
  port: number,
  path: string,
  runtime: string,
  signal: AbortSignal,
  current: () => boolean,
  respond: Handle,
): Promise<void> {
  const token = randomBytes(32).toString("hex");
  const expected = Buffer.from("Bearer " + token);
  const server = createServer(
    { headersTimeout: deadlineMs, requestTimeout: deadlineMs, connectionsCheckingInterval: 250 },
    (req, res) => {
      const deadline = setTimeout(() => res.destroy(), deadlineMs);
      res.once("close", () => clearTimeout(deadline));
      void answer(req, res, expected, current, respond).catch(() => {
        if (!res.destroyed) res.writeHead(502).end();
      });
    },
  );
  server.setTimeout(deadlineMs);
  server.listen(port, "127.0.0.1");
  try {
    await once(server, "listening");
    if (signal.aborted) return;
    const address = server.address();
    if (address === null || typeof address === "string") throw new Error("Missing HTTP address");
    const schema = readFileSync(engineRoot + "/contracts/wire-v1.json");
    const data = {
      pid: process.pid,
      engine_version: engineVersion,
      skill_version: engineVersion,
      schema_hash: createHash("sha256").update(schema).digest("hex"),
      uds_path: path,
      http_url: "http://127.0.0.1:" + address.port + "/mcp",
      token,
      started_at: new Date().toISOString(),
    };
    const temp = runtime + ".tmp";
    try {
      writeFileSync(temp, JSON.stringify(data) + "\n", { mode: 0o600, flag: "wx" });
      renameSync(temp, runtime);
    } finally {
      rmSync(temp, { force: true });
    }
    signal.addEventListener(
      "abort",
      () => {
        server.close();
        setImmediate(() => server.closeAllConnections());
        rmSync(runtime, { force: true });
      },
      { once: true },
    );
  } catch (error) {
    server.close();
    server.closeAllConnections();
    throw error;
  } finally {
    if (signal.aborted) server.close();
  }
}
