import type { CallProgress, InnerCall, SchemaReader, ValidationContext, ValidationResult } from '../types/config.js';
import type { FeedProvider, OutputRule, Rule, RuleSeverity } from '../rules/types.js';
import { createLogger, type Logger } from '../utils/logger.js';
import { generateId, generateToolCallId } from '../utils/id.js';
import { evaluateConditionCollections } from '../rules/condition-evaluator.js';
import {
  describeLoadError,
  describeMatch,
  findLocalRuleProblems,
  keepUsableRules,
  readsArgumentNames,
  reportLoadError,
} from '../rules/rule-problems.js';
import { evaluateRateLimits } from '../rate-limiting/evaluator.js';
import { compile, evaluate, EvaluationError } from '../compiler/index.js';
import type { ASTNode } from '../compiler/index.js';
import { CallHistory, type HistoryStats } from '../core/call-history.js';
import { BudgetTracker, describeBudgetProblem, type BudgetStatus } from '../core/budget.js';
import { createBlockedOutput, OutputValidator, type OutputValidationResult } from '../core/output-validator.js';
import { ToolCallDeniedError } from '../core/interceptor.js';
import { ValidationEngine, type AggregatedValidationResult } from '../core/validator.js';
import {
  describeCallProblem,
  ToolNames,
  wrapToolFunctions,
  type NamedTool,
} from '../core/tool-functions.js';
import type {
  BrowserCloudClient,
  BrowserCloudDecisionRequest,
  BrowserCloudPoliciesResponse,
  GuardContext,
  GuardResult,
  VetoBrowserOptions,
  VetoFromCloudOptions,
  VetoMode,
} from './types.js';

const RULE_VALIDATOR = 'veto-rule-validator';

const SERVER_RULES_PROBLEM = "Veto.fromCloud() can't use the rules the server sent. "
  + 'Pass your rules in code instead: Veto.fromRules({ rules }).';

interface LoadedRulesState {
  allRules: Rule[];
  allOutputRules: OutputRule[];
  rulesByTool: Map<string, Rule[]>;
  outputRulesByTool: Map<string, OutputRule[]>;
  globalRules: Rule[];
  globalOutputRules: OutputRule[];
  /** One sentence for each rule that can't be used. */
  problems: string[];
}

function createEmptyState(): LoadedRulesState {
  return {
    allRules: [],
    allOutputRules: [],
    rulesByTool: new Map(),
    outputRulesByTool: new Map(),
    globalRules: [],
    globalOutputRules: [],
    problems: [],
  };
}

function indexRules(rules: Rule[], outputRules: OutputRule[]): LoadedRulesState {
  const state = createEmptyState();
  state.problems = findLocalRuleProblems(rules, outputRules);
  if (state.problems.length === 0) {
    state.problems = rules
      .filter((rule) => rule.enabled !== false && rule.action === 'require_payment')
      .map((rule) => `rule "${rule.id ?? rule.name}": "action" is "require_payment", which Veto can't check in a browser or on Cloudflare Workers.`);
  }
  const usable = keepUsableRules(rules, outputRules);
  for (const rule of usable.rules) {
    if (rule.enabled === false) continue;
    state.allRules.push(rule);

    if (!rule.tools || rule.tools.length === 0) {
      state.globalRules.push(rule);
      continue;
    }

    for (const tool of rule.tools) {
      const existing = state.rulesByTool.get(tool) ?? [];
      existing.push(rule);
      state.rulesByTool.set(tool, existing);
    }
  }

  for (const outputRule of usable.outputRules) {
    if (outputRule.enabled === false) continue;
    state.allOutputRules.push(outputRule);

    if (!outputRule.tools || outputRule.tools.length === 0) {
      state.globalOutputRules.push(outputRule);
      continue;
    }

    for (const tool of outputRule.tools) {
      const existing = state.outputRulesByTool.get(tool) ?? [];
      existing.push(outputRule);
      state.outputRulesByTool.set(tool, existing);
    }
  }

  return state;
}

function normalizePoliciesResponse(payload: unknown): BrowserCloudPoliciesResponse {
  const objectPayload = (payload && typeof payload === 'object' && !Array.isArray(payload))
    ? payload as Record<string, unknown>
    : {};

  const rules = [objectPayload.policies, objectPayload.rules, objectPayload.data]
    .find((candidate) => Array.isArray(candidate)) as Rule[] | undefined;
  if (!rules) {
    throw new Error("The server's answer has no list of rules, so Veto can't tell which calls to refuse.");
  }

  const outputRules = Array.isArray(objectPayload.outputRules)
    ? objectPayload.outputRules as OutputRule[]
    : Array.isArray(objectPayload.output_rules)
      ? objectPayload.output_rules as OutputRule[]
      : [];

  return {
    policies: rules,
    outputRules,
  };
}

function createInlineCloudClient(
  apiKey: string,
  endpoint: string | undefined,
  logger: Logger
): BrowserCloudClient {
  const baseUrl = (endpoint ?? 'https://api.veto.so').replace(/\/$/, '');
  const headers = {
    'Content-Type': 'application/json',
    'X-Veto-API-Key': apiKey,
  };
  const maxRetries = 3;
  const baseRetryDelayMs = 500;
  const queue: Array<{ request: BrowserCloudDecisionRequest; attempts: number }> = [];
  let flushTimeoutId: ReturnType<typeof setTimeout> | null = null;
  let isFlushing = false;

  const scheduleFlush = (delayMs = 0): void => {
    if (flushTimeoutId) return;

    flushTimeoutId = setTimeout(() => {
      flushTimeoutId = null;
      void flushQueue();
    }, delayMs);
  };

  const sendDecision = async (request: BrowserCloudDecisionRequest): Promise<void> => {
    const response = await fetch(`${baseUrl}/v1/decisions`, {
      method: 'POST',
      headers,
      body: JSON.stringify(request),
    });

    if (!response.ok) {
      throw new Error(`API returned status ${response.status}`);
    }
  };

  const flushQueue = async (): Promise<void> => {
    if (isFlushing) return;
    isFlushing = true;

    try {
      const passLimit = queue.length;
      let processed = 0;

      while (queue.length > 0 && processed < passLimit) {
        const item = queue[0];
        if (!item) break;
        processed += 1;

        try {
          await sendDecision(item.request);
          queue.shift();
        } catch (error) {
          item.attempts += 1;
          queue.shift();

          if (item.attempts > maxRetries) {
            logger.warn('Dropping cloud decision log after retries', {
              attempts: item.attempts - 1,
              error: error instanceof Error ? error.message : String(error),
            });
            continue;
          }

          queue.push(item);

          const retryDelayMs = Math.min(
            30_000,
            baseRetryDelayMs * (2 ** (item.attempts - 1))
          );

          logger.debug('Retrying cloud decision log', {
            attempt: item.attempts,
            retryDelayMs,
          });
          scheduleFlush(retryDelayMs);
        }
      }
    } finally {
      isFlushing = false;
    }

    if (queue.length > 0 && !flushTimeoutId) {
      scheduleFlush();
    }
  };

  return {
    async fetchPolicies(): Promise<BrowserCloudPoliciesResponse> {
      const response = await fetch(`${baseUrl}/v1/policies`, {
        method: 'GET',
        headers,
      });

      if (!response.ok) {
        const errorText = await response.text().catch(() => '');
        throw new Error(`API returned status ${response.status}: ${errorText}`);
      }

      const payload = await response.json() as unknown;
      return normalizePoliciesResponse(payload);
    },

    logDecision(request): void {
      queue.push({ request, attempts: 0 });
      scheduleFlush();
    },

    dispose(): void {
      if (flushTimeoutId) {
        clearTimeout(flushTimeoutId);
        flushTimeoutId = null;
      }
      queue.length = 0;
    },
  };
}

export class Veto {
  private readonly logger: Logger;
  private readonly mode: VetoMode;
  private readonly sessionId?: string;
  private readonly agentId?: string;
  private readonly userId?: string;
  private readonly role?: string;
  private readonly customContext?: Record<string, unknown>;
  private readonly feedProvider?: FeedProvider;
  private readonly validationEngine: ValidationEngine;
  private readonly historyTracker: CallHistory;
  private readonly budgetTracker: BudgetTracker | null;
  private readonly budgetProblem?: string;
  private readonly outputValidator: OutputValidator;
  private readonly cloudClient: BrowserCloudClient | null;
  private readonly onApprovalRequired?: (
    context: ValidationContext,
    approvalId: string
  ) => void | Promise<void>;
  private readonly onDecisionMade?: (result: GuardResult & { toolName: string }) => void;

  private rulesState: LoadedRulesState;
  private cloudRules: Rule[] = [];
  private cloudOutputRules: OutputRule[] = [];
  private localRules: Rule[] = [];
  private localOutputRules: OutputRule[] = [];
  private usesServerRules = false;
  private readonly toolNames = new ToolNames();
  private readonly compiledExpressionCache = new Map<string, ASTNode>();
  private refreshIntervalId: ReturnType<typeof setInterval> | null = null;

  private constructor(options: VetoBrowserOptions, logger: Logger) {
    this.logger = logger;
    this.mode = options.mode ?? 'strict';
    this.sessionId = options.sessionId ?? generateId('session');
    this.agentId = options.agentId;
    this.userId = options.userId;
    this.role = options.role;
    this.customContext = options.customContext;
    this.feedProvider = options.feedProvider;
    this.validationEngine = new ValidationEngine({
      logger,
      defaultDecision: 'allow',
      ruleValidator: RULE_VALIDATOR,
      onlyRecords: this.onlyRecords,
    });
    this.validationEngine.addValidator({
      name: RULE_VALIDATOR,
      description: 'Checks tool calls with the rules, before any other check',
      priority: Number.NEGATIVE_INFINITY,
      validate: (context) => this.validateLocal(context),
    });
    this.validationEngine.addValidators(options.validators ?? []);
    this.cloudRules = options.rules;
    this.cloudOutputRules = options.outputRules ?? [];
    this.rulesState = indexRules(this.cloudRules, this.cloudOutputRules);
    this.cloudClient = options.cloudClient ?? (
      options.apiKey
        ? createInlineCloudClient(options.apiKey, options.endpoint, logger)
        : null
    );
    this.onApprovalRequired = options.onApprovalRequired;
    this.onDecisionMade = options.onDecisionMade;

    this.historyTracker = new CallHistory({
      maxSize: 100,
      logger: this.logger,
    });

    this.budgetTracker = options.budget && options.budget.max > 0
      ? new BudgetTracker({
          config: options.budget,
          costs: options.costs ?? {},
          logger: this.logger,
          namesOf: (toolName) => this.toolNames.of(toolName),
          onlyRecords: this.onlyRecords,
        })
      : null;
    this.budgetProblem = describeBudgetProblem(options.budget);

    this.outputValidator = new OutputValidator({
      logger: this.logger,
      getRulesForTool: (toolName) => this.getOutputRulesForTool(toolName),
      feedProvider: this.feedProvider,
    });
  }

  static fromRules(options: VetoBrowserOptions): Veto {
    const veto = new Veto(options, createLogger(options.logLevel ?? 'warn'));
    veto.reportRules();
    return veto;
  }

  /** @internal An instance without usable rules, for a caller that already knows why there are none. */
  static withoutRules(options: Omit<VetoBrowserOptions, 'rules' | 'outputRules'>, problem: string): Veto {
    const veto = new Veto({ ...options, rules: [] }, createLogger(options.logLevel ?? 'warn'));
    veto.rulesState.problems = [problem];
    veto.reportRules();
    return veto;
  }

  /**
   * Why the rules can't be used, or undefined when they can.
   *
   * While this is set, strict mode refuses every tool call with this text as the
   * reason. Log and shadow modes run the tools and record the refusal.
   */
  get rulesLoadError(): string | undefined {
    return describeLoadError(this.getRuleProblems());
  }

  private getRuleProblems(): string[] {
    return [...(this.budgetProblem ? [this.budgetProblem] : []), ...this.rulesState.problems];
  }

  private reportRules(): void {
    const { allRules, allOutputRules } = this.rulesState;
    const problems = this.getRuleProblems();
    if (problems.length > 0) {
      reportLoadError(problems, this.mode, this.logger);
    } else if (allRules.length + allOutputRules.length === 0) {
      this.logger.warn('Veto has no active rules, so no rule will stop a tool call.');
    }
  }

  static async fromCloud(options: VetoFromCloudOptions): Promise<Veto> {
    const logger = createLogger(options.logLevel ?? 'warn');
    const cloudClient = createInlineCloudClient(options.apiKey, options.endpoint, logger);
    const policies = await cloudClient.fetchPolicies();

    const veto = new Veto({
      rules: policies.policies,
      outputRules: policies.outputRules,
      mode: options.mode,
      logLevel: options.logLevel,
      sessionId: options.sessionId,
      agentId: options.agentId,
      userId: options.userId,
      role: options.role,
      validators: options.validators,
      onApprovalRequired: options.onApprovalRequired,
      onDecisionMade: options.onDecisionMade,
      customContext: options.customContext,
      feedProvider: options.feedProvider,
      budget: options.budget,
      costs: options.costs,
      apiKey: options.apiKey,
      endpoint: options.endpoint,
      cloudClient,
    }, logger);
    veto.usesServerRules = true;
    veto.reindex();
    veto.reportRules();

    veto.setRefreshInterval(options.refreshIntervalMs);

    return veto;
  }

  private setRefreshInterval(refreshIntervalMs?: number): void {
    if (this.refreshIntervalId) {
      clearInterval(this.refreshIntervalId);
      this.refreshIntervalId = null;
    }

    if (!refreshIntervalMs || refreshIntervalMs <= 0) {
      return;
    }

    this.refreshIntervalId = setInterval(() => {
      void this.refreshRules().catch((error) => {
        this.logger.warn('Failed to refresh cloud policies', {
          error: error instanceof Error ? error.message : String(error),
        });
      });
    }, refreshIntervalMs);
    if (typeof this.refreshIntervalId === 'object' && this.refreshIntervalId !== null && 'unref' in this.refreshIntervalId) {
      (this.refreshIntervalId as NodeJS.Timeout).unref();
    }
  }

  private getRulesForTool(toolName: string): Rule[] {
    const toolSpecific = this.toolNames.of(toolName).flatMap((name) => this.rulesState.rulesByTool.get(name) ?? []);
    return [...new Set([...this.rulesState.globalRules, ...toolSpecific])];
  }

  private getOutputRulesForTool(toolName: string): OutputRule[] {
    const toolSpecific = this.toolNames.of(toolName)
      .flatMap((name) => this.rulesState.outputRulesByTool.get(name) ?? []);
    return [...new Set([...this.rulesState.globalOutputRules, ...toolSpecific])];
  }

  private resolveSessionId(context: GuardContext): string | undefined {
    return context.sessionId ?? this.sessionId;
  }

  private resolveAgentId(context: GuardContext): string | undefined {
    return context.agentId ?? this.agentId;
  }

  private resolveUserId(context: GuardContext): string | undefined {
    return context.userId ?? this.userId;
  }

  private resolveRole(context: GuardContext): string | undefined {
    return context.role ?? this.role;
  }

  /** True in the modes that let a tool run when Veto can't check the call. */
  private get onlyRecords(): boolean {
    return this.mode === 'log' || this.mode === 'shadow';
  }

  private applyShadowOverride(
    toolName: string,
    decision: 'deny' | 'require_approval',
    reason: string | undefined,
    metadata?: Record<string, unknown>,
    ruleId?: string
  ): ValidationResult {
    this.logger.warn(
      decision === 'deny'
        ? '[shadow] Tool call would be denied'
        : '[shadow] Tool call would require approval',
      {
        tool: toolName,
        decision,
        reason,
        ruleId,
        shadow: true,
      }
    );

    return {
      decision,
      reason,
      metadata: {
        ...(metadata ?? {}),
        shadow: true,
        shadow_decision: decision,
        shadow_reason: reason,
        shadow_rule_id: ruleId,
      },
    };
  }

  /** Lets a call that can't be checked run in log or shadow mode, and records that strict mode would refuse it. */
  private recordRefusal(
    { toolName, source }: ValidationContext,
    reason: string,
    metadata: Record<string, unknown>
  ): ValidationResult {
    if (this.mode === 'shadow') {
      const recorded = this.applyShadowOverride(toolName, 'deny', reason, metadata);
      // Whoever calls guard() acts on its decision, and this call may run.
      return source === 'guard' ? { ...recorded, decision: 'allow' } : recorded;
    }

    this.logger.warn('Tool call would be blocked (log mode)', { tool: toolName, reason });
    return {
      decision: 'allow',
      reason: `[LOG MODE] Would block: ${reason}`,
      metadata: { ...metadata, blocked_in_strict_mode: true },
    };
  }

  /** Applies a rule that matched. In this build log mode refuses the call as well, as it always has. */
  private applyRule(
    toolName: string,
    rule: Rule,
    decision: 'deny' | 'require_approval',
    reason: string,
    source: 'guard' | 'interceptor'
  ): ValidationResult {
    const metadata = this.toRuleMetadata(rule);
    return this.mode === 'shadow' && source !== 'guard'
      ? this.applyShadowOverride(toolName, decision, reason, metadata, rule.id)
      : { decision, reason, metadata };
  }

  private toRuleMetadata(rule: Rule): Record<string, unknown> {
    return {
      source: 'local',
      ruleId: rule.id,
      severity: rule.severity,
      ruleName: rule.name,
    };
  }

  private normalizeAgentScope(scope: readonly unknown[]): string[] {
    return scope.filter((value): value is string => typeof value === 'string');
  }

  private matchesRuleAgents(rule: Rule, agentId?: string): boolean {
    if (!rule.agents) return true;

    if (Array.isArray(rule.agents)) {
      const allowed = this.normalizeAgentScope(rule.agents);
      return agentId !== undefined && allowed.includes(agentId);
    }

    const excluded = this.normalizeAgentScope(rule.agents.not);
    return agentId === undefined || !excluded.includes(agentId);
  }

  private evaluateExpression(
    expression: string,
    context: Record<string, unknown>
  ): boolean {
    let ast = this.compiledExpressionCache.get(expression);

    if (!ast) {
      ast = compile(expression);
      if (this.compiledExpressionCache.size >= 10_000) {
        const firstKey = this.compiledExpressionCache.keys().next().value;
        if (firstKey !== undefined) this.compiledExpressionCache.delete(firstKey);
      }
      this.compiledExpressionCache.set(expression, ast);
    }

    try {
      return Boolean(evaluate(ast, context));
    } catch (error) {
      if (error instanceof EvaluationError && error.missingValue) return false;
      throw error;
    }
  }

  private buildEvaluationContext(
    toolName: string,
    args: Record<string, unknown>,
    context: GuardContext
  ): Record<string, unknown> {
    return {
      ...args,
      tool_name: toolName,
      arguments: args,
      session_id: this.resolveSessionId(context),
      agent_id: this.resolveAgentId(context),
      user_id: this.resolveUserId(context),
      role: this.resolveRole(context),
    };
  }

  /** Checks a call. When that can't be done, log and shadow modes still go by the rules that did load. */
  private async validateLocal(context: ValidationContext): Promise<ValidationResult> {
    const loadError = this.rulesLoadError;
    const problem = loadError ?? describeCallProblem(context.toolName, context.arguments);
    if (problem === undefined) return await this.validateWithRules(context);

    const metadata = { source: 'local', ...(loadError === undefined ? {} : { rules_load_error: true }) };
    if (!this.onlyRecords) return { decision: 'deny', reason: problem, metadata };

    const result = await this.validateWithRules(context);
    return result.decision === 'allow' ? this.recordRefusal(context, problem, metadata) : result;
  }

  private async validateWithRules(context: ValidationContext): Promise<ValidationResult> {
    const { toolName, arguments: args, source = 'interceptor' } = context;
    const rules = this.getRulesForTool(toolName);

    if (rules.length === 0) {
      return { decision: 'allow' };
    }

    const evaluationContext = this.buildEvaluationContext(toolName, args, context);
    let firstAllowRule: Rule | null = null;
    let firstApprovalRule: { rule: Rule; reason: string } | null = null;
    let firstUnread: { rule: Rule; reason: string } | null = null;

    for (const rule of rules) {
      if (!this.matchesRuleAgents(rule, this.resolveAgentId(context))) {
        continue;
      }

      let unread: string | undefined;
      try {
        if (!this.matchesConditions(rule, evaluationContext)) continue;
      } catch (error) {
        if (rule.action === 'allow') continue;
        unread = `Rule "${rule.name}" can't be checked: ${error instanceof Error ? error.message : String(error)}.`;
        if (this.onlyRecords) {
          firstUnread ??= { rule, reason: unread };
          continue;
        }
      }

      let reason = unread ?? describeMatch(rule, evaluationContext);
      if (unread === undefined && rule.rate_limits && rule.rate_limits.length > 0) {
        const overLimit = await this.countCall(rule, rule.rate_limits, context);
        // A rule that allows calls up to a limit stops the ones over it. Any other rule is only about the ones over it.
        if (overLimit === null && rule.action !== 'allow') continue;
        if (overLimit !== null && rule.action === 'allow') {
          return this.applyRule(toolName, rule, 'deny', overLimit, source);
        }
        reason = overLimit ?? reason;
      }

      if (rule.action === 'block') {
        return this.applyRule(toolName, rule, 'deny', reason, source);
      }

      if (rule.action === 'require_approval' && !firstApprovalRule) {
        firstApprovalRule = { rule, reason };
      }

      if (rule.action === 'allow' && !firstAllowRule) {
        firstAllowRule = rule;
      }
    }

    if (firstApprovalRule) {
      const { rule, reason } = firstApprovalRule;
      return this.applyRule(toolName, rule, 'require_approval', reason, source);
    }

    if (firstUnread) {
      return this.recordRefusal(context, firstUnread.reason, this.toRuleMetadata(firstUnread.rule));
    }

    if (firstAllowRule) {
      return {
        decision: 'allow',
        reason: firstAllowRule.description ?? `Allowed by rule: ${firstAllowRule.name}`,
        metadata: this.toRuleMetadata(firstAllowRule),
      };
    }

    return { decision: 'allow' };
  }

  /** Counts the call for the rule's rate limits, once. Returns why it goes over one, or null. */
  private async countCall(
    rule: Rule,
    rateLimits: NonNullable<Rule['rate_limits']>,
    context: ValidationContext
  ): Promise<string | null> {
    const { toolName, previousArguments, progress } = context;
    const counted = progress?.rateLimits;
    if (counted?.has(rule)) return counted.get(rule) ?? null;

    const wasCounted = previousArguments !== undefined
      && this.matchedBefore(rule, this.buildEvaluationContext(toolName, previousArguments, context));
    if (wasCounted) return null;

    const overLimit = await evaluateRateLimits(
      rateLimits,
      {
        agentId: this.resolveAgentId(context),
        userId: this.resolveUserId(context),
        sessionId: this.resolveSessionId(context),
      },
      toolName,
      this.logger,
      rule.id,
    );
    counted?.set(rule, overLimit);
    return overLimit;
  }

  private matchesConditions(rule: Rule, evaluationContext: Record<string, unknown>): boolean {
    return evaluateConditionCollections(
      rule.conditions,
      rule.condition_groups,
      evaluationContext,
      {
        now: new Date(),
        feedProvider: this.feedProvider,
        unreadableNumberMatches: rule.action !== 'allow',
        evaluateExpression: (expression, evalContext) =>
          this.evaluateExpression(expression, evalContext),
      }
    );
  }

  private matchedBefore(rule: Rule, previousContext: Record<string, unknown>): boolean {
    try {
      return this.matchesConditions(rule, previousContext);
    } catch {
      return rule.action !== 'allow';
    }
  }

  private toGuardResult(result: ValidationResult): GuardResult {
    const metadata = result.metadata;
    const ruleId = typeof metadata?.ruleId === 'string'
      ? metadata.ruleId
      : typeof metadata?.rule_id === 'string'
        ? metadata.rule_id
        : undefined;

    const severity = typeof metadata?.severity === 'string'
      ? metadata.severity as RuleSeverity
      : typeof metadata?.ruleSeverity === 'string'
        ? metadata.ruleSeverity as RuleSeverity
        : typeof metadata?.rule_severity === 'string'
          ? metadata.rule_severity as RuleSeverity
          : undefined;

    const approvalId = typeof metadata?.approvalId === 'string'
      ? metadata.approvalId
      : typeof metadata?.approval_id === 'string'
        ? metadata.approval_id
        : undefined;

    const decision = result.decision === 'deny' || result.decision === 'require_approval'
      ? result.decision
      : 'allow';
    const shadowDecision = typeof metadata?.shadow_decision === 'string'
      ? metadata.shadow_decision
      : decision;

    return {
      decision,
      reason: result.reason,
      ruleId,
      severity,
      approvalId,
      shadow: this.mode === 'shadow' ? true : undefined,
      shadowDecision: this.mode === 'shadow' && shadowDecision !== 'allow'
        ? shadowDecision
        : undefined,
    };
  }

  private reportDecision(
    validationContext: ValidationContext,
    result: ValidationResult,
    durationMs: number
  ): void {
    if (!this.cloudClient) return;
    const decision = result.decision === 'deny' || result.decision === 'require_approval' ? 'deny' : 'allow';
    const shadowContext = this.mode === 'shadow'
      ? {
          shadow: true,
          shadow_decision: typeof result.metadata?.shadow_decision === 'string'
            ? result.metadata.shadow_decision
            : result.decision,
        }
      : {};

    this.cloudClient.logDecision({
      tool_name: validationContext.toolName,
      arguments: validationContext.arguments,
      decision,
      reason: result.reason,
      mode: 'deterministic',
      latency_ms: durationMs,
      source: 'client',
      context: {
        call_id: validationContext.callId,
        timestamp: validationContext.timestamp.toISOString(),
        session_id: validationContext.sessionId,
        agent_id: validationContext.agentId,
        user_id: validationContext.userId,
        role: validationContext.role,
        ...shadowContext,
      },
    });
  }

  async guard(
    toolName: string,
    args: Record<string, unknown>,
    context: GuardContext = {}
  ): Promise<GuardResult> {
    return (await this.check(toolName, args, context, 'guard')).guardResult;
  }

  private async check(
    toolName: string,
    args: Record<string, unknown>,
    context: GuardContext,
    source: 'guard' | 'interceptor',
    { inner, readCall, progress }: { inner?: InnerCall; readCall?: SchemaReader; progress?: CallProgress } = {}
  ): Promise<Pick<AggregatedValidationResult, 'finalArguments' | 'filledArguments' | 'isCurrent'> & { guardResult: GuardResult }> {
    const start = Date.now();
    const validationContext: ValidationContext = {
      toolName,
      arguments: args,
      callId: generateToolCallId(),
      timestamp: new Date(),
      callHistory: this.historyTracker.getAll(),
      sessionId: this.resolveSessionId(context),
      agentId: this.resolveAgentId(context),
      userId: this.resolveUserId(context),
      role: this.resolveRole(context),
      source,
      previousArguments: inner?.previousArguments,
      progress,
      readCall,
    };

    const { finalResult, finalArguments, filledArguments, isCurrent, validatorResults } = await this.validationEngine
      .validate(validationContext);
    const isStopped = finalResult.decision === 'deny' || finalResult.decision === 'require_approval';
    const rulesResult = validatorResults.filter(({ validatorName }) => validatorName === RULE_VALIDATOR).at(-1)?.result;
    const result = isStopped || !rulesResult ? finalResult : rulesResult;

    const durationMs = Date.now() - start;
    this.historyTracker.record(toolName, finalArguments, result, durationMs);
    this.reportDecision(validationContext, result, durationMs);

    const guardResult = this.toGuardResult(result);
    try {
      const maybePromise = this.onDecisionMade?.({ ...guardResult, toolName });
      if (maybePromise && typeof (maybePromise as any).catch === 'function') {
        (maybePromise as any).catch(() => {});
      }
    } catch {
      // swallow — callback errors must not break guard flow
    }
    return { guardResult, finalArguments, filledArguments, isCurrent };
  }

  async validateToolCall(call: {
    id?: string;
    name: string;
    arguments: Record<string, unknown>;
  }): Promise<{
    allowed: boolean;
    validationResult: ValidationResult;
    originalCall: { id?: string; name: string; arguments: Record<string, unknown> };
    finalArguments: Record<string, unknown>;
  }> {
    const { guardResult, finalArguments } = await this.check(call.name, call.arguments, {}, 'interceptor');
    const validationResult: ValidationResult = {
      decision: guardResult.decision === 'deny' || guardResult.decision === 'require_approval'
        ? guardResult.decision
        : 'allow',
      reason: guardResult.reason,
      metadata: {
        ruleId: guardResult.ruleId,
        severity: guardResult.severity,
        approvalId: guardResult.approvalId,
        shadow: guardResult.shadow === true ? true : undefined,
        shadow_decision: guardResult.shadowDecision,
      },
    };

    return {
      allowed: validationResult.decision === 'allow'
        || guardResult.shadow === true
        || (this.onlyRecords && validationResult.decision === 'require_approval'),
      validationResult,
      originalCall: call,
      finalArguments,
    };
  }

  private async denyWithApprovalHook(
    toolName: string,
    reason: string | undefined,
    context: ValidationContext,
    approvalId?: string
  ): Promise<never> {
    if (approvalId && this.onApprovalRequired) {
      await this.onApprovalRequired(context, approvalId);
    }

    throw new ToolCallDeniedError(
      toolName,
      context.callId,
      {
        decision: 'deny',
        reason,
        metadata: { approvalId },
      }
    );
  }

  wrap<T extends NamedTool>(tools: T[]): T[] {
    return tools.map((tool) => this.wrapTool(tool));
  }

  wrapTool<T extends NamedTool>(tool: T): T {
    return wrapToolFunctions(tool, {
      onlyRecords: this.onlyRecords,
      logger: this.logger,
      needsNames: (toolName) => readsArgumentNames(this.getRulesForTool(toolName)),
      check: async ({ toolName, arguments: callArgs, progress, inner, readCall }) => {
        const callId = generateToolCallId();
        const validationContext: ValidationContext = {
          toolName,
          arguments: callArgs,
          callId,
          timestamp: new Date(),
          callHistory: this.historyTracker.getAll(),
          sessionId: this.sessionId,
          agentId: this.agentId,
          userId: this.userId,
          role: this.role,
          source: 'interceptor',
        };

        const reservation = this.budgetTracker?.reserveCall(toolName, callArgs, inner?.previousArguments) ?? null;
        const { guardResult, finalArguments, filledArguments, isCurrent } = await this.check(toolName, callArgs, {
          sessionId: this.sessionId,
          agentId: this.agentId,
          userId: this.userId,
          role: this.role,
        }, 'interceptor', { inner, readCall, progress });

        if (guardResult.decision === 'deny' && guardResult.shadow !== true) {
          this.budgetTracker?.releaseReservation(reservation);
          throw new ToolCallDeniedError(toolName, callId, {
            decision: 'deny',
            reason: guardResult.reason,
            metadata: {
              ruleId: guardResult.ruleId,
              severity: guardResult.severity,
            },
          });
        }

        if (guardResult.decision === 'require_approval' && guardResult.shadow !== true) {
          this.budgetTracker?.releaseReservation(reservation);
          await this.denyWithApprovalHook(
            toolName,
            guardResult.reason,
            validationContext,
            guardResult.approvalId
          );
        }

        // A validator may have changed the amount, and the budget has to count what the tool runs with.
        if (!this.onlyRecords) {
          this.budgetTracker?.releaseReservation(reservation);
          this.budgetTracker?.reserveCall(toolName, filledArguments, inner?.previousArguments);
        }

        return {
          callId,
          arguments: finalArguments,
          isCurrent,
          checkOutput: (output) => {
            const outputResult = this.validateOutput(toolName, output, { arguments: finalArguments });
            if (outputResult.decision === 'block') {
              throw new Error(outputResult.reason ?? `Tool output blocked for ${toolName}`);
            }
            return outputResult.output;
          },
        };
      },
    });
  }

  /** @internal Lets rules use a tool's key in a tool set next to its own name. */
  addToolKey(toolName: string, key: string): void {
    this.toolNames.add(toolName, key);
  }

  validateOutput(
    toolName: string,
    output: unknown,
    context: {
      arguments?: Record<string, unknown>;
      custom?: Record<string, unknown>;
      now?: Date;
      nowMs?: number;
    } = {}
  ): OutputValidationResult {
    if (this.rulesLoadError && !this.onlyRecords) {
      return createBlockedOutput(this.rulesLoadError);
    }

    return this.outputValidator.validate(toolName, output, {
      arguments: context.arguments,
      custom: context.custom ?? this.customContext,
      now: context.now,
      nowMs: context.nowMs,
    });
  }

  async refreshRules(): Promise<void> {
    if (!this.cloudClient) {
      throw new Error('No cloud client configured');
    }

    const remote = await this.cloudClient.fetchPolicies();
    this.cloudRules = remote.policies;
    this.cloudOutputRules = remote.outputRules ?? [];
    this.usesServerRules = true;
    this.reindexAndReport();
  }

  addRules(rules: Rule[], outputRules?: OutputRule[]): void {
    for (const rule of rules) {
      const idx = this.localRules.findIndex(r => r.id === rule.id);
      if (idx >= 0) {
        this.localRules[idx] = rule;
      } else {
        this.localRules.push(rule);
      }
    }

    if (outputRules) {
      for (const rule of outputRules) {
        const idx = this.localOutputRules.findIndex(r => r.id === rule.id);
        if (idx >= 0) {
          this.localOutputRules[idx] = rule;
        } else {
          this.localOutputRules.push(rule);
        }
      }
    }

    this.reindexAndReport();
  }

  removeRule(ruleId: string): void {
    this.localRules = this.localRules.filter(r => r.id !== ruleId);
    this.localOutputRules = this.localOutputRules.filter(r => r.id !== ruleId);
    this.reindexAndReport();
  }

  getRules(): Rule[] {
    return [...this.rulesState.allRules];
  }

  private reindex(): void {
    this.rulesState = indexRules(
      [...this.localRules, ...this.cloudRules],
      [...this.localOutputRules, ...this.cloudOutputRules],
    );
    if (this.usesServerRules && findLocalRuleProblems(this.cloudRules, this.cloudOutputRules).length > 0) {
      this.rulesState.problems.unshift(SERVER_RULES_PROBLEM);
    }
    this.compiledExpressionCache.clear();
  }

  private reindexAndReport(): void {
    const previousError = this.rulesLoadError;
    this.reindex();
    if (this.rulesLoadError !== previousError) this.reportRules();
  }

  getHistoryStats(): HistoryStats {
    return this.historyTracker.getStats();
  }

  clearHistory(): void {
    this.historyTracker.clear();
  }

  getBudgetStatus(): BudgetStatus | null {
    return this.budgetTracker?.getStatus() ?? null;
  }

  resetBudget(): void {
    this.budgetTracker?.reset();
  }

  dispose(): void {
    if (this.refreshIntervalId) {
      clearInterval(this.refreshIntervalId);
      this.refreshIntervalId = null;
    }

    this.cloudClient?.dispose?.();
  }
}

export { ToolCallDeniedError };
