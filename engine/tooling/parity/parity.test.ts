import assert from "node:assert/strict";
import test from "node:test";

import fc from "fast-check";

import fixtures from "../../contracts/parity.json" with { type: "json" };
import { pythonRegex } from "../../src/parity/regex.ts";
import { parseTimestamp } from "./date.ts";
import { pythonJson } from "./json.ts";
import type { Json } from "./json.ts";
import { formatFixed, roundHalfEven } from "./numeric.ts";
import { shellQuote, shellSplit } from "./shell.ts";

void test("regex agrees with Python on named captures, Unicode, PEM anchors and globs", () => {
  for (const { pattern, samples } of fixtures.regex) {
    const compiled = pythonRegex(pattern);
    assert.equal(compiled.unicode, true);
    for (const [text, expected] of samples) {
      assert.equal(compiled.test(String(text)), expected, pattern);
    }
  }
  assert.throws(
    () => pythonRegex(String.raw`(?P<quote>["'])?\w+(?(quote)(?P=quote))`),
    SyntaxError,
  );
  assert.throws(() => pythonRegex(String.raw`\q`), SyntaxError);
  assert.equal(pythonRegex(String.raw`\Afirst`, "m").test("second\nfirst"), false);
  assert.equal(pythonRegex("^first", "m").test("second\nfirst"), true);
  fc.assert(
    fc.property(fc.string(), (suffix) => {
      const anchored = pythonRegex(String.raw`\A\w+\Z`);
      assert.equal(anchored.test("Éclair_" + suffix + "\n"), false);
    }),
  );
});

void test("shell quoting and splitting agree with shlex and round-trip arbitrary argv", () => {
  for (const [input, expected] of fixtures.quote) assert.equal(shellQuote(String(input)), expected);
  for (const [input, expected] of fixtures.split)
    assert.deepEqual(shellSplit(String(input)), expected);
  assert.throws(() => shellSplit("'open"), SyntaxError);
  assert.throws(() => shellSplit("trailing\\"), SyntaxError);
  const argument = fc.string({ unit: "binary" });
  fc.assert(
    fc.property(fc.array(argument), (argv) => {
      assert.deepEqual(shellSplit(argv.map(shellQuote).join(" ")), argv);
    }),
  );
});

void test("JSON agrees with Python separators, ASCII escaping and insertion order", () => {
  const data = new Map<string, Json>();
  for (const [key, value] of fixtures.json.inputs) {
    assert.equal(typeof key, "string");
    assert.ok(value !== undefined);
    data.set(String(key), key === "big" ? BigInt(String(value)) : value);
  }
  assert.equal(pythonJson(data), fixtures.json.ascii);
  assert.equal(
    pythonJson(data, { ensureAscii: false, separators: [",", ":"] }),
    fixtures.json.utf8,
  );
  fc.assert(
    fc.property(fc.string({ unit: "binary" }), (text) => {
      const encoded = pythonJson(text);
      assert.ok(encoded.split("").every((char) => char.charCodeAt(0) < 127));
      assert.equal(JSON.parse(encoded), text);
    }),
  );
});

void test("dates agree with Python for leap days, the date-only deadline and UTC offsets", () => {
  for (const [text, offset, expected] of fixtures.date) {
    const parsed = parseTimestamp(String(text), Number(offset));
    assert.equal(parsed === null ? null : String(parsed), expected, String(text));
  }
  fc.assert(
    fc.property(fc.integer({ min: -2_000_000_000, max: 2_000_000_000 }), (seconds) => {
      const iso = new Date(seconds * 1000).toISOString();
      assert.equal(parseTimestamp(iso, 330), BigInt(seconds) * 1_000_000n);
      assert.equal(
        parseTimestamp(iso.replace("Z", "+05:30"), 0),
        BigInt(seconds - 19_800) * 1_000_000n,
      );
    }),
  );
});

void test("fixed precision and half-even rounding agree with Python", () => {
  for (const [input, digits, rounded, fixed] of fixtures.numeric) {
    assert.equal(roundHalfEven(Number(input), Number(digits)), Number(rounded), String(input));
    if (fixed !== null) assert.equal(formatFixed(Number(input), Number(digits)), fixed);
  }
  fc.assert(
    fc.property(fc.nat(1_000_000), (whole) => {
      const even = whole + (whole % 2);
      assert.equal(roundHalfEven(whole + 0.5), even);
      assert.equal(roundHalfEven(-whole - 0.5), -even);
      assert.equal(formatFixed(whole + 0.5, 0), String(even));
    }),
  );
});
