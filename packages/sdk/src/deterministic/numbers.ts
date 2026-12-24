const NUMBER_TEXT = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i;

/** Returns the number in a value, including one sent as text, or undefined when there isn't one. */
export function readNumber(value: unknown): number | undefined {
  const isNumber = typeof value === 'number'
    || typeof value === 'bigint'
    || (typeof value === 'string' && NUMBER_TEXT.test(value.trim()));
  const number = isNumber ? Number(value) : NaN;
  return Number.isFinite(number) ? number : undefined;
}

/**
 * Tells whether a value is more than a percentage of another one. When both were
 * sent but one can't be read as a number, the answer is `unreadableMatches`.
 */
export function exceedsPercentOf(
  value: unknown,
  percent: unknown,
  reference: unknown,
  unreadableMatches: boolean
): boolean {
  const number = readNumber(value);
  const whole = readNumber(reference);
  const limit = readNumber(percent);
  if (limit === undefined) return false;
  if (number !== undefined && whole !== undefined) return whole !== 0 && number > (whole * limit) / 100;

  const wereSent = [value, reference].every((sent) => readNumber(sent) !== undefined || isUnreadableNumber(sent));
  return wereSent && unreadableMatches;
}

/** Tells whether a value was sent that can't be compared with a limit, such as "12,000". */
export function isUnreadableNumber(value: unknown): boolean {
  const isEmpty = value === undefined || value === null || (typeof value === 'string' && value.trim() === '');
  return !isEmpty && readNumber(value) === undefined;
}
