const NUMBER_TEXT = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i;

/** Returns the number in a value, including one sent as text, or undefined when there isn't one. */
export function readNumber(value: unknown): number | undefined {
  const isNumber = typeof value === 'number'
    || typeof value === 'bigint'
    || (typeof value === 'string' && NUMBER_TEXT.test(value.trim()));
  const number = isNumber ? Number(value) : NaN;
  return Number.isFinite(number) ? number : undefined;
}

/** Tells whether a value was sent that can't be compared with a limit, such as "12,000". */
export function isUnreadableNumber(value: unknown): boolean {
  const isEmpty = value === undefined || value === null || (typeof value === 'string' && value.trim() === '');
  return !isEmpty && readNumber(value) === undefined;
}
