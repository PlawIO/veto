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

import type { CallProgress, InnerCall, SchemaReader } from '../types/config.js';
import { generateToolCallId } from '../utils/id.js';
import type { Logger } from '../utils/logger.js';
import { copyArguments, isSameData, serializeArguments } from '../utils/tool-arguments.js';
import { denyLateChange } from './interceptor.js';
import { getSchemaReader } from './tool-schema.js';

type Arguments = Record<string, unknown>;

export interface ToolCallInput {
  toolName: string;
  arguments: Arguments;
  /** Everything the framework passed to the function. */
  passed: unknown[];
  /** The same for every function of the tool that the call goes through. */
  progress: CallProgress;
  inner?: InnerCall;
  /** Set when the framework still reads the arguments with the tool's schema. */
  readCall?: SchemaReader;
}

export interface ApprovedCall {
  callId: string;
  arguments: Arguments;
  /** Whether the arguments are still what was checked. The program can change them until the tool has them. */
  isCurrent: () => boolean;
  /** Returns what the caller may see of the tool's result, and throws when an output rule blocks it. */
  checkOutput: (output: unknown) => unknown;
}

export interface WrapToolOptions {
  /** Returns the call when it's allowed, and throws when it isn't. */
  check: (call: ToolCallInput) => Promise<ApprovedCall>;
  /** Whether a call with these plain values has to be refused, because they have no names that a rule could read. */
  needsNames: (toolName: string, values: unknown) => boolean;
  /** True in the modes that never stop a tool. */
  onlyRecords: boolean;
  logger: Logger;
}

const FUNCTION_NAMES = ['func', 'invoke', 'handler', 'run', 'execute', 'call', '_call', 'runAsync'];

/** LangChain and OpenAI Agents read the model's call with the tool's schema inside these. */
const READING_FUNCTIONS = ['invoke', 'call'];

type ToolFunction = (...passed: unknown[]) => unknown;

/** Functions that frameworks call around a tool, never to run it. */
const CALLBACK_NAME = /^(on[A-Z]|needsApproval$|toModelOutput$|isEnabled$)/;

/** Schemas have functions of their own, and none of them runs the tool. */
const SCHEMA_NAME = /schema$|^parameters$/i;

/** Vercel AI SDK tools and hosted OpenAI tools that Veto never sees run. */
const PROVIDER_TOOL_TYPE = /^(provider|hosted)/;

/** Google ADK marks every FunctionTool with this. */
const ADK_FUNCTION_TOOL = Symbol.for('google.adk.functionTool');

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

/**
 * Whether Google ADK wrote the tool's runAsync. That one converts the arguments and hands them to execute, which
 * Veto checks. A class of the app's own can replace it, or what it calls.
 */
function hasRunAsyncOfAdk(tool: Arguments): boolean {
  const kinds: Arguments[] = [];
  for (let kind = Object.getPrototypeOf(tool); kind && kind !== Object.prototype; kind = Object.getPrototypeOf(kind)) {
    kinds.push(kind);
  }
  // In ADK, FunctionTool extends BaseTool, which extends nothing.
  const functionTool = kinds.at(-2);
  return (tool as Record<symbol, unknown>)[ADK_FUNCTION_TOOL] === true
    && typeof tool.execute === 'function'
    && functionTool !== undefined
    && ['runAsync', 'invokeExecute'].every((name) => tool[name] === functionTool[name]);
}

/** The functions that do a tool's work. Its other functions may hand their arguments on to one of these, under other names. */
function findInnermostNames(tool: Arguments): string[] {
  const names = findFunctionNames(tool);
  // LangChain has nothing but the tool's schema between these two.
  if (names.includes('func')) return tool.lc_runnable === true ? ['func', 'invoke'] : ['func'];
  const first = ['handler', 'run', 'execute', 'call', '_call'].find((name) => names.includes(name));
  return first === undefined ? names : [first];
}

function hasFunctions(value: unknown): boolean {
  if (!isObject(value) || Array.isArray(value)) return false;

  for (let level: object | null = value; level && level !== Object.prototype; level = Object.getPrototypeOf(level)) {
    const names = Object.entries(Object.getOwnPropertyDescriptors(level))
      .flatMap(([name, property]) => (typeof property.value === 'function' ? name : []));
    if (names.some((name) => name !== 'constructor' && !CALLBACK_NAME.test(name))) return true;
  }
  return false;
}

export function copyTool<T extends object>(tool: T): T {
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

/** The entries of a tool set. An app can leave a tool out by setting its key to undefined. */
function listEntries(tools: object): Array<[string, object]> {
  return Object.entries(tools).filter(([, tool]) => tool !== undefined && tool !== null);
}

function isToolSet(tools: object): tools is ToolSet {
  const values: unknown[] = listEntries(tools).map(([, tool]) => tool);
  return getToolName(tools) === undefined
    && findFunctionNames(tools as Arguments).length === 0
    && values.every((value) => isObject(value) && !Array.isArray(value))
    && values.some(hasFunctions);
}

/** Lists the tools in whatever protect() was given: one tool, a list or a tool set. */
export function listTools(input: object): NamedTool[] {
  if (Array.isArray(input)) return input;
  if (!isToolSet(input)) return [input as NamedTool];
  return listEntries(input).map(([key, tool]) => (
    getToolName(tool) === undefined ? Object.assign(copyTool(tool), { name: key }) : tool as NamedTool
  ));
}

/**
 * The names that tools go by. In a tool set a tool can have its own name next to
 * its key: Mastra shows the model the key, and gives the tool an id. Rules may
 * use either one.
 */
export class ToolNames {
  private readonly keys = new Map<string, Set<string>>();

  add(toolName: string, key: string): void {
    this.keys.set(toolName, (this.keys.get(toolName) ?? new Set()).add(key));
  }

  /** The name a tool is called by, followed by any others. */
  of(toolName: string): string[] {
    return [toolName, ...(this.keys.get(toolName) ?? [])];
  }
}

/** The names of the tools in whatever protect() was given, and the keys of a tool set. */
export function listToolNames(input: object): string[] {
  const names = listTools(input).flatMap((tool) => getToolName(tool) ?? []);
  return Array.isArray(input) || !isToolSet(input) ? names : [...names, ...Object.keys(input)];
}

interface ToolWrapper {
  addToolKey(toolName: string, key: string): void;
  wrap(tools: NamedTool[]): NamedTool[];
}

/** Tells Veto about the tools in a tool set whose key isn't their name. */
export function addToolKeys(veto: Pick<ToolWrapper, 'addToolKey'>, tools: object): void {
  if (Array.isArray(tools) || !isToolSet(tools)) return;
  for (const [key, tool] of listEntries(tools)) {
    const name = getToolName(tool);
    if (name !== undefined && name !== key) veto.addToolKey(name, key);
  }
}

/** Wraps whatever protect() was given, and returns it in the shape it came in. */
export function wrapInput(veto: ToolWrapper, input: object): object {
  addToolKeys(veto, input);
  return restoreShape(input, veto.wrap(listTools(input)));
}

function restoreShape(input: object, wrapped: NamedTool[]): object {
  if (Array.isArray(input)) return wrapped;
  if (!isToolSet(input)) return wrapped[0];
  return Object.fromEntries(listEntries(input).map(([key], index) => [key, wrapped[index]]));
}

interface ReadArguments {
  arguments: Arguments;
  /** What to pass on once Veto has approved the arguments. */
  pass: (approved: Arguments) => unknown[];
  /** Plain values such as the one in run("rm -rf /"), and lists. They have no names for a rule to read. */
  unnamed?: unknown;
}

/** Reads a call that has the arguments under args, whatever they are. Veto refuses anything but an object. */
function readArgs(call: Arguments, others: unknown[]): ReadArguments {
  return {
    arguments: (call.args ?? {}) as Arguments,
    pass: (approved) => [{ ...call, args: approved }, ...others],
  };
}

export function readArguments(tool: Arguments, functionName: string, passed: unknown[]): ReadArguments {
  const [first, second] = passed;

  // LangChain agents pass the model's whole tool call, and LangChain takes the arguments out of it.
  if (functionName === 'invoke' && tool.lc_runnable === true && isObject(first) && first.type === 'tool_call') {
    return readArgs(first, passed.slice(1));
  }

  // LangChain gives plain text to a tool that takes one text, and calls that argument input.
  if (tool.lc_runnable === true && typeof first === 'string') {
    return { arguments: { input: first }, pass: (approved) => [approved.input, ...passed.slice(1)] };
  }

  // OpenAI Agents passes its own context first, then the arguments as JSON.
  if (functionName === 'invoke' && tool.type === 'function' && typeof second === 'string') {
    const parsed = parseJson(second);
    return isObject(parsed)
      ? { arguments: parsed, pass: (approved) => [first, JSON.stringify(approved), ...passed.slice(2)] }
      : { arguments: { args: [second] }, pass: () => passed, unnamed: second.trim() === '' ? undefined : second };
  }

  // Google ADK passes the arguments together with its own context.
  if (functionName === 'runAsync' && isObject(first) && 'args' in first) return readArgs(first, passed.slice(1));

  if (isObject(first) && !Array.isArray(first)) {
    return { arguments: first, pass: (approved) => [approved, ...passed.slice(1)] };
  }

  // A tool can take its arguments as JSON text. It gets its own text back unless Veto changed them.
  const parsed = typeof first === 'string' ? parseJson(first) : undefined;
  if (isObject(parsed) && !Array.isArray(parsed)) {
    const before = JSON.stringify(parsed);
    return {
      arguments: parsed,
      pass: (approved) => {
        const after = JSON.stringify(approved);
        return after === before ? passed : [after, ...passed.slice(1)];
      },
    };
  }

  // Frameworks pass their own context after the arguments, so only more plain values make this a list.
  const isList = passed.slice(1).some((value) => value !== undefined && (!isObject(value) || Array.isArray(value)));
  return {
    arguments: { args: passed },
    pass: (approved) => (Array.isArray(approved.args) ? approved.args : [approved, ...passed.slice(1)]),
    unnamed: isList ? passed : first,
  };
}

/** What a function of the tool was approved with. The program can change its own object while that function runs. */
interface OuterCall extends ApprovedCall {
  text: string | undefined;
  passed: unknown[];
  progress: CallProgress;
}

/** Whether a function hands on exactly what was approved, in whatever order. */
function isSameCall(outer: OuterCall, args: Arguments): boolean {
  if (outer.text === undefined) return false;
  const names = Object.keys(args);
  return outer.text === serializeArguments(args) || (
    names.length === Object.keys(outer.arguments).length
    && names.every((name) => name in outer.arguments && isSameData(outer.arguments[name], args[name]))
  );
}

function describeInnerCall(outer: OuterCall, call: ReadArguments): InnerCall {
  const [first, ...contexts] = outer.passed;
  if (isObject(first)) contexts.push(first.toolContext);
  const values = Object.values(outer.arguments);
  const isKnown = (value: unknown) => (
    value === undefined || contexts.includes(value) || values.some((other) => isSameData(other, value))
  );
  const hasLostNames = call.unnamed !== undefined;
  return {
    previousArguments: outer.arguments,
    hasLostNames,
    hasOnlyKnownValues: hasLostNames
      ? (call.arguments.args as unknown[]).every(isKnown)
      : Object.entries(call.arguments).every(([name, value]) => (
        name in outer.arguments ? isSameData(outer.arguments[name], value) : isKnown(value)
      )),
  };
}

/** A tool without functions only describes one, and providers run their own tools. */
function canRunHere(tool: Arguments): boolean {
  if (findFunctionNames(tool).length > 0) return true;
  if (isProviderTool(tool)) return false;
  return hasFunctions(tool)
    || Object.entries(tool).some(([name, value]) => !SCHEMA_NAME.test(name) && hasFunctions(value));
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
      + (typeof args === 'string' ? 'If they came as JSON text, parse it first. Otherwise pass' : 'Pass')
      + ' them with names, such as { path: "report.txt" }.';
  }
  return undefined;
}

function isGeneratorFunction(value: unknown): boolean {
  return Object.prototype.toString.call(value) === '[object AsyncGeneratorFunction]';
}

function isGenerator(value: unknown): value is AsyncGenerator<unknown> {
  return isObject(value) && typeof value.next === 'function' && Symbol.asyncIterator in value;
}

interface StartedCall {
  output: unknown;
  checkOutput: ApprovedCall['checkOutput'];
  /** Throws when the arguments changed since. A generator only reads them once someone asks for its first result. */
  confirm: () => void;
}

/** Passes each result on once it's checked, and the value the generator returns at the end. */
async function* checkEach(results: AsyncGenerator<unknown>, { checkOutput, confirm }: StartedCall): AsyncGenerator<unknown> {
  try {
    confirm();
    let step = await results.next();
    for (; step.done !== true; step = await results.next()) yield await checkOutput(step.value);
    return step.value === undefined ? undefined : await checkOutput(step.value);
  } finally {
    await results.return?.(undefined);
  }
}

/** Returns a copy of the tool that goes through the check, whichever function a framework calls. */
export function wrapToolFunctions<T extends object>(
  tool: T,
  { check, needsNames, onlyRecords, logger }: WrapToolOptions
): T {
  const source = tool as Arguments;
  const toolName = getToolName(tool);
  const functionNames = findFunctionNames(source)
    .filter((name) => name !== 'runAsync' || !hasRunAsyncOfAdk(source));

  if (toolName === undefined || functionNames.length === 0) {
    const canRun = canRunHere(source);
    const problem = describeUncheckedTool(source, canRun);
    if (canRun && !onlyRecords) throw new Error(problem);
    logger.warn(problem);
    return tool;
  }

  const wrapped = copyTool(source);
  const innermostNames = findInnermostNames(source);
  const readCall = getSchemaReader(source);

  const wrapFunction = (functionName: string, original: ToolFunction, outer?: OuterCall): ToolFunction => {
    const start = async (passed: unknown[]): Promise<StartedCall> => {
      const call = readArguments(source, functionName, passed);
      const progress = outer?.progress ?? { wrappedCallId: generateToolCallId(), rateLimits: new Map() };
      const isApproved = outer !== undefined && isSameCall(outer, call.arguments);
      const approved = isApproved
        ? { ...outer, arguments: call.arguments }
        : await checkCall(call, functionName, passed, progress, outer);
      if (!isApproved) stopUnless(approved.isCurrent, approved);

      // Nothing waits from here on, so the tool gets what was approved.
      const text = serializeArguments(approved.arguments);
      const confirm = () => stopUnless(() => text === serializeArguments(approved.arguments), approved);
      const self = innermostNames.includes(functionName) ? tool : viewWhileRunning({
        ...approved,
        arguments: text === undefined ? approved.arguments : JSON.parse(text) as Arguments,
        text,
        passed,
        progress,
      });
      // LangChain runs the app's callbacks before the tool. They can't change a copy.
      const handedOn = source.lc_runnable === true ? copyArguments(approved.arguments) : undefined;
      return {
        output: original.apply(self, call.pass(handedOn ?? approved.arguments)),
        checkOutput: approved.checkOutput,
        confirm,
      };
    };

    // The Vercel AI SDK shows each result of such a tool as it comes, and only when it gets a generator back.
    return isGeneratorFunction(original)
      ? async function* (...passed: unknown[]): AsyncGenerator<unknown> {
        const started = await start(passed);
        return yield* checkEach(started.output as AsyncGenerator<unknown>, started);
      }
      : async (...passed: unknown[]): Promise<unknown> => {
        const started = await start(passed);
        return isGenerator(started.output)
          ? checkEach(started.output, started)
          : await started.checkOutput(await started.output);
      };
  };

  const checkCall = async (
    call: ReadArguments,
    functionName: string,
    passed: unknown[],
    progress: CallProgress,
    outer?: OuterCall
  ): Promise<ApprovedCall> => {
    const isUnreadable = outer === undefined
      && call.unnamed !== undefined && call.unnamed !== null && needsNames(toolName, call.unnamed);
    return await check({
      toolName,
      // Veto refuses anything but an object, and says why.
      arguments: isUnreadable ? call.unnamed as Arguments : call.arguments,
      passed,
      progress,
      inner: outer && describeInnerCall(outer, call),
      readCall: READING_FUNCTIONS.includes(functionName) ? readCall : undefined,
    });
  };

  const stopUnless = (isCurrent: () => boolean, { callId }: ApprovedCall): void => {
    if (onlyRecords || isCurrent()) return;
    logger.warn('Tool call denied because its arguments changed after the check', { toolName, callId });
    throw denyLateChange(toolName, callId);
  };

  /** The tool as its own function sees it. The first function that calls is part of the same call, and any later one is a new call. */
  const viewWhileRunning = (call: OuterCall): object => {
    let outer: OuterCall | undefined = call;
    return new Proxy(wrapped, {
      get: (target, name, receiver) => {
        const value: unknown = Reflect.get(target, name, receiver);
        const original = originals.get(value);
        if (original === undefined) return value;
        return (...passed: unknown[]) => {
          const current = outer;
          outer = undefined;
          return wrapFunction(name as string, original, current)(...passed);
        };
      },
    });
  };

  const originals = new Map<unknown, ToolFunction>();
  for (const functionName of functionNames) {
    const original = source[functionName] as ToolFunction;
    wrapped[functionName] = wrapFunction(functionName, original);
    originals.set(wrapped[functionName], original);
  }
  logger.debug('Tool wrapped', { name: toolName });
  return wrapped as T;
}
