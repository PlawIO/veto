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
