import { Veto } from './veto.js';
import type { OutputRule, Rule } from '../rules/types.js';
import type { ProtectOptions } from '../core/protect.js';
import { EMPTY_API_KEY_PROBLEM, isEmptyApiKey } from '../core/api-key.js';
import { listTools, restoreShape, type NamedTool, type ToolSet } from '../core/tool-functions.js';
export type { ProtectMode, ProtectOptions } from '../core/protect.js';

type ProtectInitSource = 'rules' | 'apiKey' | 'no-rules';

interface ProtectInitDecision {
  source: ProtectInitSource;
  rules: Rule[];
  outputRules: OutputRule[];
  /** What to tell someone whose options lead to no rules. */
  problem?: string;
}

const NO_RULES_PROBLEM = 'No rules were passed to protect(). This build of Veto, for browsers and Cloudflare Workers, '
  + "can't read rule files or policy packs. Pass your rules in code: protect(tools, { rules }).";

let _defaultInstance: Veto | null = null;
const _instanceCache = new Map<string, Veto>();
const _referenceIds = new WeakMap<object, string>();
let _nextReferenceId = 0;

function getReferenceId(value: object | undefined): string | undefined {
  if (!value) {
    return undefined;
  }

  const existing = _referenceIds.get(value);
  if (existing) {
    return existing;
  }

  const id = `ref_${_nextReferenceId++}`;
  _referenceIds.set(value, id);
  return id;
}

function stableSerialize(value: unknown): string {
  if (value === null || typeof value !== 'object') {
    return JSON.stringify(value);
  }

  if (Array.isArray(value)) {
    return `[${value.map((item) => stableSerialize(item)).join(',')}]`;
  }

  const entries = Object.entries(value as Record<string, unknown>)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([key, item]) => `${JSON.stringify(key)}:${stableSerialize(item)}`);

  return `{${entries.join(',')}}`;
}

function buildInitDecision<T extends NamedTool>(
  _tools: readonly T[],
  options: ProtectOptions
): ProtectInitDecision {
  if (options.rules) {
    return {
      source: 'rules',
      rules: options.rules,
      outputRules: [],
    };
  }

  if (options.apiKey?.trim()) {
    return {
      source: 'apiKey',
      rules: [],
      outputRules: [],
    };
  }

  return {
    source: 'no-rules',
    rules: [],
    outputRules: [],
    problem: isEmptyApiKey(options) ? EMPTY_API_KEY_PROBLEM : NO_RULES_PROBLEM,
  };
}

function createCacheKey(options: ProtectOptions, decision: ProtectInitDecision): string {
  return stableSerialize({
    source: decision.source,
    configDir: options.configDir,
    pack: options.pack,
    apiKey: options.apiKey,
    endpoint: options.endpoint,
    mode: options.mode,
    logLevel: options.logLevel,
    allowAllOnInitError: options.allowAllOnInitError,
    sessionId: options.sessionId,
    agentId: options.agentId,
    userId: options.userId,
    role: options.role,
    onApprovalRequiredId: getReferenceId(options.onApprovalRequired),
    rulesFingerprint: stableSerialize(decision.rules),
    outputRulesFingerprint: stableSerialize(decision.outputRules),
    budget: options.budget,
    costs: options.costs,
  });
}

function toRuntimeOptions(options: ProtectOptions) {
  return {
    mode: options.mode,
    logLevel: options.logLevel,
    sessionId: options.sessionId,
    agentId: options.agentId,
    userId: options.userId,
    role: options.role,
    apiKey: options.apiKey,
    endpoint: options.endpoint,
    onApprovalRequired: options.onApprovalRequired,
    budget: options.budget,
    costs: options.costs,
  };
}

function createAllowAllInstance(options: ProtectOptions): Veto {
  return Veto.fromRules({ ...toRuntimeOptions(options), rules: [], outputRules: [] });
}

function toInitError(error: unknown): Error {
  return error instanceof Error ? error : new Error(String(error));
}

function notifyInitError(options: ProtectOptions, error: Error): void {
  try {
    options.onInitError?.(error);
  } catch (callbackError) {
    void callbackError;
  }
}

function reportInitError(options: ProtectOptions, error: Error, allowAll: boolean): void {
  const message = allowAll
    ? 'UNSAFE Veto initialization fallback enabled; running in allow-all mode with no active policies'
    : 'Veto initialization failed; failing closed and refusing to run tools unprotected';
  const metadata = { error: error.message };

  notifyInitError(options, error);

  if (options.logger) {
    options.logger.warn(message, metadata);
    return;
  }

  if (options.logLevel !== 'silent') {
    console.warn(`[veto] ${message}: ${error.message}`);
  }
}

async function initializeVeto<T extends NamedTool>(tools: readonly T[], options: ProtectOptions): Promise<Veto> {
  const decision = buildInitDecision(tools, options);
  const cacheKey = createCacheKey(options, decision);

  const cached = _instanceCache.get(cacheKey);
  if (cached) {
    return cached;
  }

  let instance: Veto;

  try {
    if (decision.source === 'apiKey') {
      instance = await Veto.fromCloud({ ...toRuntimeOptions(options), apiKey: options.apiKey! });
    } else if (decision.problem) {
      instance = Veto.withoutRules(toRuntimeOptions(options), decision.problem);
    } else {
      instance = Veto.fromRules({
        ...toRuntimeOptions(options),
        rules: decision.rules,
        outputRules: decision.outputRules,
      });
    }

    if (instance.rulesLoadError) {
      const rulesError = new Error(instance.rulesLoadError);
      if (options.allowAllOnInitError === true) throw rulesError;
      notifyInitError(options, rulesError);
      options.logger?.warn(rulesError.message);
    }
  } catch (error) {
    const initError = toInitError(error);
    reportInitError(options, initError, options.allowAllOnInitError === true);
    if (options.allowAllOnInitError !== true) {
      throw initError;
    }
    instance = createAllowAllInstance(options);
  }

  _instanceCache.set(cacheKey, instance);

  return instance;
}

export async function protect<T extends NamedTool>(
  tools: T[],
  options?: ProtectOptions
): Promise<T[]>;
export async function protect<T extends NamedTool>(
  tool: T,
  options?: ProtectOptions
): Promise<T>;
export async function protect<T extends ToolSet>(
  tools: T,
  options?: ProtectOptions
): Promise<T>;
export async function protect(
  input: object,
  options?: ProtectOptions
): Promise<object> {
  const tools = listTools(input);
  if (options === undefined && _defaultInstance) {
    return restoreShape(input, _defaultInstance.wrap(tools));
  }

  const normalizedOptions = options ?? {};
  const instance = await initializeVeto(tools, normalizedOptions);

  if (options === undefined) {
    _defaultInstance = instance;
  }

  return restoreShape(input, instance.wrap(tools));
}

export function __resetProtectCacheForTests(): void {
  _defaultInstance = null;
  _instanceCache.clear();
}
