import { keyed } from "./daemon-rpc.ts";

type Entry = {
  line: string;
  resolve: (reply: string) => void;
  reject: (error: unknown) => void;
};

function groupQueue(
  ms: number,
  send: (line: string) => Promise<string>,
): { submit: (line: string, batch: boolean) => Promise<string>; flush: () => void } {
  let pending: Entry[] = [];
  let timer: NodeJS.Timeout | undefined;
  function flush() {
    clearTimeout(timer);
    const group = pending;
    pending = [];
    for (const [index, entry] of group.entries()) {
      const prefix = index === 0 ? String(group.length) + "\t" : "";
      void send(prefix + entry.line).then(entry.resolve, entry.reject);
    }
  }
  function submit(line: string, batch: boolean) {
    if (!batch || ms === 0) {
      if (pending.length) flush();
      return send("1\t" + line);
    }
    return new Promise<string>((resolve, reject) => {
      pending.push({ line, resolve, reject });
      if (pending.length === 1) timer = setTimeout(flush, ms);
      if (pending.length === 128) flush();
    });
  }
  return { submit, flush };
}

/** Durability off keeps the direct worker protocol: no queue, timer or group frame. */
export function grouped(
  config: { delay: number; durable: boolean },
  send: (line: string) => Promise<string>,
): { dispatch: (line: string, request: unknown) => Promise<string>; flush: () => void } {
  if (!config.durable) return { dispatch: send, flush: () => undefined };
  const queue = groupQueue(config.delay, send);
  return { dispatch: (line, request) => queue.submit(line, keyed(request)), flush: queue.flush };
}
