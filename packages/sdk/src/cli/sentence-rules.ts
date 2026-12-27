/**
 * Turns short English sentences into rules without a model.
 *
 * Every word has to be understood. A rule that leaves part of a sentence out
 * protects less than its writer thinks, so in that case there is no rule.
 *
 * @module cli/sentence-rules
 */

import type { ConditionOperator, Rule, RuleAction, RuleCondition } from '../rules/types.js';
import { show } from '../utils/show.js';
import {
  doubtAbout, isTradingTool, readCommand, readLimit, readTrade, runsCommands, type Check, type KnownTool,
} from './sentence-checks.js';
import {
  asWritten, isSameWord, listed, nameWords, phraseLength, splitWords, UnclearSentenceError, type Comparison, type Word,
} from './sentence-words.js';

export interface SentenceRules {
  rules: Rule[];
  /** What each rule does, in plain words, and what it needs to work. */
  notes: string[];
}

type Instruction = 'never' | 'allow' | 'approve' | 'block' | 'ask' | 'warn' | 'log' | 'unless approved';

const THE = 'a|an|any|my|our|your|the?';
const PERSON = 'me|us|someone|human|person|manager';
const APPROVAL = 'human|manual|manager? approval|permission|confirmation';
const BY_WHOM = `from|by? ${THE} ${PERSON}?`;

const INSTRUCTIONS: ReadonlyArray<readonly [Instruction, string]> = [
  ['unless approved', `without ${THE} ${APPROVAL} ${BY_WHOM}`],
  ['unless approved', 'without asking me|us?'],
  ['unless approved', `unless|until ${THE} i|we|someone|human|person|manager|it|they? is|are? approve|approves|approved ${BY_WHOM}`],
  ['ask', `require|requires|need|needs|get|ask|asks|wait|waits ${THE} ${PERSON}? for? ${THE} ${APPROVAL} ${BY_WHOM} first|before?`],
  ['ask', `require|requires|need|needs ${THE} human|person|manager first|before?`],
  ['ask', `need|needs|has|have|must|should? to? be approved ${BY_WHOM} first|before?`],
  ['ask', 'i|we|someone|human|person|manager must|should|need|needs|want|wants|has|have to? approve'],
  ['ask', `ask|asks ${THE} ${PERSON}? first|before|about?`],
  ['ask', `check|checks with ${THE} ${PERSON} first|before?`],
  ['ask', `${APPROVAL} ${BY_WHOM} is|are? required|needed?`],
  ['never', 'do|does|is|are|be|can|must|should|may|will not ever?'],
  ['never', 'never|no ever?'],
  ['never', 'not allowed|permitted'],
  ['block', 'block|blocks|blocked|blocking|deny|denies|denied|reject|rejects|rejected|refuse|refuses|refused'],
  ['block', 'forbid|forbids|forbidden|prevent|prevents|disallow|disallows|prohibit|prohibits|prohibited'],
  ['block', 'stop|stops|ban|bans|banned|skip|avoid'],
  ['allow', 'allow|allows|allowed|permit|permits|permitted|let'],
  ['approve', 'approve|approves|approving'],
  ['warn', 'warn|warns|alert|alerts me|us? about?'],
  ['log', 'log|logs|logged|logging'],
];

function readInstruction(words: readonly Word[], at: number): { instruction: Instruction; length: number } | null {
  for (const [instruction, phrase] of INSTRUCTIONS) {
    const length = phraseLength(words, at, phrase);
    if (length > 0) return { instruction, length };
  }
  return null;
}

const ACTIONS = new Map<string, RuleAction>([
  ['block', 'block'],
  ['never', 'block'],
  ['allow never', 'block'],
  ['approve never', 'block'],
  ['ask', 'require_approval'],
  ['allow ask', 'require_approval'],
  ['approve ask', 'require_approval'],
  ['block unless approved', 'require_approval'],
  ['never unless approved', 'require_approval'],
  ['allow never unless approved', 'require_approval'],
  ['approve never unless approved', 'require_approval'],
  ['warn', 'warn'],
  ['log', 'log'],
  ['allow', 'allow'],
]);

/** What double quotes in a shell leave of "$500" or "$1,000": they read "$5" and "$1" as variables. */
const LOST_DIGITS = /^(?:00+|0*,\d{3}[\d,]*)(?:\.\d+)?$/;

/** Words that change nothing about what a rule does. */
const FILLERS = new Set((
  'a an the any all every each this that these those it its them they my our your '
  + 'to of for from on in into at by with as if when whenever where which who and or then also '
  + 'is are be been being gets getting must should will please always do does doing '
  + 'make makes making run runs running execute executes executing use uses using try tries trying '
  + 'call calls calling tool tools agent agents ai anything everything'
).split(' '));
const TRADE_FILLERS = new Set([
  ...FILLERS, 'put', 'spend', 'invest', 'risk', 'one', 'position', 'positions', 'market', 'markets', 'trade', 'trades',
]);
const COMMAND_FILLERS = new Set([...FILLERS, 'command', 'commands', 'containing', 'contains', 'including', 'includes']);

/** Cuts a text where one instruction ends and another begins, as in "block this and log that". */
function splitParts(words: readonly Word[]): Word[][] {
  const parts: Word[][] = [];
  let isInstructed = false;
  let start = 0;

  for (let end = 1; end <= words.length; end += 1) {
    const isCut = end === words.length || words[end - 1].endsSegment || phraseLength(words, end, 'and|but|then|also') > 0;
    if (!isCut) continue;

    const segment = words.slice(start, end);
    const instructs = segment.some((_, at) => {
      const read = readInstruction(segment, at);
      return read !== null && read.instruction !== 'unless approved';
    });
    if (parts.length === 0) {
      parts.push(segment);
      isInstructed = instructs;
    } else if (isInstructed && instructs) {
      parts.push(segment.slice(phraseLength(segment, 0, 'but?')));
    } else {
      parts[parts.length - 1].push(...segment);
      isInstructed ||= instructs;
    }
    start = end;
  }
  return parts;
}

/** Reads the words of a tool's name, such as "refunds" or "issue a refund" for issue_refund. */
function readToolName(
  words: readonly Word[],
  at: number,
  tools: readonly KnownTool[],
  isToolGiven: boolean
): { tool: KnownTool; length: number } | null {
  const having = (among: readonly KnownTool[], word: Word | undefined): KnownTool[] =>
    among.filter(({ name }) => nameWords(name).some((part) => isSameWord(part, word?.text ?? '')));

  let candidates = having(tools, words[at]);
  let next = at + 1;
  while (candidates.length > 0) {
    const following = next + phraseLength(words, next, THE);
    const narrowed = having(candidates, words[following]);
    if (narrowed.length === 0) break;
    candidates = narrowed;
    next = following + 1;
  }

  if (candidates.length === 0) return null;
  const isMostOfName = (next - at) * 2 >= nameWords(candidates[0].name).length;
  if (candidates.length > 1 || (!isMostOfName && !isToolGiven)) {
    const names = candidates.map(({ name }) => name);
    throw new UnclearSentenceError(`${show(asWritten(words.slice(at, next)))} can mean ${listed(names, 'or')}. Write the full name.`);
  }
  return { tool: candidates[0], length: next - at };
}

/** Whether a tool named here belongs to the same list as the one before, as in "refunds and transfers". */
const isListed = (words: readonly Word[], end: number, at: number): boolean =>
  (words[end - 1].endsSegment || ['and', 'or'].includes(words[end].text))
  && phraseLength(words, end, 'and|or? all|any|every|each? a|an|the?') === at - end;

interface Part {
  said: Set<Instruction>;
  isOnly: boolean;
  tools: KnownTool[];
  check?: Check;
  /** What to look at again, because the sentence may have changed on its way here. */
  doubt?: string;
}

function readPart(words: readonly Word[], tools: readonly KnownTool[], isToolGiven: boolean, earlier?: Part): Part {
  const isTrade = tools.some(isTradingTool) && words.some((_, at) => readTrade(words, at, tools));
  const isCommand = words.some((_, at) => readCommand(words, at));
  const fillers = isTrade ? TRADE_FILLERS : isCommand ? COMMAND_FILLERS : FILLERS;

  const part: Part = { said: new Set(), isOnly: false, tools: [] };
  const unread = new Set<number>();
  let nameEnd = 0;

  const read = (at: number): number => {
    const { text, written } = words[at];
    const known = tools.find(({ name }) => name === written) ?? tools.find(({ name }) => name.toLowerCase() === text);
    const check = known ? null : (isTrade ? readTrade(words, at, tools) : null) ?? readLimit(words, at, tools);
    const instructed = known || check ? null : readInstruction(words, at);
    if (instructed) {
      part.said.add(instructed.instruction);
      return instructed.length;
    }

    const checked = check ?? (known ? null : readCommand(words, at));
    if (checked) {
      if (part.check) throw new UnclearSentenceError('It has more than one condition. Write a sentence for each.');
      part.check = checked;
      part.doubt = doubtAbout(checked);
      return checked.length;
    }

    if (!known && fillers.has(text)) return 1;
    if (text === 'only') {
      part.isOnly = true;
      return 1;
    }

    const isNewName = !isToolGiven && /^[a-z]\w*_\w+$/i.test(written);
    const named = known ? { tool: known, length: 1 } : readToolName(words, at, tools, isToolGiven)
      ?? (isNewName ? { tool: { name: written, parameters: [] }, length: 1 } : null);
    if (named) {
      if (nameEnd > 0 && !part.tools.includes(named.tool) && !isListed(words, nameEnd, at)) {
        throw new UnclearSentenceError(
          `It isn't clear how ${part.tools.at(-1)?.name} and ${named.tool.name} belong together. Write a sentence for each.`
        );
      }
      if (!part.tools.includes(named.tool)) part.tools.push(named.tool);
      nameEnd = at + named.length;
      return named.length;
    }

    unread.add(at);
    return 1;
  };
  for (let at = 0; at < words.length;) at += read(at);

  if (unread.size > 0) {
    const names = tools.map(({ name }) => name);
    const hint = (part.tools.length > 0 ? part.tools : tools).some(runsCommands)
      ? " If it's part of a command, put the command in quotes."
      : part.tools.length === 0 && names.length > 0 ? ` If that's a tool, write its name: ${listed(names, 'or')}.` : '';
    throw new UnclearSentenceError(`Veto doesn't understand ${listed(unreadGroups(words, unread), 'and')}.${hint}`);
  }
  if (part.tools.length === 0) part.tools = toolsMeant(words, tools, part.check, earlier);
  if (part.check?.kind === 'command' && !part.tools.every(runsCommands)) {
    throw new UnclearSentenceError('Veto can only look for that text in the command of a shell tool, such as bash.');
  }
  return part;
}

/** Joins unread words that stand next to each other, such as "people at once". */
function unreadGroups(words: readonly Word[], unread: ReadonlySet<number>): string[] {
  const groups: Array<{ start: number; end: number }> = [];
  for (const at of unread) {
    const last = groups.at(-1);
    if (last && words.slice(last.end + 1, at).every(({ text }) => FILLERS.has(text))) last.end = at;
    else groups.push({ start: at, end: at });
  }
  return groups.map(({ start, end }) => show(asWritten(words.slice(start, end + 1))));
}

/** Decides which tools a sentence is about when it names none. */
function toolsMeant(
  words: readonly Word[],
  tools: readonly KnownTool[],
  check: Check | undefined,
  earlier: Part | undefined
): KnownTool[] {
  if (check?.kind === 'trade') return tools.filter(isTradingTool);

  const possible = check?.kind === 'command' ? tools.filter(runsCommands) : tools;
  const saysLittle = earlier !== undefined && check === undefined;
  if (possible.length === 1 && !saysLittle) return [...possible];

  const isAboutAll = words.some(({ text }) => ['anything', 'everything', 'all', 'any', 'every', 'each'].includes(text));
  if (earlier && check?.kind === 'limit' && !isAboutAll) return earlier.tools;

  const known = possible.length > 0 ? ` This project has ${listed(possible.map(({ name }) => name), 'and')}.` : '';
  throw new UnclearSentenceError(`It isn't clear which tool that is about.${known}`);
}

/** How to compare to stop the calls a limit describes. */
const STOPS: Partial<Record<Comparison, ConditionOperator>> = {
  over: 'greater_than', 'at least': 'greater_than_or_equal', under: 'less_than',
};
/** How to compare to stop all other calls. */
const STOPS_THE_REST: Partial<Record<Comparison, ConditionOperator>> = {
  'at most': 'greater_than', under: 'greater_than_or_equal',
};

function decide({ said, isOnly, check }: Part): { action: RuleAction; operator?: ConditionOperator; isForTheRest: boolean } {
  const action = ACTIONS.get([...said].sort().join(' '));
  if (!action) {
    throw new UnclearSentenceError("It isn't clear what to do with those calls: block, ask for approval, warn or log.");
  }

  const isForTheRest = action === 'allow' && (isOnly || check !== undefined);
  const operator = check?.comparison && (isForTheRest ? STOPS_THE_REST : STOPS)[check.comparison];
  if ((isForTheRest || check?.comparison) && !operator) {
    throw new UnclearSentenceError("It isn't clear which calls to stop. Say what to block, or when to ask for approval.");
  }
  return { action: isForTheRest ? 'block' : action, operator, isForTheRest };
}

const EFFECTS: Partial<Record<RuleAction, string>> = {
  block: 'Blocks', require_approval: 'Asks for approval before', warn: 'Logs a warning for', log: 'Logs', allow: 'Allows',
};
const COMPARES: Partial<Record<ConditionOperator, string>> = {
  equals: 'is', greater_than: 'is over', greater_than_or_equal: 'is at least', less_than: 'is under',
};

function describe({ field = '', operator, value, reference }: RuleCondition, says?: string): string {
  const name = field.replace(/^arguments\.(.*)$/, (_, argument: string) => show(argument));
  if (reference) return `${name} is over ${String(value)}% of ${reference}`;
  return `${name} ${says ?? `${operator && COMPARES[operator]} ${JSON.stringify(value)}`}`;
}

const isSameRule = (one: Rule, other: Rule): boolean =>
  JSON.stringify([one.action, one.tools, one.conditions ?? []]) === JSON.stringify([other.action, other.tools, other.conditions ?? []]);

function toRules(words: readonly Word[], part: Part, tools: readonly KnownTool[], existing: readonly Rule[]): SentenceRules {
  const { action, operator, isForTheRest } = decide(part);
  const { check } = part;
  const notes = new Set<string>();

  const rules = part.tools.map((tool): Rule => {
    const conditions = check?.conditionsFor(tool, operator ?? 'matches');
    const when = conditions ? ` when ${conditions.map((condition) => describe(condition, check?.says)).join(' and ')}` : '';
    const base = nameWords(`${tool.name} ${action} ${check?.id ?? ''}`).join('-');
    const rule: Rule = {
      id: base,
      name: `${action.replace('_', ' ')} ${tool.name}${when}`,
      description: `Generated from prompt: ${asWritten(words)}`,
      enabled: true,
      severity: action === 'block' ? 'high' : 'medium',
      action,
      tools: [tool.name],
      ...(conditions ? { conditions } : {}),
    };
    for (let copy = 1; existing.some((other) => other.id === rule.id && !isSameRule(other, rule)); copy += 1) {
      rule.id = `${base}-${copy}`;
    }

    notes.add(`${EFFECTS[action]} ${conditions ? tool.name : `every call to ${tool.name}`}${when}.`);
    if (!tools.includes(tool)) notes.add(`Check the name ${tool.name}: Veto didn't find that tool in this project.`);
    for (const { field } of conditions ?? []) {
      const argument = field?.startsWith('arguments.') ? field.slice('arguments.'.length) : undefined;
      if (argument && !tool.parameters.includes(argument)) {
        const isUnseen = tool.parameters.length > 0 ? ` Veto didn't see one.` : '';
        notes.add(`This only works if ${tool.name} has an argument called ${show(argument)}.${isUnseen}`);
      }
    }
    return rule;
  });

  if (check?.fromApp) notes.add(`This only works if your app passes in ${check.fromApp}.`);
  if (part.doubt) notes.add(part.doubt);
  if (isForTheRest) notes.add('It is written as a block, because a call runs when no rule stops it.');
  if (check?.kind === 'command') notes.add('The same command written another way still runs.');
  return { rules, notes: [...notes] };
}

/**
 * Reads one or more instructions and writes their rules.
 *
 * @param isToolGiven - Set when the caller named the tool, so the sentence can't be about another one.
 * @throws {UnclearSentenceError} when any part isn't fully understood. Then none of it becomes a rule.
 */
export function readSentence(
  sentence: string,
  tools: readonly KnownTool[],
  existingRules: readonly Rule[],
  isToolGiven = false
): SentenceRules {
  const words = splitWords(sentence);
  if (words.some(({ text }) => LOST_DIGITS.test(text))) {
    throw new UnclearSentenceError(
      'An amount has lost its first digits. Put the sentence in single quotes: in double quotes, your shell reads $5 as a variable.'
    );
  }

  const parts = splitParts(words);
  const written: Rule[] = [];
  const said = new Set<string>();
  const problems: string[] = [];
  let earlier: Part | undefined;

  for (const partWords of parts) {
    try {
      const part = readPart(partWords, tools, isToolGiven, earlier);
      const { rules, notes } = toRules(partWords, part, tools, [...existingRules, ...written]);
      written.push(...rules);
      for (const note of notes) said.add(note);
      earlier = part;
    } catch (error) {
      if (!(error instanceof UnclearSentenceError)) throw error;
      problems.push(parts.length > 1 ? `In ${show(asWritten(partWords))}: ${error.message}` : error.message);
    }
  }

  if (parts.length === 0) problems.push('The sentence is empty.');
  if (problems.length > 0) throw new UnclearSentenceError(problems.join('\n'));
  return { rules: written, notes: [...said] };
}
