import { pythonRegex } from "../../src/parity/regex.ts";

// Extended ISO timestamps used in orchestration state. Keep the exact
// microseconds and require an explicit offset for otherwise-naive inputs.
const iso = pythonRegex(
  String.raw`\A([0-9]{4})-([0-9]{2})-([0-9]{2})(?:[T ]([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:[.,]([0-9]+))?)?(?:Z|([+-])([0-9]{2}):([0-9]{2}))?)?\Z`,
);

function offsetMinutes(
  trimmed: string,
  fallback: number,
  [sign, offsetH, offsetM]: [string | undefined, string | undefined, string | undefined],
): number | null {
  if (sign === undefined || sign === "") return trimmed.endsWith("Z") ? 0 : fallback;
  const hours = Number(offsetH);
  const minutes = Number(offsetM);
  if (hours > 23 || minutes > 59) return null;
  return (hours * 60 + minutes) * (sign === "-" ? -1 : 1);
}

export function parseTimestamp(text: string, defaultOffsetMinutes: number): bigint | null {
  if (!Number.isInteger(defaultOffsetMinutes) || Math.abs(defaultOffsetMinutes) >= 1440) {
    throw new RangeError("Expected a UTC offset in whole minutes, less than 24 hours");
  }
  const trimmed = text.trim();
  const match = iso.exec(trimmed);
  if (!match) return null;
  const [
    ,
    yearText,
    monthText,
    dayText,
    hourText,
    minuteText,
    secondText,
    fractional,
    sign,
    offsetH,
    offsetM,
  ] = match;
  const year = Number(yearText);
  const month = Number(monthText);
  const day = Number(dayText);
  const hour = Number(hourText ?? 23);
  const minute = Number(minuteText ?? 59);
  const second = Number(secondText ?? (hourText !== undefined && hourText !== "" ? 0 : 59));
  if (!year || month < 1 || month > 12 || day < 1 || hour > 23 || minute > 59 || second > 59)
    return null;
  const date = new Date(0);
  date.setUTCFullYear(year, month - 1, day);
  if (date.getUTCMonth() !== month - 1) return null;
  date.setUTCHours(hour, minute, second, 0);
  const offset = offsetMinutes(trimmed, defaultOffsetMinutes, [sign, offsetH, offsetM]);
  if (offset === null) return null;
  const microseconds = (fractional ?? "").slice(0, 6).padEnd(6, "0");
  return BigInt(date.getTime() - offset * 60_000) * 1000n + BigInt(microseconds);
}
