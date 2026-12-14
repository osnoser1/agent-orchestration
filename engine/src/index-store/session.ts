import { join } from "node:path";

import { pythonRegex } from "../parity/regex.ts";
import { sqliteCode } from "../projection/sqlite.ts";
import { boot, type Boot } from "./boot.ts";
import { candidates } from "./candidates.ts";
import { Rebuild, revision } from "./cursor.ts";
import {
  SnapshotChanged,
  build,
  database,
  needsBuild,
  update,
  type Session,
} from "./generation.ts";
import { deadline, locked, streams, busy } from "./locks.ts";
import { Disconnected, channel, fields, manifest, type Channel } from "./wire.ts";

function prepare(s: Session, io: Channel, request: ReturnType<Channel["receive"]>) {
  const files = manifest(request.files);
  return streams(s.ledger, s.limit, () =>
    database(s, false, (db) => {
      const stats = update(db, s, files);
      const result = candidates(db, s.ledger, files, request.query);
      io.send({
        op: "candidates",
        generation: s.generation,
        revision: revision(files),
        scanned: stats.rows,
        bytes: stats.bytes,
        total: stats.total,
        ...result,
      });
      const next = io.receive();
      if (fields(next, "op") && next.op === "cancel") return;
      if (!fields(next, "op files") || next.op !== "finish") throw new Error("Expected finish");
      update(db, s, manifest(next.files), "finish");
    }),
  );
}
function publish(s: Session, io: Channel) {
  locked(
    s.ledger + ".rebuild.lock.sqlite",
    s.limit,
    () => {
      io.send({ op: "elected" });
      const files = manifest(io.expect("snapshot", " files").files);
      build(s, files);
      io.send({ op: "lock" });
      const final = manifest(io.expect("validate", " files").files);
      streams(s.ledger, s.limit, () => {
        database(s, false, (db) => update(db, s, final, "validate"));
        io.send({ op: "ready", boot: s.boot, generation: s.generation });
        io.expect("published");
      });
    },
    true,
  );
}
const name = pythonRegex("^[0-9a-f]{32}\\Z");
function settings(input: unknown) {
  if (
    !fields(input, "timeout min max") ||
    typeof input.timeout !== "number" ||
    typeof input.min !== "number" ||
    typeof input.max !== "number"
  )
    throw new Error("Invalid settings");
  return deadline({ timeout: input.timeout, min: input.min, max: input.max });
}
function report(io: Channel, error: unknown) {
  if (error instanceof Disconnected) return;
  io.send({
    op: error instanceof SnapshotChanged ? "retry" : needsBuild(error) ? "rebuild" : "scan",
    busy: busy(error),
    code: sqliteCode(error) ?? 0,
    reason: String(error).slice(0, 180),
  });
}
export function run(
  identity: Boot | null = boot(),
  hook?: (name: string, io: Channel) => void,
): void {
  const [ledger, dir, id] = process.argv.slice(2);
  if (ledger === undefined || dir === undefined || id === undefined || !name.test(id))
    throw new Error("Invalid session");
  const io = channel(id);
  try {
    const msg = io.receive();
    if (!identity) throw new Error("Boot identity unavailable");
    const building = msg.op === "build";
    if (
      !fields(
        msg,
        building ? "op generation settings" : "op generation settings boot files query",
      ) ||
      typeof msg.generation !== "string" ||
      !name.test(msg.generation)
    )
      throw new Error("Invalid request");
    const limit = settings(msg.settings);
    const generation = msg.generation;
    const s = {
      ledger,
      path: join(dir, generation + ".sqlite"),
      generation,
      limit,
      boot: identity,
      phase: (key: string) => hook?.(key, io),
    };
    if (building) publish(s, io);
    else {
      if (msg.op !== "prepare") throw new Error("Expected prepare");
      if (
        !fields(msg.boot, "kind value") ||
        msg.boot.kind !== identity.kind ||
        msg.boot.value !== identity.value
      )
        throw new Rebuild();
      prepare(s, io, msg);
    }
    io.send({ op: "done" });
  } catch (error) {
    report(io, error);
  }
}
