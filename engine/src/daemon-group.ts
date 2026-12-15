type Entry = {
  line: string;
  resolve: (reply: string) => void;
  reject: (error: unknown) => void;
};

export function groupQueue(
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
