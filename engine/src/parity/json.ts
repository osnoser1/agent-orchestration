export type Json =
  | null
  | boolean
  | string
  | number
  | bigint
  | readonly Json[]
  | ReadonlyMap<string, Json>
  | {
      readonly [key: string]: Json;
    };

type Options = {
  ensureAscii?: boolean;
  separators?: readonly [item: string, key: string];
};

function quote(value: string, ascii: boolean): string {
  const encoded = JSON.stringify(value);
  if (!ascii) return encoded;
  let escaped = "";
  for (let index = 0; index < encoded.length; index++) {
    const unit = encoded.charCodeAt(index);
    escaped += unit >= 0x7f ? "\\u" + unit.toString(16).padStart(4, "0") : encoded.charAt(index);
  }
  return escaped;
}

function encodeNumber(value: number): string {
  if (!Number.isFinite(value)) throw new RangeError("JSON requires finite numbers");
  if (Object.is(value, -0)) return "-0.0";
  if (Number.isInteger(value)) {
    if (!Number.isSafeInteger(value)) throw new RangeError("Use bigint for large JSON integers");
    return String(value);
  }
  if (Math.abs(value) >= 0.0001) return String(value);
  const [mantissa, exponent] = value.toExponential().split("e-");
  return `${mantissa}e-${exponent?.padStart(2, "0")}`;
}

// Use a Map when insertion order must include integer-like object keys.
export function pythonJson(
  value: Json,
  { ensureAscii = true, separators = [", ", ": "] }: Options = {},
): string {
  const [items, keys] = separators;
  function encode(node: Json): string {
    if (node === null || typeof node === "boolean" || typeof node === "bigint") return String(node);
    if (typeof node === "number") return encodeNumber(node);
    if (typeof node === "string") return quote(node, ensureAscii);
    if (Array.isArray(node)) return "[" + node.map(encode).join(items) + "]";
    const entries: Iterable<readonly [string, Json]> =
      node instanceof Map ? node : Object.entries(node);
    return (
      "{" +
      Array.from(entries, ([key, entry]) => quote(key, ensureAscii) + keys + encode(entry)).join(
        items,
      ) +
      "}"
    );
  }
  return encode(value);
}
