import { lstatSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { resolve } from 'node:path';
import type { Rule, OutputRule } from '../rules/types.js';
import { normalizePolicyPackName, resolveBuiltInPolicyPackPath } from '../rules/policy-packs.js';
import { findUnappliedSettings } from '../rules/rule-problems.js';
import type { LogLevel, StreamLogMode, ValidationContext } from '../types/config.js';
import { EMPTY_API_KEY_PROBLEM, isEmptyApiKey } from './api-key.js';
import type { BudgetConfig, ToolCostMap } from './budget.js';
import { getToolName, listTools, restoreShape, type NamedTool, type ToolSet } from './tool-functions.js';
import { collectHeuristicPacksForToolNames } from './tool-pack-heuristics.js';
import { Veto, type VetoMode } from './veto.js';
import type { IdentityPolicyConfig } from '../identity/spiffe.js';

export type ProtectMode = VetoMode;

const require = createRequire(import.meta.url);

function loadYamlParser(): (content: string) => unknown {
  try {
    const yaml = require('yaml') as { parse: (content: string) => unknown };
    return yaml.parse;
  } catch (error) {
    const cause = error instanceof Error ? error : undefined;
    throw new Error(
      'The `yaml` package is required for protect() policy packs and YAML projects. Install it with `npm install yaml`, or pass inline rules to `protect(..., { rules })`.',
      { cause }
    );
  }
}

export interface ProtectOptions {
  // Policy source (pick one, auto-detected if omitted)
  configDir?: string;
  pack?: string;
  rules?: Rule[];
  apiKey?: string;
  endpoint?: string;

  // Behavior
  mode?: ProtectMode;
  logLevel?: LogLevel;
  stream?: boolean;
  streamMode?: StreamLogMode;
  /**
   * UNSAFE: if Veto initialization fails or the rules can't be used, continue with no active policies.
   * Defaults to fail-closed so tools are not accidentally run unprotected.
   */
  allowAllOnInitError?: boolean;

  // Tracking
  sessionId?: string;
  agentId?: string;
  userId?: string;
  role?: string;
  policy?: {
    identity?: IdentityPolicyConfig;
  };
  identity?: IdentityPolicyConfig;

  // Callbacks
  onApprovalRequired?: (context: ValidationContext, approvalId: string) => void | Promise<void>;
  /** Called when Veto can't start, or starts without usable rules and so refuses every call. */
  onInitError?: (error: Error) => void;

  // Logging
  logger?: { warn: (msg: string, meta?: Record<string, unknown>) => void };

  // Budget
  budget?: BudgetConfig;
  costs?: ToolCostMap;
}

type ProtectInitSource =
  | 'rules'
  | 'apiKey'
  | 'empty-api-key'
  | 'endpoint'
  | 'configDir'
  | 'local'
  | 'pack'
  | 'heuristic'
  | 'safe-defaults'
  | 'allow-all';

interface InlineRulesData {
  rules: Rule[];
  outputRules: OutputRule[];
  packs: string[];
  /** What the packs set that Veto doesn't apply. */
  warnings?: string[];
}

interface ProtectInitDecision {
  source: ProtectInitSource;
  inlineRules?: InlineRulesData;
}

interface DefaultInstanceState {
  instance: Veto;
  source: ProtectInitSource;
  cwd: string;
}

let _defaultInstance: DefaultInstanceState | null = null;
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

function canReuseDefaultInstance(state: DefaultInstanceState | null): state is DefaultInstanceState {
  return state !== null
    && state.source === 'local'
    && state.cwd === process.cwd();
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

function collectHeuristicPacks<T extends NamedTool>(tools: readonly T[]): string[] {
  return collectHeuristicPacksForToolNames(tools.flatMap((tool) => getToolName(tool) ?? []));
}

/**
 * A veto/ config or rules folder means the project has its own rules, even when
 * they can't be used. Veto.init() then says what's wrong with them.
 */
function hasLocalPolicyProject(): boolean {
  return ['veto/veto.config.yaml', 'veto/rules'].some((path) => {
    try {
      return lstatSync(resolve(path), { throwIfNoEntry: false }) !== undefined;
    } catch {
      return true;
    }
  });
}

function readPolicyPack(
  packName: string
): { rules: Rule[]; outputRules: OutputRule[]; normalizedPack: string; warnings: string[] } {
  const normalizedPack = normalizePolicyPackName(packName);
  const path = resolveBuiltInPolicyPackPath(normalizedPack);
  const raw = readFileSync(path, 'utf-8');
  const parseYaml = loadYamlParser();
  const parsed = parseYaml(raw);

  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error(`Policy pack "${normalizedPack}" is not a YAML object`);
  }

  const parsedRecord = parsed as Record<string, unknown>;
  const rules = Array.isArray(parsedRecord.rules)
    ? parsedRecord.rules as Rule[]
    : [];

  const outputRulesRaw = parsedRecord.output_rules;
  const outputRules = Array.isArray(outputRulesRaw)
    ? outputRulesRaw as OutputRule[]
    : [];

  return {
    rules,
    outputRules,
    normalizedPack,
    warnings: findUnappliedSettings({}, { ...parsedRecord, extends: normalizedPack }).fromPack,
  };
}

function loadInlineRulesFromPacks(packNames: readonly string[]): InlineRulesData {
  const normalizedPacks: string[] = [];
  const rules: Rule[] = [];
  const outputRules: OutputRule[] = [];
  const warnings: string[] = [];

  for (const packName of packNames) {
    const pack = readPolicyPack(packName);
    normalizedPacks.push(pack.normalizedPack);
    rules.push(...pack.rules);
    outputRules.push(...pack.outputRules);
    warnings.push(...pack.warnings);
  }

  return {
    packs: [...new Set(normalizedPacks)].sort((a, b) => a.localeCompare(b)),
    rules,
    outputRules,
    warnings,
  };
}

function buildInitDecision<T extends NamedTool>(
  tools: readonly T[],
  options: ProtectOptions
): ProtectInitDecision {
  if (options.rules) {
    return {
      source: 'rules',
      inlineRules: {
        packs: [],
        rules: options.rules,
        outputRules: [],
      },
    };
  }

  if (options.endpoint) {
    return { source: 'endpoint' };
  }

  if (isEmptyApiKey(options)) {
    return { source: 'empty-api-key' };
  }

  if (options.apiKey) {
    return { source: 'apiKey' };
  }

  if (options.configDir) {
    return { source: 'configDir' };
  }

  if (options.pack) {
    return {
      source: 'pack',
      inlineRules: loadInlineRulesFromPacks([options.pack]),
    };
  }

  if (hasLocalPolicyProject()) {
    return { source: 'local' };
  }

  const heuristicPacks = collectHeuristicPacks(tools);
  if (heuristicPacks.length > 0) {
    return {
      source: 'heuristic',
      inlineRules: loadInlineRulesFromPacks(heuristicPacks),
    };
  }

  return {
    source: 'safe-defaults',
    inlineRules: loadInlineRulesFromPacks(['@veto/safe-defaults']),
  };
}

function resolveProtectLogLevel(options: ProtectOptions): LogLevel | undefined {
  return options.stream ? 'stream' : options.logLevel;
}

function resolveProtectMode(options: ProtectOptions, decision: ProtectInitDecision): ProtectMode | undefined {
  if (options.mode) {
    return options.mode;
  }

  if (decision.source === 'safe-defaults') {
    return 'log';
  }

  return undefined;
}

function createCacheKey(options: ProtectOptions, decision: ProtectInitDecision): string {
  return stableSerialize({
    source: decision.source,
    configDir: options.configDir,
    pack: options.pack,
    apiKey: options.apiKey,
    endpoint: options.endpoint,
    mode: resolveProtectMode(options, decision),
    logLevel: resolveProtectLogLevel(options),
    stream: options.stream,
    streamMode: options.streamMode,
    allowAllOnInitError: options.allowAllOnInitError,
    sessionId: options.sessionId,
    agentId: options.agentId,
    userId: options.userId,
    role: options.role,
    policy: options.policy,
    identity: options.identity,
    onApprovalRequiredId: getReferenceId(options.onApprovalRequired),
    packs: decision.inlineRules?.packs ?? [],
    rulesFingerprint: decision.inlineRules
      ? stableSerialize(decision.inlineRules.rules)
      : null,
    outputRulesFingerprint: decision.inlineRules
      ? stableSerialize(decision.inlineRules.outputRules)
      : null,
    budget: options.budget,
    costs: options.costs,
  });
}

function toRuntimeOptions(options: ProtectOptions, mode: ProtectMode | undefined) {
  return {
    mode,
    logLevel: resolveProtectLogLevel(options),
    stream: options.stream,
    streamMode: options.streamMode,
    sessionId: options.sessionId,
    agentId: options.agentId,
    userId: options.userId,
    role: options.role,
    policy: options.policy,
    identity: options.identity,
    apiKey: options.apiKey,
    endpoint: options.endpoint,
    onApprovalRequired: options.onApprovalRequired,
    budget: options.budget,
    costs: options.costs,
  };
}

function createAllowAllInstance(options: ProtectOptions): Veto {
  return Veto.fromRules({ ...toRuntimeOptions(options, options.mode), rules: [], outputRules: [] });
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

  if (resolveProtectLogLevel(options) !== 'silent') {
    process.stderr.write(`[veto] ${message}: ${error.message}\n`);
  }
}

function shouldEmitAutoApplyMessage(logLevel: LogLevel | undefined): boolean {
  return logLevel !== 'silent';
}

function emitAutoAppliedPackMessage<T extends NamedTool>(
  tools: readonly T[],
  decision: ProtectInitDecision,
  logLevel: LogLevel | undefined
): void {
  if (!shouldEmitAutoApplyMessage(logLevel)) {
    return;
  }

  if (decision.source !== 'heuristic' || !decision.inlineRules || decision.inlineRules.packs.length === 0) {
    return;
  }

  process.stderr.write(
    `[veto] Auto-applied policy packs: ${decision.inlineRules.packs.join(', ')}\n`
  );
  process.stderr.write(
    `[veto] ${decision.inlineRules.rules.length} rules active for ${tools.length} tools. To set your own, run 'npx --package veto-cli@latest veto init'.\n`
  );
}

function reportPackWarnings(options: ProtectOptions, warnings: readonly string[] = []): void {
  const logLevel = resolveProtectLogLevel(options);

  for (const warning of warnings) {
    if (options.logger) {
      options.logger.warn(warning);
    } else if (logLevel !== 'silent' && logLevel !== 'error') {
      process.stderr.write(`[veto] ${warning}\n`);
    }
  }
}

async function initializeVeto<T extends NamedTool>(tools: readonly T[], options: ProtectOptions): Promise<{
  instance: Veto;
  cacheKey: string;
  decision: ProtectInitDecision;
  fromCache: boolean;
}> {
  const decision = buildInitDecision(tools, options);
  const cacheKey = createCacheKey(options, decision);

  const cached = _instanceCache.get(cacheKey);
  if (cached) {
    return { instance: cached, cacheKey, decision, fromCache: true };
  }

  let instance: Veto;

  try {
    switch (decision.source) {
      case 'rules':
      case 'pack':
      case 'heuristic':
      case 'safe-defaults':
      case 'allow-all': {
        const inlineRules = decision.inlineRules ?? { rules: [], outputRules: [] as OutputRule[], packs: [] };
        instance = Veto.fromRules({
          ...toRuntimeOptions(options, resolveProtectMode(options, decision)),
          rules: inlineRules.rules,
          outputRules: inlineRules.outputRules,
        });
        break;
      }
      case 'empty-api-key': {
        instance = Veto.withoutRules(toRuntimeOptions(options, options.mode), EMPTY_API_KEY_PROBLEM);
        break;
      }
      case 'apiKey':
      case 'endpoint':
      case 'configDir':
      case 'local': {
        instance = await Veto.init({
          configDir: options.configDir,
          mode: options.mode,
          logLevel: resolveProtectLogLevel(options),
          streamMode: options.streamMode,
          sessionId: options.sessionId,
          agentId: options.agentId,
          userId: options.userId,
          role: options.role,
          policy: options.policy,
          identity: options.identity,
          ...(options.apiKey ? { apiKey: options.apiKey } : {}),
          endpoint: options.endpoint,
          onApprovalRequired: options.onApprovalRequired,
        });
        break;
      }
      default: {
        instance = createAllowAllInstance(options);
      }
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

  return { instance, cacheKey, decision, fromCache: false };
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
  if (options === undefined && canReuseDefaultInstance(_defaultInstance)) {
    return restoreShape(input, _defaultInstance.instance.wrap(tools));
  }

  const normalizedOptions = options ?? {};
  const { instance, decision, fromCache } = await initializeVeto(tools, normalizedOptions);

  if (!fromCache) {
    emitAutoAppliedPackMessage(tools, decision, normalizedOptions.logLevel);
    reportPackWarnings(normalizedOptions, decision.inlineRules?.warnings);
  }

  if (options === undefined) {
    _defaultInstance = {
      instance,
      source: decision.source,
      cwd: process.cwd(),
    };
  }

  return restoreShape(input, instance.wrap(tools));
}

export function __resetProtectCacheForTests(): void {
  _defaultInstance = null;
  _instanceCache.clear();
}
