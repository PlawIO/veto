/**
 * Shows a value in a message to people.
 *
 * @module utils/show
 */

/** Writes a value the way it was sent, cut off when it's long. */
export function show(value: unknown): string {
  const text = typeof value === 'string' ? `"${value}"` : JSON.stringify(value) ?? String(value);
  return text.length > 80 ? `${text.slice(0, 79)}…` : text;
}
