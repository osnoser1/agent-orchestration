import { constants } from "node:os";

export function exitStatus(code: number | null, signal: string | number | null): number {
  if (signal === null) return code ?? 1;
  const numbers: Readonly<Record<string, number>> = constants.signals;
  const number = typeof signal === "number" ? signal : numbers[signal];
  return typeof number === "number" && number > 0 ? 128 + number : 1;
}
