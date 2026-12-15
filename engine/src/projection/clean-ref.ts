import { basename } from "node:path";

import { pythonRegex } from "../parity/regex.ts";

const whitespace = pythonRegex("^\\s\\Z");
const pathPrefix = pythonRegex("^(?:[/~\\\\]|\\.\\.?/|[A-Za-z]:)");
const disallowed = pythonRegex("[^A-Za-z0-9._#:-]+");

function stripSpace(ref: string) {
  let start = 0;
  for (const char of ref) {
    if (!whitespace.test(char)) break;
    start += char.length;
  }
  let end = ref.length;
  while (end > start) {
    const last = ref.charCodeAt(end - 1);
    const previous = end - (last >= 0xdc00 && last <= 0xdfff ? 2 : 1);
    if (!whitespace.test(ref.slice(previous, end))) break;
    end = previous;
  }
  return ref.slice(start, end);
}

function pathLabel(label: string) {
  let end = label.length;
  while (end > 0 && (label.charCodeAt(end - 1) === 47 || label.charCodeAt(end - 1) === 92)) end--;
  return basename(label.slice(0, end));
}

export function cleanRef(ref: string | null): string | null {
  if (ref === null) return null;
  const label = stripSpace(ref);
  if (!label) return null;
  const key = (pathPrefix.test(label) ? pathLabel(label) : label).split(disallowed).join("-");
  let start = 0;
  let end = key.length;
  while (start < end && key.charCodeAt(start) === 45) start++;
  while (end > start && key.charCodeAt(end - 1) === 45) end--;
  return key.slice(start, Math.min(end, start + 64)) || "item";
}
