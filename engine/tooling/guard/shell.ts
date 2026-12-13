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
  function readPrefix(c: string, index: number): number | undefined {
    let i = index;
    if (!quote && c === "#" && !started) {
      const end = text.indexOf("\n", i);
      i = (end < 0 ? text.length : end) - 1;
      return i;
    }
    if (!quote && text[i - 1] !== "<" && text.startsWith("<<", i)) {
      const match = /^<<-?[ \t]*(\\?)(['"]?)([\w.-]+)\2/u.exec(text.slice(i));
      if (match) {
        delimiter = match[3] ?? "";
        expandBody =
          (match[1] === undefined || match[1] === "") &&
          (match[2] === undefined || match[2] === "");
        i += match[0].length - 1;
        return i;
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
      return i;
    }
    return undefined;
  }
  function readWord(c: string, index: number): number {
    let i = index;
    if (c === "\\" && quote !== "'") {
      const next = text[++i];
      if (next !== undefined && next !== "" && next !== "\n") {
        word += next;
        started = true;
      }
      return i;
    }
    started = true;
    if (c === quote) {
      quote = "";
      return i;
    }
    if (!quote && (c === "'" || c === '"')) {
      quote = c;
      return i;
    }
    if (quote !== "'" && (c === "`" || text.startsWith("$(", i))) {
      const start = i + (c === "`" ? 1 : 2);
      i = endOfExpansion(text, start, c === "`");
      nested.push(text.slice(start, i));
      word += "$()";
      return i;
    }
    word += c;
    return i;
  }
  for (let i = 0; i <= text.length; i++) {
    const c = text[i] ?? "\n";
    const prefix = readPrefix(c, i);
    if (prefix !== undefined) {
      i = prefix;
      continue;
    }
    if (!quote && /[\s;&|()]/u.test(c)) {
      flush();
      if (/[\n;&|()]/u.test(c)) {
        const double = (c === "|" || c === "&") && text[i + 1] === c;
        let body = "";
        if (double) i++;
        if (c === "\n" && delimiter) {
          const heredoc = readHeredoc(text, i, delimiter, expandBody);
          body = heredoc.body;
          i = heredoc.end;
          nested.push(...heredoc.nested);
          delimiter = "";
        }
        if (words.length) yield { words, nested, body, pipe: c === "|" && !double };
        words = [];
        nested = [];
      }
      continue;
    }
    i = readWord(c, i);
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

function readHeredoc(
  text: string,
  initialPosition: number,
  delimiter: string,
  expandBody: boolean,
) {
  let position = initialPosition;
  const start = position + 1;
  let end = position;
  let body = "";
  const nested: string[] = [];
  do {
    end = text.indexOf("\n", position + 1);
    if (end < 0) end = text.length;
    if (text.slice(position + 1, end).trimStart() === delimiter) {
      body = text.slice(start, position + 1);
      if (expandBody) nested.push(...bodyExpansions(body));
      position = end;
      break;
    }
    position = end;
  } while (end < text.length);
  return { body, end: position, nested };
}

function bodyExpansions(body: string) {
  const nested: string[] = [];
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
  return nested;
}
