// Quantize the exact IEEE-754 value, rather than a decimal approximation.
// Python agrees with binary rounding on cases such as 2.675 -> 2.67.
function quantize(value: number, digits: number): bigint {
  const bytes = new DataView(new ArrayBuffer(8));
  bytes.setFloat64(0, Math.abs(value));
  const bits = bytes.getBigUint64(0);
  const exponent = Number(bits >> 52n);
  const fraction = bits & ((1n << 52n) - 1n);
  const mantissa = exponent ? (1n << 52n) | fraction : fraction;
  const binaryPower = Math.max(exponent, 1) - 1075;
  const numerator =
    (mantissa << BigInt(Math.max(0, binaryPower))) * 10n ** BigInt(Math.max(0, digits));
  const divisor = (1n << BigInt(Math.max(0, -binaryPower))) * 10n ** BigInt(Math.max(0, -digits));
  const quotient = numerator / divisor;
  const remainder = numerator % divisor;
  return remainder * 2n > divisor || (remainder * 2n === divisor && quotient % 2n === 1n)
    ? quotient + 1n
    : quotient;
}

function negative(value: number): boolean {
  return value < 0 || Object.is(value, -0);
}

export function roundHalfEven(value: number, digits = 0): number {
  if (!Number.isInteger(digits)) throw new RangeError("Expected an integer digit count");
  if (!Number.isFinite(value) || digits > 323) return value;
  if (digits < -308) return negative(value) ? -0 : 0;
  const result = Number(`${negative(value) ? "-" : ""}${quantize(value, digits)}e${-digits}`);
  if (!Number.isFinite(result)) throw new RangeError("Rounded value exceeds binary64 range");
  return result;
}

export function formatFixed(value: number, digits: number): string {
  if (!Number.isSafeInteger(digits) || digits < 0)
    throw new RangeError("Expected a nonnegative precision");
  if (Number.isNaN(value)) return "nan";
  if (!Number.isFinite(value)) return negative(value) ? "-inf" : "inf";
  const decimal = quantize(value, digits)
    .toString()
    .padStart(digits + 1, "0");
  const sign = negative(value) ? "-" : "";
  return digits ? sign + decimal.slice(0, -digits) + "." + decimal.slice(-digits) : sign + decimal;
}
