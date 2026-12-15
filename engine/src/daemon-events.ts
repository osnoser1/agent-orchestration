import { randomUUID } from "node:crypto";

import { isRpcResponse, record } from "./contracts.ts";
import { pythonRegex } from "./parity/regex.ts";

type Invalidation = { repo: string | null; kind: string; ref?: string };
type Event = Invalidation & { seq: number; at: string };
type Cursor = {
  since_seq: number;
  epoch?: string;
  repo?: string | null;
  kinds?: string[];
  wait_ms?: number;
};

function valid(value: unknown): value is Cursor {
  if (!record(value)) return false;
  const { since_seq, epoch, repo, kinds, wait_ms } = value;
  return (
    typeof since_seq === "number" &&
    Number.isSafeInteger(since_seq) &&
    since_seq >= 0 &&
    (epoch === undefined || typeof epoch === "string") &&
    (repo === undefined || repo === null || typeof repo === "string") &&
    (kinds === undefined ||
      (Array.isArray(kinds) && kinds.every((item: unknown) => typeof item === "string"))) &&
    (wait_ms === undefined ||
      (typeof wait_ms === "number" && Number.isSafeInteger(wait_ms) && wait_ms >= 0))
  );
}

// As strip_ref_list_credentials does, clean every URL in a ref list. Split each userinfo at
// the last @ in its authority. Event routing never needs a query or fragment, even outside
// forge routes: drop each one up to the whitespace, or the `,` `;` `)` before it, that ends it.
// Splitting on a pattern and joining replaces every match.
const queryOrFragment = pythonRegex(String.raw`[?#]\S*?(?=[),;]*(?:\s|$))`);
const userinfo = pythonRegex(String.raw`//[^/?#\s]*@`);
function publicLabel(value: string) {
  const url = value.trim();
  if (!url.includes("://") && !url.startsWith("//")) return value;
  return url.split(queryOrFragment).join("").split(userinfo).join("//");
}

// Keep only the command and bounded routing labels. Never retain the request or result.
function routing(params: unknown): Invalidation {
  if (!record(params) || typeof params.command !== "string") return { kind: "mutate", repo: null };
  const argv: unknown[] = Array.isArray(params.argv) ? params.argv : [];
  function label(flag: string) {
    let result: string | undefined;
    for (const [i, arg] of argv.entries()) {
      if (arg === "--") break;
      if (typeof arg !== "string") continue;
      const value =
        arg === flag
          ? argv[i + 1]
          : arg.startsWith(flag + "=")
            ? arg.slice(flag.length + 1)
            : undefined;
      if (
        typeof value === "string" &&
        value.length > 0 &&
        value.length <= 256 &&
        !value.startsWith("-")
      )
        result = publicLabel(value);
    }
    return result;
  }
  const ref = label("--ref");
  return {
    kind: params.command,
    repo: label("--repo") ?? null,
    ...(ref === undefined ? {} : { ref }),
  };
}

function expectsReply(item: unknown) {
  return !record(item) || "id" in item || item.jsonrpc !== "2.0" || typeof item.method !== "string";
}

export class EventBus {
  readonly epoch = randomUUID();
  readonly capacity: number;
  private readonly ring: Event[] = [];
  private seq = 0;
  private readonly waiters = new Set<(event?: Event) => void>();
  constructor(capacity: number) {
    if (!Number.isInteger(capacity) || capacity < 1 || capacity > 65536)
      throw new Error(
        "Invalid event capacity; action: set preferences.daemon.event_capacity to an integer from 1 to 65536",
      );
    this.capacity = capacity;
  }

  // The worker replies in input order, omitting notifications. IDs can repeat.
  committed(request: unknown, raw: string): void {
    if (raw === "" || (record(request) && request.method === "query")) return;
    const reply: unknown = JSON.parse(raw);
    const items: unknown[] = Array.isArray(request) ? request.filter(expectsReply) : [request];
    const replies: unknown[] = Array.isArray(reply) ? reply : [reply];
    if (items.length !== replies.length) return;
    for (const [i, item] of items.entries()) {
      const result = replies[i];
      if (
        !record(item) ||
        item.method !== "mutate" ||
        !isRpcResponse(result) ||
        result.id !== item.id ||
        !("result" in result)
      )
        continue;
      this.publish(routing(item.params));
    }
  }

  publish(labels: Invalidation): void {
    const event = { ...labels, seq: ++this.seq, at: new Date().toISOString() };
    this.ring[(event.seq - 1) % this.capacity] = event;
    for (const wake of this.waiters) wake(event);
  }

  close(): void {
    for (const wake of this.waiters) wake();
  }

  async read(
    cursor: Cursor,
    signal?: AbortSignal,
  ): Promise<
    | { epoch: string; events: Event[]; next_seq: number; oldest_seq: number; truncated: boolean }
    | undefined
  > {
    const kinds = cursor.kinds && new Set(cursor.kinds);
    const matches = (event: Event) =>
      (cursor.repo === undefined || cursor.repo === event.repo) &&
      (kinds === undefined || kinds.has(event.kind));
    const snapshot = () => {
      const oldest = Math.max(1, this.seq - this.capacity + 1);
      const reset = cursor.epoch !== undefined && cursor.epoch !== this.epoch;
      const truncated = reset || cursor.since_seq < oldest - 1 || cursor.since_seq > this.seq;
      const events: Event[] = [];
      for (let n = truncated ? oldest : cursor.since_seq + 1; n <= this.seq; n++) {
        const event = this.ring[(n - 1) % this.capacity];
        if (event && matches(event)) events.push(event);
      }
      return { epoch: this.epoch, events, next_seq: this.seq, oldest_seq: oldest, truncated };
    };
    const initial = snapshot();
    const wait = Math.min(cursor.wait_ms ?? 0, 4000);
    if (signal?.aborted === true || !wait || initial.truncated || initial.events.length)
      return initial;
    if (this.waiters.size >= 64) return undefined;
    await new Promise<void>((resolve) => {
      const wake = (event?: Event) => {
        if (event && !matches(event)) return;
        clearTimeout(timer);
        signal?.removeEventListener("abort", cancel);
        this.waiters.delete(wake);
        resolve();
      };
      const cancel = () => wake();
      signal?.addEventListener("abort", cancel, { once: true });
      const timer = setTimeout(wake, wait);
      this.waiters.add(wake);
    });
    return snapshot();
  }

  async reply(params: unknown, budget = Infinity, signal?: AbortSignal): Promise<object> {
    if (!valid(params)) return { error: { code: -32602, message: "Invalid event cursor" } };
    const remaining = Math.max(0, budget - 100);
    const result = await this.read(
      {
        ...params,
        wait_ms: Math.min(params.wait_ms ?? 0, remaining),
      },
      signal,
    );
    return result ? { result } : { error: { code: -32002, message: "Too many event waiters" } };
  }
}
