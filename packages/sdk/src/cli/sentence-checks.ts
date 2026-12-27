/**
 * Reads what a call must look like for a rule to apply: a limit, the text of a command, or a trade.
 *
 * @module cli/sentence-checks
 */

import { isSafePattern } from '../deterministic/regex-safety.js';
import type { ConditionOperator, RuleCondition } from '../rules/types.js';
import { show } from '../utils/show.js';
import {
  listed, nameWords, phraseLength, readComparison, UnclearSentenceError, type Amount, type Comparison, type Word,
} from './sentence-words.js';

/** A tool a sentence can be about. The arguments are empty when nobody could tell them. */
export interface KnownTool {
  name: string;
  parameters: readonly string[];
}

export interface Check {
  kind: 'limit' | 'command' | 'trade';
  length: number;
  /** Set for a limit, which "allow" turns around. */
  comparison?: Comparison;
  /** Tells the rule's id apart from others for the same tool. */
  id: string;
  /** For text that is easier to read than the pattern that finds it. */
  says?: string;
  /** What the app has to pass in, because it isn't part of the call. */
  fromApp?: string;
  /** The amount as written, which a shell may have cut. */
  amount?: Amount;
  /** Set when a limit of zero makes sense, as for a quantity. */
  canBeZero?: boolean;
  conditionsFor(tool: KnownTool, operator: ConditionOperator): RuleCondition[];
}

const findArgument = ({ parameters }: KnownTool, name: string): string | undefined =>
  parameters.find((parameter) => parameter.toLowerCase() === name);

const unclearArgument = ({ name, parameters }: KnownTool): UnclearSentenceError =>
  new UnclearSentenceError(`It isn't clear which argument of ${name} to look at. It has ${listed(parameters, 'and')}.`);

/** The name of an argument that holds an amount of money. One in cents doesn't count: "$5" would mean five cents. */
const AMOUNT_NAME = /(?:^|_)(?:amount|total|sum)(?:_(?:usd|eur|gbp|dollars|euros|pounds))?$/;

/** Finds the argument that holds the amount. With the wrong one, the rule would never stop anything. */
function findAmountArgument(tool: KnownTool): string | undefined {
  const likely = tool.parameters.filter((parameter) => AMOUNT_NAME.test(nameWords(parameter).join('_')));
  return findArgument(tool, 'amount') ?? (likely.length === 1 ? likely[0] : undefined);
}

/**
 * Says what to look at again when a shell may have cut the amount. In double quotes, it drops a dollar sign and the
 * digit after it: "$1500" arrives as "500", and "$50" as "0".
 *
 * @throws {UnclearSentenceError} for a zero, unless it makes sense for what is counted.
 */
export function doubtAbout({ amount, canBeZero }: Check): string | undefined {
  if (!amount || amount.hasSign) return undefined;
  const { value, unit } = amount;
  if (value === 0 && !(canBeZero && unit === 'none')) {
    throw new UnclearSentenceError(
      'The amount is 0. If you typed one such as $50, put the sentence in single quotes: '
      + 'in double quotes, your shell reads $5 as a variable. If you mean zero, write $0.'
    );
  }
  if (unit === 'cents') return undefined;
  return `If you typed $ before ${value}, the start of the amount is missing. Put the sentence in single quotes.`;
}

export function readLimit(words: readonly Word[], at: number, tools: readonly KnownTool[]): Check | null {
  const { text } = words[at];
  const isNamed = text === 'amount' || (text.length > 2 && tools.some((tool) => findArgument(tool, text) !== undefined));
  const start = isNamed ? at + 1 + phraseLength(words, at + 1, 'is|are|of?') : at;
  const compared = readComparison(words, start);
  if (!compared) return null;

  const { comparison, amount } = compared;
  const { value, unit } = amount;
  if (unit === 'percent' || unit === 'cents') return null;

  return {
    kind: 'limit',
    length: start - at + compared.length,
    comparison,
    id: String(value),
    amount,
    canBeZero: isNamed && !AMOUNT_NAME.test(nameWords(words[at].written).join('_')),
    conditionsFor: (tool, operator) => {
      if (unit === 'none' && !isNamed) {
        throw new UnclearSentenceError(
          `It isn't clear what ${value} counts. Write "$${value}" or "when the amount is ${comparison} ${value}". `
          + 'In a shell, put the sentence in single quotes, or part of the amount gets lost.'
        );
      }
      const argument = isNamed && text !== 'amount' ? findArgument(tool, text) : findAmountArgument(tool);
      if (!argument && tool.parameters.length > 0) throw unclearArgument(tool);
      return [{ field: `arguments.${argument ?? 'amount'}`, operator, value }];
    },
  };
}

const COMMAND_ARGUMENTS = ['command', 'cmd'];
const SHELL_WORDS = ['bash', 'shell', 'sh', 'zsh', 'terminal', 'command', 'cmd', 'powershell', 'exec'];

export const runsCommands = (tool: KnownTool): boolean =>
  nameWords(tool.name).some((word) => SHELL_WORDS.includes(word))
  || COMMAND_ARGUMENTS.some((name) => findArgument(tool, name) !== undefined);

/** Finds the text as whole words, however many spaces are between them. A last flag can have more letters. */
function commandPattern(command: string): string {
  const words = command.split(/\s+/);
  const pattern = words.map((word) => word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('\\s+');
  const isLastWordWhole = /\w$/.test(command) && !words[words.length - 1].startsWith('-');
  return `${/^\w/.test(command) ? '\\b' : ''}${pattern}${isLastWordWhole ? '\\b' : ''}`;
}

const isFlag = (word: Word | undefined): boolean => /^-+\w/.test(word?.text ?? '');

/** Reads a command: in quotes, or one word with flags and paths, which can't be mistaken for ordinary words. */
export function readCommand(words: readonly Word[], at: number): Check | null {
  let length = 1;
  if (words[at].text !== '') {
    if (!/^[a-z][\w.-]*$/.test(words[at].text) || !isFlag(words[at + 1])) return null;
    while (isFlag(words[at + length]) || /[/~*]/.test(words[at + length]?.text ?? '')) length += 1;
  }

  const command = words.slice(at, at + length).map(({ written }) => written).join(' ');
  const pattern = commandPattern(command);
  if (!isSafePattern(pattern)) throw new UnclearSentenceError(`Veto can't look for ${show(command)}, because that text is too long.`);

  return {
    kind: 'command',
    length,
    id: command,
    says: `contains ${show(command)}`,
    conditionsFor: (tool) => {
      const argument = COMMAND_ARGUMENTS.map((name) => findArgument(tool, name)).find(Boolean);
      if (!argument && tool.parameters.length > 0) throw unclearArgument(tool);
      return [{ field: `arguments.${argument ?? 'command'}`, operator: 'matches', value: pattern }];
    },
  };
}

export const isTradingTool = ({ name }: KnownTool): boolean => /order|trade|position/i.test(name);
const ORDINALS = ['first', 'second', 'third', 'fourth', 'fifth', 'sixth', 'seventh', 'eighth', 'ninth', 'tenth'];
const IS_BUY: RuleCondition = { field: 'arguments.side', operator: 'equals', value: 'buy' };

/** Reads a limit on trades. The market, the budget and the open positions come from the app, not from the call. */
export function readTrade(words: readonly Word[], at: number, tools: readonly KnownTool[]): Check | null {
  const compared = readComparison(words, at);
  if (compared) {
    const { comparison, amount: { value, unit }, length } = compared;
    const budget = unit === 'percent' ? phraseLength(words, at + length, 'of my|our|the? remaining budget') : 0;
    const volume = unit === 'percent' || unit === 'cents' ? 0 : phraseLength(words, at + length, 'volume');
    if (volume > 0) {
      return {
        kind: 'trade',
        length: length + volume,
        comparison,
        id: `${value} volume`,
        fromApp: 'market.volume',
        amount: compared.amount,
        conditionsFor: (_, operator) => [{ field: 'market.volume', operator, value }],
      };
    }
    if (budget > 0) {
      return {
        kind: 'trade',
        length: length + budget,
        comparison,
        id: `${value} percent of budget`,
        fromApp: 'budget.remaining',
        conditionsFor: (tool, operator) => {
          if (operator !== 'greater_than') throw new UnclearSentenceError('For a share of the budget, Veto only understands "more than".');
          return [
            ...(findArgument(tool, 'side') ? [IS_BUY] : []),
            {
              field: `arguments.${findAmountArgument(tool) ?? 'amount_usd'}`,
              operator: 'percent_of',
              value,
              reference: 'budget.remaining',
            },
          ];
        },
      };
    }
  }

  const buying = phraseLength(words, at, 'buy|buys|buying anything|shares|contracts?');
  const priced = buying > 0 ? readComparison(words, at + buying) : null;
  if (priced) {
    const { value, unit } = priced.amount;
    const isCents = unit === 'cents'
      || (unit === 'none' && value > 1 && Number.isInteger(value) && tools.some((tool) => findArgument(tool, 'side')));
    const price = isCents ? value / 100 : value;
    if (price > 1 || unit === 'percent') {
      throw new UnclearSentenceError(
        'Template fallback could not infer the buy price cap. Use cents (e.g. "85 cents") or a probability between 0 and 1.'
      );
    }
    return {
      kind: 'trade',
      length: buying + priced.length,
      comparison: priced.comparison,
      id: `buys ${price}`,
      amount: priced.amount,
      conditionsFor: (_, operator) => [IS_BUY, { field: 'arguments.price', operator, value: price }],
    };
  }

  const opening = phraseLength(words, at, 'open|opens|opening a|an|my|the?');
  const count = opening > 0 ? ORDINALS.indexOf(words[at + opening]?.text ?? '') : -1;
  if (count < 0 || phraseLength(words, at + opening + 1, 'position') === 0) return null;
  return {
    kind: 'trade',
    length: opening + 2,
    id: `${count + 1} positions`,
    fromApp: 'portfolio.open_count',
    conditionsFor: () => [{ field: 'portfolio.open_count', operator: 'greater_than_or_equal', value: count }],
  };
}
