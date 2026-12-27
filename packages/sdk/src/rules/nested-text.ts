/** Finds text inside a tool's result, and takes it out. */

const ONE_WORD = /^[\p{L}\p{N}_$]+$/u;

/** What JSON shows for a value. A date, for example, is its text. */
export function asWritten(value: unknown): unknown {
  const toJSON = (value as { toJSON?: unknown } | null | undefined)?.toJSON;
  return typeof toJSON === 'function' ? toJSON.call(value) : value;
}

/**
 * Copies a result the way JSON shows it, except that dates stay dates and what
 * JSON leaves out stays in. A list that stands in two fields becomes two lists,
 * because a field's name is the label of its items.
 */
export function copyResult(
  value: unknown,
  name?: string,
  copies: Map<unknown, Map<string | undefined, unknown>> = new Map()
): unknown {
  if (value instanceof Date || ArrayBuffer.isView(value)) return value;
  const written = asWritten(value);
  if (!written || typeof written !== 'object') return written;

  const label = Array.isArray(written) ? name : undefined;
  const made = copies.get(value) ?? new Map<string | undefined, unknown>();
  if (made.has(label)) return made.get(label);
  copies.set(value, made);

  if (Array.isArray(written)) {
    const items: unknown[] = [];
    made.set(label, items);
    for (const item of written) items.push(copyResult(item, name, copies));
    return items;
  }

  const entries = Object.entries(written);
  if (entries.length === 0) return written;
  const record = {};
  made.set(label, record);
  for (const [key, item] of entries) setField(record, key, copyResult(item, key, copies));
  return record;
}

/**
 * Gives what a result holds, each with the name of its field. A name of more
 * than one word, such as an email address, is text of its own.
 */
export function* valuesIn(
  value: unknown,
  name?: string,
  seen: Set<object> = new Set()
): Generator<[value: unknown, name?: string]> {
  if (!isListOrRecord(value)) {
    yield [asWritten(value), name];
    return;
  }
  if (seen.has(value)) return;
  seen.add(value);
  if (Array.isArray(value)) {
    for (const item of value) yield* valuesIn(item, name, seen);
    return;
  }
  for (const [key, item] of Object.entries(value)) {
    if (!ONE_WORD.test(key)) yield [key];
    yield* valuesIn(item, key, seen);
  }
}

/** Turns a number into text, so that a pattern can read the field that a rule names. */
export function numberAsText(value: unknown): unknown {
  return typeof value === 'number' || typeof value === 'bigint' ? String(value) : value;
}

/**
 * Takes what `pattern` finds out of one value, and counts it. `pattern` needs the flag g.
 *
 * A field's name counts as the label in front of its value. A pattern for
 * "MRN: 00123456" also finds a field `mrn` that holds "00123456" or 123456.
 * A number without its label isn't text, or a pattern for card numbers would
 * find every timestamp.
 */
export function replaceMatches(
  value: unknown,
  name: string | undefined,
  pattern: RegExp,
  replacement: string
): { value: unknown; count: number } {
  if (typeof value === 'string') {
    let count = 0;
    const text = value.replace(pattern, () => {
      count += 1;
      return replacement;
    });
    if (count > 0) return { value: text, count };
  } else if (typeof value !== 'number' && typeof value !== 'bigint') {
    return { value, count: 0 };
  }

  if (name === undefined) return { value, count: 0 };
  const labelled = `${name}: ${value}`;
  for (const match of labelled.matchAll(pattern)) {
    const end = match.index + match[0].length;
    if (match.index < name.length && end > name.length + 2) {
      return { value: replacement + labelled.slice(end), count: 1 };
    }
  }
  return { value, count: 0 };
}

/**
 * Takes what `pattern` finds out of a result from `copyResult`, and counts it.
 * Lists and objects are changed in place.
 */
export function hideInCopy(
  value: unknown,
  pattern: RegExp,
  replacement: string,
  name?: string,
  seen: Set<object> = new Set()
): { value: unknown; count: number } {
  if (!isListOrRecord(value)) {
    const hidden = replaceMatches(asWritten(value), name, pattern, replacement);
    return hidden.count > 0 ? hidden : { value, count: 0 };
  }
  if (seen.has(value)) return { value, count: 0 };
  seen.add(value);

  let total = 0;
  const hide = (item: unknown, itemName?: string): unknown => {
    const { value: hidden, count } = hideInCopy(item, pattern, replacement, itemName, seen);
    total += count;
    return hidden;
  };

  if (Array.isArray(value)) {
    value.forEach((item, index) => {
      value[index] = hide(item, name);
    });
    return { value, count: total };
  }

  const entries = Object.entries(value).map(([key, item]) => (
    [key, ONE_WORD.test(key) ? key : hide(key) as string, hide(item, key)] as const
  ));
  if (total > 0) replaceFields(value, entries);
  return { value, count: total };
}

export function isListOrRecord(value: unknown): value is object {
  return typeof value === 'object' && value !== null
    && !(value instanceof Date) && !ArrayBuffer.isView(value);
}

/** Numbers a hidden name that another field already has, so that no value gets lost. */
function replaceFields(record: object, entries: (readonly [key: string, name: string, value: unknown])[]): void {
  const taken = new Set(Object.keys(record));
  const repeats = new Map<string, number>();
  for (const key of taken) Reflect.deleteProperty(record, key);
  for (const [key, name, value] of entries) {
    let free = name;
    while (name !== key && taken.has(free)) {
      const repeat = (repeats.get(name) ?? 1) + 1;
      repeats.set(name, repeat);
      free = `${name} ${repeat}`;
    }
    taken.add(free);
    setField(record, free, value);
  }
}

/** Sets a field whatever its name is, "__proto__" included. */
function setField(record: object, name: string, value: unknown): void {
  Object.defineProperty(record, name, { value, writable: true, enumerable: true, configurable: true });
}
