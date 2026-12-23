/**
 * Puts a check in front of the functions that run a tool.
 *
 * Agent frameworks call different functions on a tool, and each puts the
 * arguments in its own place. A rule about an argument only matches when every
 * one of those functions is checked and the arguments are read from where that
 * framework puts them.
 *
 * @module core/tool-functions
 */

import type { Logger } from '../utils/logger.js';

type Arguments = Record<string, unknown>;

export interface ToolCallInput {
  toolName: string;
  arguments: Arguments;
  /** Everything the framework passed to the function. */
  passed: unknown[];
}

export interface WrapToolOptions {
  /** Runs the tool when the call is allowed, and throws when it isn't. */
  check: (call: ToolCallInput, run: (approved: Arguments) => Promise<unknown>) => Promise<unknown>;
  /** True in the modes that never stop a tool. */
  onlyRecords: boolean;
  logger: Logger;
}

const FUNCTION_NAMES = ['func', 'invoke', 'handler', 'run', 'execute', 'call', '_call'];

/** Vercel AI SDK tools and hosted OpenAI tools that Veto never sees run. */
const PROVIDER_TOOL_TYPE = /^(provider|hosted)/;

function isObject(value: unknown): value is Arguments {
  return typeof value === 'object' && value !== null;
}

function isText(value: unknown): value is string {
  return typeof value === 'string' && value !== '';
}

function isProviderTool(tool: Arguments): boolean {
  return isText(tool.type) && PROVIDER_TOOL_TYPE.test(tool.type);
}

function findFunctionNames(tool: Arguments): string[] {
  return FUNCTION_NAMES.filter((name) => typeof tool[name] === 'function');
}

function hasFunctions(value: unknown): boolean {
  if (!isObject(value) || Array.isArray(value)) return false;

  for (let level: object | null = value; level && level !== Object.prototype; level = Object.getPrototypeOf(level)) {
    const properties = Object.entries(Object.getOwnPropertyDescriptors(level));
    if (properties.some(([name, property]) => name !== 'constructor' && typeof property.value === 'function')) {
      return true;
    }
  }
  return false;
}

function copyTool<T extends object>(tool: T): T {
  return Object.assign(Object.create(Object.getPrototypeOf(tool)), tool);
}

function parseJson(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

/** Mastra tools have an id where other tools have a name. */
export type NamedTool = { name: string } | { id: string };

/** The Vercel AI SDK keeps its tools in an object, and each key is a tool's name. */
export type ToolSet = Record<string, object>;

export function getToolName(tool: object): string | undefined {
  const source = tool as Arguments;
  // Vercel names a provider tool by its key, and gives it an id such as anthropic.bash_20250124.
  return [source.name, isProviderTool(source) ? undefined : source.id].find(isText);
}

function isToolSet(tools: object): tools is ToolSet {
  const values = Object.values(tools);
  return getToolName(tools) === undefined
    && findFunctionNames(tools as Arguments).length === 0
    && values.every((value) => isObject(value) && !Array.isArray(value))
    && values.some(hasFunctions);
}

/** Lists the tools in whatever protect() was given: one tool, a list or a tool set. */
export function listTools(input: object): NamedTool[] {
  if (Array.isArray(input)) return input;
  if (!isToolSet(input)) return [input as NamedTool];
  return Object.entries(input).map(([key, tool]) => (
    getToolName(tool) === undefined ? Object.assign(copyTool(tool), { name: key }) : tool as NamedTool
  ));
}

/** Returns the wrapped tools in the shape they came in. */
export function restoreShape(input: object, wrapped: NamedTool[]): object {
  if (Array.isArray(input)) return wrapped;
  if (!isToolSet(input)) return wrapped[0];
  return Object.fromEntries(Object.keys(input).map((key, index) => [key, wrapped[index]]));
}

interface ReadArguments {
  arguments: Arguments;
  /** What to pass on once Veto has approved the arguments. */
  pass: (approved: Arguments) => unknown[];
}

function readArguments(tool: Arguments, functionName: string, passed: unknown[]): ReadArguments {
  const [first, second] = passed;

  // LangChain agents pass the model's whole tool call, and LangChain takes the arguments out of it.
  if (functionName === 'invoke' && tool.lc_runnable === true && isObject(first) && first.type === 'tool_call') {
    const { args } = first;
    return isObject(args)
      ? { arguments: args, pass: (approved) => [{ ...first, args: approved }, ...passed.slice(1)] }
      : { arguments: { args: [args] }, pass: () => passed };
  }

  // OpenAI Agents passes its own context first, then the arguments as JSON.
  if (functionName === 'invoke' && tool.type === 'function' && typeof second === 'string') {
    const parsed = parseJson(second);
    return isObject(parsed)
      ? { arguments: parsed, pass: (approved) => [first, JSON.stringify(approved), ...passed.slice(2)] }
      : { arguments: { args: [second] }, pass: () => passed };
  }

  return isObject(first)
    ? { arguments: first, pass: (approved) => [approved, ...passed.slice(1)] }
    : { arguments: { args: passed }, pass: () => passed };
}

/** A tool without functions only describes one, and providers run their own tools. */
function canRunHere(tool: Arguments): boolean {
  if (findFunctionNames(tool).length > 0) return true;
  if (isProviderTool(tool)) return false;
  return hasFunctions(tool) || (getToolName(tool) === undefined && Object.values(tool).some(hasFunctions));
}

function describeUncheckedTool(tool: Arguments, canRun: boolean): string {
  const label = [tool.name, tool.id, tool.type].find(isText) ?? 'A tool you passed';
  if (!canRun) {
    return `${label} has no function to run, so Veto can't check it here. For MCP tools, use veto.wrapMCPTools(). `
      + 'For others, call veto.guard() before you run them.';
  }
  return getToolName(tool) === undefined
    ? 'Veto can\'t check a tool without a name, because rules go by name. '
      + 'Give it one, such as { name: "send_email", execute }.'
    : `Veto can't check ${label}, because it doesn't know which function runs it. Name that function execute, `
      + 'or leave the tool out and call veto.guard() before you run it.';
}

function describeType(value: unknown): string {
  if (Array.isArray(value)) return 'a list';
  if (typeof value === 'string') return 'text';
  return typeof value === 'object' ? 'an object' : `a ${typeof value}`;
}

/** Says why a call can't be checked, or nothing when it can. Rules go by a tool's name and its arguments' names. */
export function describeCallProblem(toolName: unknown, args: unknown): string | undefined {
  const example = 'Call veto.guard("tool_name", { ...arguments }).';
  if (toolName === undefined || toolName === null || (typeof toolName === 'string' && toolName.trim() === '')) {
    return `Veto can't check a call without a tool name. ${example}`;
  }
  if (typeof toolName !== 'string') {
    return `Veto can't check this call, because its tool name is ${describeType(toolName)} instead of text. ${example}`;
  }
  if (args !== undefined && args !== null && (typeof args !== 'object' || Array.isArray(args))) {
    return `Veto can't check ${toolName}, because its arguments are ${describeType(args)} instead of an object. `
      + 'If they came as JSON text, parse it first.';
  }
  return undefined;
}

/** Returns a copy of the tool that goes through the check, whichever function a framework calls. */
export function wrapToolFunctions<T extends object>(tool: T, { check, onlyRecords, logger }: WrapToolOptions): T {
  const source = tool as Arguments;
  const toolName = getToolName(tool);
  const functionNames = findFunctionNames(source);

  if (toolName === undefined || functionNames.length === 0) {
    const canRun = canRunHere(source);
    const problem = describeUncheckedTool(source, canRun);
    if (canRun && !onlyRecords) throw new Error(problem);
    logger.warn(problem);
    return tool;
  }

  const wrapped = copyTool(source);
  for (const functionName of functionNames) {
    const original = source[functionName] as (...passed: unknown[]) => unknown;
    wrapped[functionName] = async (...passed: unknown[]): Promise<unknown> => {
      const call = readArguments(source, functionName, passed);
      return check(
        { toolName, arguments: call.arguments, passed },
        async (approved) => original.apply(tool, call.pass(approved))
      );
    };
  }
  logger.debug('Tool wrapped', { name: toolName });
  return wrapped as T;
}
