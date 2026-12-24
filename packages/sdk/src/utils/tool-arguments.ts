/**
 * Reads the arguments of a tool call.
 *
 * @module utils/tool-arguments
 */

/**
 * Returns a call's arguments, which model providers send as JSON text.
 *
 * What isn't an object comes back as it is, and `veto.guard()` refuses it.
 * Checking an empty object instead would let the call through, and the tool may
 * still find its arguments in text that this parser can't read.
 */
export function readToolArguments(value: unknown): Record<string, unknown> {
  let args = value;
  if (typeof value === 'string') {
    try {
      args = value.trim() === '' ? {} : JSON.parse(value);
    } catch {
      args = value;
    }
  }
  return (args ?? {}) as Record<string, unknown>;
}

function writeValue(_name: string, value: unknown): unknown {
  return typeof value === 'bigint' || (typeof value === 'number' && !Number.isFinite(value)) ? String(value) : value;
}

/** The arguments as text, or undefined when they can't be written that way. Two calls with the same text are the same call. */
export function serializeArguments(args: unknown): string | undefined {
  try {
    return JSON.stringify(args, writeValue);
  } catch {
    return undefined;
  }
}

export function isSameData(first: unknown, second: unknown): boolean {
  const text = serializeArguments(first);
  return first === second || (text !== undefined && text === serializeArguments(second));
}

/** Whether a copy works the same. It wouldn't for a class instance, or for an object that nobody can change. */
function isPlainData(value: unknown): boolean {
  if (typeof value !== 'object' || value === null) return typeof value !== 'function' && typeof value !== 'symbol';
  const isPlain = Array.isArray(value) || [Object.prototype, null].includes(Object.getPrototypeOf(value) as object | null);
  return isPlain && Object.isExtensible(value) && Object.values(value).every(isPlainData);
}

function copyData<T>(value: T): T {
  if (typeof value !== 'object' || value === null) return value;
  if (Array.isArray(value)) return value.map(copyData) as T;
  return Object.fromEntries(Object.entries(value).map(([name, item]) => [name, copyData(item)])) as T;
}

/** A copy of the arguments, or undefined when they hold more than plain data. They may not lead back to themselves. */
export function copyArguments(args: Record<string, unknown>): Record<string, unknown> | undefined {
  return isPlainData(args) ? copyData(args) : undefined;
}
