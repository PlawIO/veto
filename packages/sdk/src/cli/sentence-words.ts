/**
 * Reads the words of a short English sentence: phrases, amounts and comparisons.
 *
 * @module cli/sentence-words
 */

/** Says why a sentence has no clear meaning. */
export class UnclearSentenceError extends Error {
  constructor(reason: string) {
    super(reason);
    this.name = 'UnclearSentenceError';
  }
}

export interface Word {
  /** As written, without the punctuation around it. */
  written: string;
  /** In lower case. Empty for text in quotes, which only stands for itself. */
  text: string;
  /** Whether a comma, a full stop or a new line follows. */
  endsSegment: boolean;
}

const TOKENS = /"([^"]*)"|`([^`]*)`|'([^']*)'(?=[\s,;:.!?)]|$)|[^\s"`]+/g;
const LIST_MARK = /^\s*(?:[-*•]|\d{1,3}[.)])\s/;
const SPELLED_OUT = new Map([
  ["can't", 'can not'], ['cannot', 'can not'], ['cant', 'can not'], ["won't", 'will not'], ['dont', 'do not'],
]);

function trimPunctuation(token: string): string {
  let start = 0;
  let end = token.length;
  while (start < end && '(['.includes(token[start])) start += 1;
  while (end > start && ",;:.!?)]'".includes(token[end - 1])) end -= 1;
  return token.slice(start, end);
}

export function splitWords(sentence: string): Word[] {
  const words: Word[] = [];

  for (const line of sentence.replace(/[‘’]/g, "'").replace(/[“”]/g, '"').split('\n')) {
    for (const match of line.replace(LIST_MARK, '').matchAll(TOKENS)) {
      const quoted = (match[1] ?? match[2] ?? match[3])?.trim();
      if (quoted) {
        words.push({ written: quoted, text: '', endsSegment: false });
        continue;
      }

      const written = trimPunctuation(match[0]);
      const lower = written.toLowerCase();
      const texts = (SPELLED_OUT.get(lower) ?? lower.replace(/n't$/, ' not')).split(' ').filter(Boolean);
      words.push(...texts.map((text, index) => ({ written: index === 0 ? written : '', text, endsSegment: false })));
      if (words.length > 0) words[words.length - 1].endsSegment = /[,;:.!?]$/.test(match[0]);
    }
    if (words.length > 0) words[words.length - 1].endsSegment = true;
  }

  return words;
}

export function asWritten(words: readonly Word[]): string {
  return words
    .filter(({ written }) => written !== '')
    .map(({ written, text }) => text === '' ? `"${written}"` : written)
    .join(' ');
}

/** Counts the words a phrase covers from here on. In a phrase, "a|b" is a choice and "c?" can be left out. */
export function phraseLength(words: readonly Word[], at: number, phrase: string): number {
  let next = at;
  for (const slot of phrase.split(' ')) {
    const isOptional = slot.endsWith('?');
    const choices = (isOptional ? slot.slice(0, -1) : slot).split('|');
    if (words[next] && choices.includes(words[next].text)) next += 1;
    else if (!isOptional) return 0;
  }
  return next - at;
}

export function listed(names: readonly string[], joining: 'and' | 'or'): string {
  const shown = names.length > 6 ? [...names.slice(0, 5), `${names.length - 5} more`] : names;
  return shown.length < 2 ? shown.join('') : `${shown.slice(0, -1).join(', ')} ${joining} ${shown.at(-1)}`;
}

/** The words in the name of a tool or an argument, such as "issue" and "refund" for issue_refund. */
export function nameWords(name: string): string[] {
  return name.replace(/([a-z0-9])([A-Z])/g, '$1 $2').toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);
}

const ENDINGS = [
  ['', 's', 'es', 'ed', 'ing', 'ment', 'ments'],
  ['e', 'es', 'ed', 'ing', 'ion', 'ions'],
  ['y', 'ies', 'ied'],
];

/** Whether two words differ only in their ending, such as "delete" and "deleting". */
export function isSameWord(one: string, other: string): boolean {
  if (one === other) return one !== '';
  let shared = 0;
  while (shared < one.length && one[shared] === other[shared]) shared += 1;
  return shared >= 3
    && ENDINGS.some((endings) => endings.includes(one.slice(shared)) && endings.includes(other.slice(shared)));
}

export interface Amount {
  value: number;
  unit: 'money' | 'percent' | 'cents' | 'none';
  /** Whether a currency sign is written next to it. */
  hasSign: boolean;
  length: number;
}

const NUMBER = /^([$€£]?)(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?(k|m)?([$€£%]?)$/;
const SCALES = new Map([['k', 1e3], ['thousand', 1e3], ['m', 1e6], ['million', 1e6]]);
const UNITS = new Map<string, Amount['unit']>([
  ...['$', '€', '£', 'dollar', 'dollars', 'usd', 'euro', 'euros', 'eur', 'pound', 'pounds', 'gbp']
    .map((word) => [word, 'money'] as const),
  ['%', 'percent'], ['percent', 'percent'], ['cent', 'cents'], ['cents', 'cents'],
]);

export function readAmount(words: readonly Word[], at: number): Amount | null {
  const match = NUMBER.exec(words[at]?.text ?? '');
  if (!match) return null;

  const [, before, whole, fraction = '', scale = '', after] = match;
  const isOneOrAThousand = fraction.length === 4 && whole !== '0';
  if (isOneOrAThousand) return null;

  let next = at + 1;
  const scaleWord = scale === '' && phraseLength(words, next, 'thousand|million') > 0 ? words[next].text : scale;
  if (scaleWord !== scale) next += 1;
  const unitWord = UNITS.get(words[next]?.text ?? '');
  if (unitWord) next += 1;

  const value = Number(whole.replaceAll(',', '') + fraction) * (SCALES.get(scaleWord) ?? 1);
  return {
    value: Number(value.toPrecision(15)),
    unit: UNITS.get(before || after) ?? unitWord ?? 'none',
    hasSign: /[$€£]/.test(before + after),
    length: next - at,
  };
}

/** Finds the first number in a text, for trying out a question such as "what if it sends $50,000?". */
export function findAmount(text: string): number | null {
  const words = splitWords(text);
  for (const at of words.keys()) {
    const amount = readAmount(words, at);
    if (amount) return amount.value;
  }
  return null;
}

export type Comparison = 'over' | 'at least' | 'under' | 'at most';

const COMPARISONS: ReadonlyArray<readonly [Comparison, string]> = [
  ['at most', 'no more|greater|higher|larger than'],
  ['at most', 'up to'],
  ['at most', 'at most'],
  ['at most', '<='],
  ['at least', 'at least'],
  ['at least', '>='],
  ['over', 'more|greater|higher|larger|bigger than'],
  ['over', 'over|above|exceed|exceeds|exceeding|>'],
  ['under', 'less|lower|smaller|fewer than'],
  ['under', 'under|below|<'],
];

export function readComparison(
  words: readonly Word[],
  at: number
): { comparison: Comparison; amount: Amount; length: number } | null {
  for (const [comparison, phrase] of COMPARISONS) {
    const length = phraseLength(words, at, phrase);
    const amount = length > 0 ? readAmount(words, at + length) : null;
    if (amount) return { comparison, amount, length: length + amount.length };
  }
  return null;
}
