export type Command = { words: string[]; nested: string[]; body: string; pipe: boolean };

export function* commands(text: string): Generator<Command> {
  let words: string[] = [],
    nested: string[] = [],
    word = "",
    quote = "",
    delimiter = "";
  let started = false,
    expandBody = false;
  function flush() {
    if (started) words.push(word);
    word = "";
    started = false;
  }
  for (let i = 0; i <= text.length; i++) {
    const c = text[i] ?? "\n";
    if (!quote && c === "#" && !started) {
      const end = text.indexOf("\n", i);
      i = (end < 0 ? text.length : end) - 1;
      continue;
    }
    if (!quote && text[i - 1] !== "<" && text.startsWith("<<", i)) {
      const match = /^<<-?[ \t]*(\\?)(['"]?)([\w.-]+)\2/u.exec(text.slice(i));
      if (match) {
        delimiter = match[3] ?? "";
        expandBody = !match[1] && !match[2];
        i += match[0].length - 1;
        continue;
      }
    }
    if (!quote && c === ">") {
      if (/^\d+$/u.test(word)) {
        word = "";
        started = false;
      }
      flush();
      const redirection = /^>>?(?:&\d+)?/u.exec(text.slice(i));
      i += (redirection?.[0].length ?? 1) - 1;
      continue;
    }
    if (!quote && /[\s;&|()]/u.test(c)) {
      flush();
      if (/[\n;&|()]/u.test(c)) {
        const double = (c === "|" || c === "&") && text[i + 1] === c;
        let body = "";
        if (double) i++;
        if (c === "\n" && delimiter) {
          const start = i + 1;
          let end = i;
          do {
            end = text.indexOf("\n", i + 1);
            if (end < 0) end = text.length;
            const line = text.slice(i + 1, end).trimStart();
            if (line === delimiter) {
              body = text.slice(start, i + 1);
              if (expandBody) {
                for (let j = 0; j < body.length; j++) {
                  if (body[j] === "\\") {
                    j++;
                    continue;
                  }
                  const tick = body[j] === "`";
                  if (tick || body.startsWith("$(", j)) {
                    const inner = j + (tick ? 1 : 2);
                    j = endOfExpansion(body, inner, tick);
                    nested.push(body.slice(inner, j));
                  }
                }
              }
              i = end;
              break;
            }
            i = end;
          } while (end < text.length);
          delimiter = "";
        }
        if (words.length) yield { words, nested, body, pipe: c === "|" && !double };
        words = [];
        nested = [];
      }
      continue;
    }
    if (c === "\\" && quote !== "'") {
      const next = text[++i];
      if (next && next !== "\n") {
        word += next;
        started = true;
      }
      continue;
    }
    started = true;
    if (c === quote) {
      quote = "";
      continue;
    }
    if (!quote && (c === "'" || c === '"')) {
      quote = c;
      continue;
    }
    if (quote !== "'" && (c === "`" || text.startsWith("$(", i))) {
      const start = i + (c === "`" ? 1 : 2);
      i = endOfExpansion(text, start, c === "`");
      nested.push(text.slice(start, i));
      word += "$()";
      continue;
    }
    word += c;
  }
}

function endOfExpansion(text: string, start: number, tick: boolean) {
  let depth = 1,
    quote = "";
  for (let i = start; i < text.length; i++) {
    const c = text[i];
    if (c === "\\" && quote !== "'") {
      i++;
      continue;
    }
    if (tick) {
      if (c === "`") return i;
      continue;
    }
    if (c === quote) {
      quote = "";
      continue;
    }
    if (quote) continue;
    if (c === "'" || c === '"') quote = c;
    if (c === "(") depth++;
    if (c === ")" && --depth === 0) return i;
  }
  return text.length;
}
