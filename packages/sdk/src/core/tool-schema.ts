/**
 * Reads a call the way a tool's framework does right before the tool runs.
 *
 * LangChain and OpenAI Agents read each call with the tool's schema, after the
 * last moment where Veto can stop it. That fills in defaults, and in LangChain
 * it can also convert values. Rules have to see what the tool gets.
 *
 * @module core/tool-schema
 */

import type { ReadCall, SchemaReader } from '../types/config.js';
import { copyArguments, isPlainData, isSameData } from '../utils/tool-arguments.js';

type Arguments = Record<string, unknown>;
type Choose = (written: unknown, read: unknown) => unknown;

/** The part of a Zod schema that Veto uses. Standard Schema describes the second function. */
interface Schema {
  safeParseAsync?: (value: unknown) => Promise<{ success: boolean; data?: unknown }>;
  '~standard'?: { validate: (value: unknown) => unknown };
}

function isRecord(value: unknown): value is Arguments {
  return typeof value === 'object' && value !== null
    && [Object.prototype, null].includes(Object.getPrototypeOf(value) as object | null);
}

/** Adds what the schema filled in. `choose` picks a value where the model wrote one too. */
function merge(written: unknown, read: unknown, choose: Choose): unknown {
  if (Array.isArray(written) && Array.isArray(read) && written.length === read.length) {
    return written.map((item, index) => merge(item, read[index], choose));
  }
  if (!isRecord(written) || !isRecord(read)) return choose(written, read);
  const added = Object.entries(read).map(([name, value]) => [
    name,
    Object.hasOwn(written, name) ? merge(written[name], value, choose) : value,
  ]);
  return { ...written, ...Object.fromEntries(added) };
}

const keepWritten: Choose = (written) => written;

/** What isn't plain data, such as a date, stays as the model wrote it, so that rules can compare it. */
const takeConverted: Choose = (written, read) => (typeof read !== 'bigint' && isPlainData(read) ? read : written);

function getParser(tool: Arguments): Schema | undefined {
  const { lc_runnable: isLangChain, schema } = tool;
  // LangChain hands on what the model wrote when the schema is JSON.
  const isParser = isLangChain === true && typeof schema === 'object' && schema !== null
    && ('safeParseAsync' in schema || '~standard' in schema);
  return isParser ? schema as Schema : undefined;
}

async function parse(schema: Schema, call: Arguments): Promise<unknown> {
  if (schema.safeParseAsync) return (await schema.safeParseAsync(call)).data;
  const result = await schema['~standard']?.validate(call);
  return isRecord(result) ? result.value : undefined;
}

/** Adds the defaults in a JSON schema, which is what OpenAI Agents makes of a Zod schema. */
function addDefaults(schema: unknown, written: unknown): unknown {
  if (!isRecord(schema) || !isRecord(schema.properties) || !isRecord(written)) return written;
  const filled = { ...written };
  for (const [name, property] of Object.entries(schema.properties)) {
    if (Object.hasOwn(written, name)) filled[name] = addDefaults(property, written[name]);
    else if (isRecord(property) && 'default' in property) filled[name] = property.default;
  }
  return filled;
}

/** Returns what the framework makes of a call, or undefined when it hands on what the model wrote. */
export function getSchemaReader(tool: unknown): SchemaReader | undefined {
  const { type, parameters } = (tool ?? {}) as Arguments;
  const parser = getParser((tool ?? {}) as Arguments);
  if (!parser && (type !== 'function' || !isRecord(parameters))) return undefined;

  return async (passed): Promise<ReadCall | undefined> => {
    // The program can change its own object meanwhile, and a function of the schema can write into the call.
    const [written, call] = [copyArguments(passed) ?? passed, copyArguments(passed) ?? passed];
    let read: unknown;
    try {
      read = parser ? await parse(parser, call) : addDefaults(parameters, call);
    } catch {
      // The framework refuses this call as well.
      return undefined;
    }
    if (!isRecord(written) || !isRecord(read)) return undefined;
    const filled = merge(written, read, keepWritten) as Arguments;
    const converted = merge(written, read, takeConverted) as Arguments;
    if (!isSameData(filled, converted)) return { converted, filled };
    return isSameData(written, filled) ? undefined : { converted: filled, filled };
  };
}
