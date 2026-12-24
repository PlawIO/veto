/**
 * Finds what stops a rule from being enforced as written.
 *
 * Every rule passes through here before an engine uses it, whether it comes from
 * a file, from code or from a server. Rule files are checked against the policy
 * schema. Rules from code and servers may carry fields of their own, so only the
 * fields that decide whether a rule applies are checked. Both then get the checks
 * a schema can't express, such as a pattern that doesn't compile: without them
 * the condition never matches and the rule is off without anyone noticing.
 *
 * @module rules/rule-problems
 */

import { compile } from '../compiler/index.js';
import { isSemanticOutputRule } from '../core/output-rule-detectors.js';
import { isUnreadableNumber } from '../deterministic/numbers.js';
import { isSafePattern } from '../deterministic/regex-safety.js';
import type { Logger } from '../utils/logger.js';
import { show } from '../utils/show.js';
import { createSafeRegex, evaluateTimeWindow, resolveFieldPath } from './condition-evaluator.js';
import { POLICY_IR_V1_SCHEMA } from './policy-ir-schema.js';
import { isConditionValueRef, type OutputRule, type Rule } from './types.js';

type JsonObject = Record<string, unknown>;
type Path = ReadonlyArray<string | number>;

interface Problem {
  path: Path;
  text: string;
}

export interface RuleProblems {
  /** What makes rules unusable wherever they are checked. One sentence each. */
  problems: string[];
  /** What Veto's own engine can't apply. A server or a model that gets the rules may still understand them. */
  localProblems: string[];
  /** True when something isn't written the way the schema says. */
  isMalformed: boolean;
}

/** The JSON Schema keywords the policy schema uses. */
interface Schema {
  readonly $ref?: string;
  readonly type?: string;
  readonly const?: unknown;
  readonly enum?: readonly unknown[];
  readonly minLength?: number;
  readonly minimum?: number;
  readonly exclusiveMinimum?: number;
  readonly pattern?: string;
  readonly items?: Schema;
  readonly required?: readonly string[];
  readonly properties?: Readonly<Record<string, Schema>>;
  readonly additionalProperties?: boolean | Schema;
  readonly allOf?: readonly Schema[];
  readonly anyOf?: readonly Schema[];
  readonly oneOf?: readonly Schema[];
  readonly if?: Schema;
  readonly then?: Schema;
  readonly else?: Schema;
}

const SCHEMA = POLICY_IR_V1_SCHEMA as unknown as Schema;
const DEFINITIONS = POLICY_IR_V1_SCHEMA.$defs as unknown as Record<string, Schema>;

const TYPE_NAMES: Record<string, string> = {
  array: 'a list',
  boolean: 'true or false',
  integer: 'a whole number',
  number: 'a number',
  object: 'a group of settings',
  string: 'text',
};

/** The fields that decide whether a rule applies and what it does. */
const DECIDING_FIELDS = [
  'action',
  'tools',
  'agents',
  'conditions',
  'condition_groups',
  'blocked_by',
  'requires',
  'rate_limits',
  'payment',
  'output_conditions',
  'output_condition_groups',
  'unless',
];

const NUMBER_OPERATORS = new Set([
  'greater_than',
  'greater_than_or_equal',
  'less_than',
  'less_than_or_equal',
]);
const LIST_OPERATORS = new Set(['in', 'not_in']);
const FEED_OPERATORS = new Set(['in', 'not_in', 'contains', 'not_contains']);

function isObject(value: unknown): value is JsonObject {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function hasOwn(value: object, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(value, key);
}

function hasExpression(condition: unknown): condition is { expression: string } {
  return isObject(condition) && typeof condition.expression === 'string' && condition.expression !== '';
}

function hasType(type: string, value: unknown): boolean {
  switch (type) {
    case 'array':
      return Array.isArray(value);
    case 'object':
      return isObject(value);
    case 'number':
      return typeof value === 'number' && Number.isFinite(value);
    case 'integer':
      return Number.isInteger(value);
    default:
      return typeof value === type;
  }
}

function oneOfWords(values: readonly unknown[]): string {
  const words = values.map(String);
  return words.length < 2 ? words.join('') : `${words.slice(0, -1).join(', ')} or ${words[words.length - 1]}`;
}

function describeVersion(value: unknown): string {
  if (value === undefined) return 'is missing. Add version: "1.0" at the top of the file.';
  if (value === 1) return 'needs quotes. Write version: "1.0".';
  return `is ${show(value)}. This version of Veto reads version: "1.0".`;
}

function describeWrongType(type: string, value: unknown, path: Path): string {
  const isRuleList = path.length === 1 && (path[0] === 'rules' || path[0] === 'output_rules');
  if (isRuleList && value === null) {
    return 'has nothing under it. Add a rule, or write rules: [] if you want none.';
  }
  if (isRuleList) return 'must be a list. Start each rule with a dash.';
  return `must be ${TYPE_NAMES[type] ?? type}. It's ${show(value)}.`;
}

function describeUnknownField(key: string, known: readonly string[]): string {
  const meant = key.length > 2
    ? known.find((name) => name.startsWith(key) || key.startsWith(name))
    : undefined;
  return `isn't a field Veto knows.${meant ? ` Did you mean "${meant}"?` : ''}`;
}

function check(schema: Schema, value: unknown, path: Path, fromCode: boolean): Problem[] {
  if (schema.$ref !== undefined) {
    const name = schema.$ref.slice('#/$defs/'.length);
    if (name === 'Condition' && hasExpression(value)) {
      return fromCode
        ? []
        : [{ path: [...path, 'expression'], text: "doesn't work in a rule file. Use field, operator and value instead." }];
    }
    return check(DEFINITIONS[name], value, path, fromCode);
  }

  if (schema.const !== undefined && value !== schema.const) {
    return [{ path, text: path[0] === 'version' ? describeVersion(value) : `must be ${show(schema.const)}.` }];
  }
  if (schema.enum && !schema.enum.includes(value)) {
    return [{ path, text: `is ${show(value)}. Use ${oneOfWords(schema.enum)}.` }];
  }
  if (schema.type !== undefined && !hasType(schema.type, value)) {
    return [{ path, text: describeWrongType(schema.type, value, path) }];
  }

  const problems: Problem[] = [];

  if (typeof value === 'number') {
    if (schema.minimum !== undefined && value < schema.minimum) {
      problems.push({ path, text: `must be ${schema.minimum} or more. It's ${value}.` });
    }
    if (schema.exclusiveMinimum !== undefined && value <= schema.exclusiveMinimum) {
      problems.push({ path, text: `must be more than ${schema.exclusiveMinimum}. It's ${value}.` });
    }
  }

  if (typeof value === 'string') {
    if (value.length < (schema.minLength ?? 0)) problems.push({ path, text: 'is empty.' });
    if (schema.pattern !== undefined && !new RegExp(schema.pattern, 'u').test(value)) {
      problems.push({ path, text: `isn't written the way Veto reads it. It's ${show(value)}.` });
    }
  }

  if (Array.isArray(value) && schema.items) {
    const items = schema.items;
    problems.push(...value.flatMap((item, index) => check(items, item, [...path, index], fromCode)));
  }

  if (isObject(value)) {
    const properties = schema.properties ?? {};
    for (const key of schema.required ?? []) {
      if (value[key] === undefined) {
        const at = [...path, key];
        problems.push({ path: at, text: at[0] === 'version' ? describeVersion(undefined) : 'is missing.' });
      }
    }
    for (const [key, item] of Object.entries(value)) {
      if (item === undefined) continue;
      if (hasOwn(properties, key)) {
        problems.push(...check(properties[key], item, [...path, key], fromCode));
      } else if (schema.additionalProperties === false && !fromCode) {
        problems.push({ path: [...path, key], text: describeUnknownField(key, Object.keys(properties)) });
      } else if (typeof schema.additionalProperties === 'object') {
        problems.push(...check(schema.additionalProperties, item, [...path, key], fromCode));
      }
    }
  }

  const fits = (option: Schema): boolean => check(option, value, path, fromCode).length === 0;

  for (const part of schema.allOf ?? []) {
    problems.push(...check(part, value, path, fromCode));
  }
  if (schema.if) {
    const next = fits(schema.if) ? schema.then : schema.else;
    if (next) problems.push(...check(next, value, path, fromCode));
  }
  if (schema.anyOf && !schema.anyOf.some(fits)) {
    problems.push({
      path,
      text: path.length === 0
        ? 'There are no rules in this file. Put them under rules:, or write rules: [] if you want none.'
        : describeTimeWindow(value),
    });
  }
  if (schema.oneOf && schema.oneOf.filter(fits).length !== 1) {
    problems.push({ path, text: 'must be a list of agent names, or not: with a list of them.' });
  }

  return problems;
}

function describeTimeWindow(value: unknown): string {
  if (isObject(value) && evaluateTimeWindow(new Date(), { ...value, timezone: 'UTC' })) {
    return `has the time zone ${show(value.timezone)}, which Veto doesn't know.`;
  }
  return 'must be a time window such as { start: "09:00", end: "17:00", timezone: "Europe/Istanbul" }.'
    + ` It's ${show(value)}.`;
}

function checkConditionValue(operator: unknown, value: unknown): string | undefined {
  const forOperator = `when the operator is "${String(operator)}". It's ${show(value)}.`;

  if (isConditionValueRef(value)) {
    return FEED_OPERATORS.has(String(operator))
      ? undefined
      : `can only be a feed when the operator is ${oneOfWords([...FEED_OPERATORS])}.`;
  }
  if (NUMBER_OPERATORS.has(String(operator))) {
    return hasType('number', value) ? undefined : `must be a number, without quotes, ${forOperator}`;
  }
  if (LIST_OPERATORS.has(String(operator))) {
    return Array.isArray(value) ? undefined : `must be a list ${forOperator}`;
  }

  switch (operator) {
    case 'equals':
      return value !== null && typeof value === 'object'
        ? `must be a single value ${forOperator} To compare with a list, use "in".`
        : undefined;
    case 'starts_with':
    case 'ends_with':
      return typeof value === 'string' ? undefined : `must be text ${forOperator}`;
    case 'length_greater_than':
      return Number.isNaN(Number(value)) ? `must be a number ${forOperator}` : undefined;
    case 'within_hours':
    case 'outside_hours':
      return evaluateTimeWindow(new Date(), value) ? undefined : describeTimeWindow(value);
    case 'matches':
      if (typeof value !== 'string') return `must be text ${forOperator}`;
      if (createSafeRegex(value, 'i')) return undefined;
      return isSafePattern(value)
        ? `isn't a valid pattern: ${show(value)}.`
        : `is a pattern that could take too long to check, so Veto won't run it: ${show(value)}.`;
    default:
      return undefined;
  }
}

function checkCondition(condition: JsonObject, path: Path): Problem[] {
  if (hasExpression(condition)) {
    try {
      compile(condition.expression);
      return [];
    } catch (error) {
      const why = error instanceof Error ? error.message : String(error);
      return [{ path: [...path, 'expression'], text: `can't be read: ${why}` }];
    }
  }

  const { value } = condition;
  if (isConditionValueRef(value)) {
    const shape = check(DEFINITIONS[value.kind === 'feed' ? 'FeedRef' : 'PipelineRef'], value, [...path, 'value'], true);
    if (shape.length > 0) return shape;
  }
  const text = checkConditionValue(condition.operator, value);
  return text ? [{ path: [...path, 'value'], text }] : [];
}

function checkConditions(owner: JsonObject, path: Path): Problem[] {
  const inList = (conditions: unknown, at: Path): Problem[] => Array.isArray(conditions)
    ? conditions.flatMap((condition, index) => checkCondition(condition as JsonObject, [...at, index]))
    : [];
  const inEach = (field: string, visit: (item: unknown, at: Path) => Problem[]): Problem[] => {
    const items = owner[field];
    return Array.isArray(items) ? items.flatMap((item, index) => visit(item, [...path, field, index])) : [];
  };

  return [
    ...['conditions', 'output_conditions', 'unless'].flatMap((field) => inList(owner[field], [...path, field])),
    ...['condition_groups', 'output_condition_groups'].flatMap((field) => inEach(field, inList)),
    ...['blocked_by', 'requires'].flatMap((field) =>
      inEach(field, (call, at) => checkConditions(call as JsonObject, at))),
  ];
}

/** A pattern in place of a name looks like it covers many tools or agents, and covers none. */
function checkNames(rule: JsonObject, path: Path): Problem[] {
  if (rule.enabled === false) return [];

  return [['tools', 'tool'], ['agents', 'agent']].flatMap(([field, kind]) => {
    const names = rule[field];
    return !Array.isArray(names) ? [] : names.flatMap((name, index) => String(name).includes('*')
      ? [{
          path: [...path, field, index],
          text: `is ${show(name)}. Veto matches ${kind} names exactly, so leave ${field} out to cover every ${kind}.`,
        }]
      : []);
  });
}

/** Checks what the schema can't: that an enabled rule is able to match and to act. */
function checkMeaning(rule: JsonObject, path: Path): Problem[] {
  if (rule.enabled === false) return [];

  const problems = checkConditions(rule, path);
  if (rule.action === 'redact' && !isSemanticOutputRule(rule as unknown as OutputRule)) {
    const conditions = [rule.output_conditions, rule.output_condition_groups].flat(2) as Array<JsonObject | undefined>;
    if (!conditions.some((condition) => condition?.operator === 'matches')) {
      problems.push({
        path,
        text: 'A redact rule needs a condition with the operator "matches" to know what to remove.',
      });
    }
  }
  return problems;
}

function describe({ path, text }: Problem, policy: JsonObject): string {
  const [list, index] = path;
  let label = '';
  let field = path;

  if ((list === 'rules' || list === 'output_rules') && typeof index === 'number') {
    const rule = (policy[list] as unknown[])[index];
    const id = isObject(rule) ? rule.id ?? rule.name : undefined;
    label = `${list === 'rules' ? 'rule' : 'output rule'} ${id === undefined ? index + 1 : show(String(id))}: `;
    field = path.slice(2);
  }

  const name = field
    .map((part, position) => typeof part === 'number' ? `[${part}]` : `${position > 0 ? '.' : ''}${part}`)
    .join('');
  return `${label}${name ? `"${name}" ` : ''}${text}`;
}

/** What a field such as "role" reads from the call's surroundings. Any other short name is an argument. */
const CONTEXT_NAMES = new Set([
  'tool_name', 'session_id', 'agent_id', 'user_id', 'role', 'context', 'custom', 'market', 'budget', 'portfolio',
]);

/** Whether a rule that can stop one of these tools reads an argument by its name. */
export function readsArgumentNames(rules: readonly Rule[]): boolean {
  return rules.some(({ action, tools, conditions, condition_groups: groups }) => (
    Boolean(tools?.length)
    && ['block', 'require_approval', 'require_payment'].includes(action)
    && [...(conditions ?? []), ...(groups ?? []).flat()].some(({ field, expression }) => {
      if (expression) return /\barguments\.(?!args\b)/.test(expression);
      const [first, name] = (field ?? '').split('.');
      if (first === 'arguments') return name !== undefined && name !== 'args';
      return first !== '' && first !== 'args' && !CONTEXT_NAMES.has(first);
    })
  ));
}

/** Why a rule stops a call, naming the argument when it counted as past a limit because it isn't a number. */
export function describeMatch(rule: Rule, context: Record<string, unknown>): string {
  const reason = rule.description ?? `Matched rule: ${rule.name}`;

  for (const { field, operator, reference } of [...(rule.conditions ?? []), ...(rule.condition_groups ?? []).flat()]) {
    const compared = operator === 'percent_of' ? [field, reference] : NUMBER_OPERATORS.has(String(operator)) ? [field] : [];
    for (const name of compared) {
      const value = name ? resolveFieldPath(name, context) : undefined;
      if (!isUnreadableNumber(value)) continue;
      const problem = typeof value === 'string' ? `is ${show(value)}, which Veto can't read as a number` : "isn't a number";
      return `${reason} (${name} ${problem})`;
    }
  }
  return reason;
}

/** The reason every call is refused while rules can't be used, or undefined when they can. */
export function describeLoadError(problems: readonly string[]): string | undefined {
  if (problems.length === 0) return undefined;

  const rest = problems.length - 1;
  const more = rest === 0 ? '' : ` There ${rest === 1 ? 'is 1 more problem' : `are ${rest} more problems`} in the startup log.`;
  return `Veto couldn't load its rules. ${problems[0]}${more}`;
}

/** Logs every problem and what it means for tool calls in this mode. */
export function reportLoadError(problems: readonly string[], mode: 'strict' | 'log' | 'shadow', logger: Logger): void {
  if (problems.length === 0) return;

  const effect = mode === 'log' || mode === 'shadow'
    ? `tool calls run unchecked in ${mode} mode`
    : 'it will refuse every tool call';
  logger.error(`Veto couldn't load its rules, so ${effect} until this is fixed:`);
  for (const problem of problems) logger.error(problem);
}

/** Adds what the schema can't check to what it found. Output rules always run on this machine. */
function withMeaning(policy: JsonObject, found: Problem[]): RuleProblems {
  const malformed = new Set(found.map(({ path }) => path.slice(0, 2).join('/')));
  const checkList = (list: string, checkRule: (rule: JsonObject, path: Path) => Problem[]): Problem[] => {
    const rules = policy[list];
    return Array.isArray(rules)
      ? rules.flatMap((rule, index) => malformed.has(`${list}/${index}`) ? [] : checkRule(rule, [list, index]))
      : [];
  };

  return {
    problems: [
      ...found,
      ...checkList('rules', checkNames),
      ...checkList('output_rules', checkNames),
      ...checkList('output_rules', checkMeaning),
    ].map((problem) => describe(problem, policy)),
    localProblems: checkList('rules', checkMeaning).map((problem) => describe(problem, policy)),
    isMalformed: found.length > 0,
  };
}

/** Checks a parsed rule file that has a version. */
export function findPolicyProblems(policy: JsonObject): RuleProblems {
  return withMeaning(policy, check(SCHEMA, policy, [], false));
}

/** Checks rules that come without a versioned file around them. */
export function findRuleProblems(rules: unknown, outputRules: unknown = []): RuleProblems {
  const policy: JsonObject = { rules, output_rules: outputRules };

  return withMeaning(policy, ['rules', 'output_rules'].flatMap((list): Problem[] => {
    const items = policy[list];
    if (!Array.isArray(items)) return [{ path: [list], text: 'must be a list of rules.' }];

    const fields = DEFINITIONS[list === 'rules' ? 'Rule' : 'OutputRule'].properties ?? {};
    return items.flatMap((rule: unknown, index) => {
      const path = [list, index];
      if (!isObject(rule)) return [{ path, text: 'must be a rule with an action.' }];
      if (rule.enabled === false) return [];

      return DECIDING_FIELDS
        .filter((field) => hasOwn(fields, field) && (field === 'action' || (rule[field] ?? null) !== null))
        .flatMap((field) => rule[field] === undefined
          ? [{ path: [...path, field], text: 'is missing.' }]
          : check(fields[field], rule[field], [...path, field], true));
    });
  }));
}

/** Leaves out the rules that can't be used. Log and shadow modes still go by the others. */
export function keepUsableRules(rules: unknown, outputRules: unknown): { rules: Rule[]; outputRules: OutputRule[] } {
  const keep = <T>(items: unknown, find: (item: unknown) => RuleProblems): T[] => (
    Array.isArray(items) ? items.filter((item) => find(item).problems.length === 0) as T[] : []
  );
  return {
    rules: keep<Rule>(rules, (rule) => findRuleProblems([rule])),
    outputRules: keep<OutputRule>(outputRules, (rule) => findRuleProblems([], [rule])),
  };
}

/** Checks rules that Veto's own engine is going to apply. */
export function findLocalRuleProblems(rules: unknown, outputRules?: unknown): string[] {
  const { problems, localProblems } = findRuleProblems(rules, outputRules);
  return [...problems, ...localProblems];
}

const STOPPING_ACTIONS: readonly unknown[] = ['block', 'require_approval', 'require_payment'];

/** The settings in a policy that the schema accepts and no engine applies, with what to use instead. */
function listUnappliedSettings({ economic, sessionConstraints, settings }: JsonObject): Map<string, string> {
  const found = new Map<string, string>();
  if (economic !== undefined) {
    found.set('economic', 'To cap spending, set budget and costs in veto.config.yaml.');
  }
  if (sessionConstraints !== undefined) {
    found.set('sessionConstraints', 'To limit how often a tool runs, use rate_limits on a rule.');
  }
  if (isObject(settings) && STOPPING_ACTIONS.includes(settings.default_action)) {
    found.set(
      'settings.default_action',
      'To block calls that match no rule, add a block rule with the condition'
        + ' { field: tool_name, operator: not_in, value: [the tools you allow] }.'
    );
  }
  return found;
}

/**
 * Finds settings that do nothing although whoever wrote them expects them to stop
 * calls. Built-in policy packs have some as well. Nobody can edit those, so they
 * are listed apart.
 */
export function findUnappliedSettings(
  document: JsonObject,
  withPack: JsonObject = document
): { own: string[]; fromPack: string[] } {
  const own = listUnappliedSettings(document);
  return {
    own: [...own].map(([name, instead]) => `"${name}" does nothing in a rule file, so remove it. ${instead}`),
    fromPack: [...listUnappliedSettings(withPack)]
      .filter(([name]) => !own.has(name))
      .map(([name, instead]) => `Policy pack ${String(withPack.extends)}: "${name}" does nothing in a rule file. ${instead}`),
  };
}
