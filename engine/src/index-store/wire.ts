import { isUtf8 } from "node:buffer";
import { readSync, writeSync } from "node:fs";

import { pythonRegex } from "../parity/regex.ts";
import { isEntry, type Entry } from "../projection/fold.ts";
import { frames, assemble } from "../projection/frames.ts";
import { canonical, type FileStamp } from "./cursor.ts";

export class Disconnected extends Error {}
let pending = Buffer.alloc(0);
function line() {
  while (!pending.includes(10)) {
    const buffer = Buffer.alloc(16384);
    const length = readSync(0, buffer, 0, buffer.length, null);
    if (!length) throw new Disconnected();
    if (pending.length >= 16384) throw new Error("Invalid input");
    pending = Buffer.concat([pending, buffer.subarray(0, length)]);
  }
  const end = pending.indexOf(10);
  const value = pending.subarray(0, end).toString();
  pending = pending.subarray(end + 1);
  return value;
}
export function fields(value: unknown, names: string): value is Entry {
  const keys = names.split(" ");
  return (
    isEntry(value) &&
    Object.keys(value).length === keys.length &&
    keys.every((k) => Object.hasOwn(value, k))
  );
}
const suffix = pythonRegex(
  "^(?:\\.order|(?:\\.usage\\.jsonl)?(?:\\.(?:archive|rollup)-[0-9]{16})?)\\Z",
);
function file(value: unknown): value is FileStamp {
  return (
    fields(value, "suffix dev ino size stamp") &&
    typeof value.suffix === "string" &&
    suffix.test(value.suffix) &&
    typeof value.dev === "string" &&
    typeof value.ino === "string" &&
    Number.isSafeInteger(value.size) &&
    typeof value.stamp === "string"
  );
}
export function manifest(value: unknown): FileStamp[] {
  if (
    !Array.isArray(value) ||
    !value.every(file) ||
    new Set(value.map((f) => f.suffix)).size !== value.length
  )
    throw new Error("Invalid manifest");
  return canonical(value);
}
export function channel(id: string): Channel {
  let turn = 0;
  function send(value: unknown) {
    const bytes = Buffer.from(JSON.stringify(value));
    if (bytes.length > 12000000) throw new Error("Response too large");
    for (const part of frames(id + "-" + turn++, bytes)) {
      const b = Buffer.from(part + "\n");
      let start = 0;
      while (start < b.length) start += writeSync(1, b, start, b.length - start);
    }
  }
  function receive() {
    const parts = [line()];
    const first: unknown = JSON.parse(String(parts[0]));
    if (!isEntry(first) || typeof first.count !== "number" || first.count > 1000)
      throw new Error("Invalid count");
    while (parts.length < first.count) parts.push(line());
    if (pending.length) throw new Error("Unexpected frame");
    const bytes = assemble(id + "-" + turn++, parts);
    if (!isUtf8(bytes)) throw new Error("Invalid UTF-8");
    const message: unknown = JSON.parse(bytes.toString());
    if (!isEntry(message)) throw new Error("Expected request");
    return message;
  }
  function expect(op: string, names = "") {
    const msg = receive();
    if (!fields(msg, "op" + names) || msg.op !== op) throw new Error("Unexpected request");
    return msg;
  }
  return { receive, send, expect };
}
export type Channel = {
  receive: () => Entry;
  send: (value: unknown) => void;
  expect: (op: string, names?: string) => Entry;
};
