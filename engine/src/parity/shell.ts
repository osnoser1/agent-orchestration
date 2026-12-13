const whitespace = " \t\r\n";
const safe = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_@%+=:,./-";

export function shellQuote(value: string): string {
  if (value && value.split("").every((char) => safe.includes(char))) return value;
  return "'" + value.replaceAll("'", "'\"'\"'") + "'";
}

// Python shlex.split with POSIX mode and comments disabled.
export function shellSplit(value: string): string[] {
  const words: string[] = [];
  let word = "";
  let quote = "";
  let started = false;
  for (let index = 0; index < value.length; index++) {
    const char = value.charAt(index);
    if (!quote && whitespace.includes(char)) {
      if (started) words.push(word);
      started = false;
      word = "";
      continue;
    }
    started = true;
    if (char === quote) quote = "";
    else if (!quote && (char === "'" || char === '"')) quote = char;
    else if (char === "\\" && quote !== "'") {
      const next = value.charAt(++index);
      if (!next) throw new SyntaxError("No escaped character");
      // shlex treats only quote and backslash as escapes inside double quotes.
      if (quote && next !== quote && next !== "\\") word += char;
      word += next;
    } else word += char;
  }
  if (quote) throw new SyntaxError("No closing quotation");
  if (started) words.push(word);
  return words;
}
