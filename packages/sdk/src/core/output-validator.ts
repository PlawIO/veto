import type { Logger } from '../utils/logger.js';
import {
  createSafeRegex,
  evaluateCondition,
  evaluateConditionCollections,
} from '../rules/condition-evaluator.js';
import { copyResult, hideInCopy, isListOrRecord, numberAsText } from '../rules/nested-text.js';
import type { FeedProvider, OutputRule, RuleCondition } from '../rules/types.js';
import { isConditionValueRef } from '../rules/types.js';
import { isSemanticOutputRule } from './output-rule-detectors.js';

const DEFAULT_REDACT_WITH = '[REDACTED]';
/** What a condition can read besides the fields of the output. */
const NOT_OUTPUT = new Set(['arguments', 'custom', 'context', 'tool_name', 'toolName']);

export interface RedactionTrace {
  ruleId: string;
  ruleName: string;
  field: string;
  pattern: string;
  redactedCount: number;
  replacement: string;
}

export interface OutputRuleLiftTrace {
  ruleId: string;
  ruleName: string;
  lifted: true;
  conditions: Array<{
    field?: string;
    operator?: string;
    valueRef?: 'feed' | 'pipeline';
    refId?: string;
    matched: boolean;
  }>;
}

export interface OutputValidationResult {
  decision: 'allow' | 'block';
  output: unknown;
  reason?: string;
  matchedRuleIds: string[];
  liftedRuleIds: string[];
  redactions: number;
  trace: RedactionTrace[];
  liftTrace: OutputRuleLiftTrace[];
}

/** Withholds an output that no rule could check. */
export function createBlockedOutput(reason: string): OutputValidationResult {
  return {
    decision: 'block',
    output: null,
    reason,
    matchedRuleIds: [],
    liftedRuleIds: [],
    redactions: 0,
    trace: [],
    liftTrace: [],
  };
}

export interface OutputValidationContext {
  arguments?: Record<string, unknown>;
  custom?: Record<string, unknown>;
  now?: Date;
  nowMs?: number;
}

export interface OutputValidatorOptions {
  logger: Logger;
  getRulesForTool: (toolName: string) => OutputRule[];
  feedProvider?: FeedProvider;
}

export interface OutputRuleLiftOptions {
  feedProvider?: FeedProvider;
  now?: Date;
  nowMs?: number;
}

export function buildOutputEvaluationContext(
  toolName: string,
  output: unknown,
  validationContext: OutputValidationContext = {}
): Record<string, unknown> {
  const custom = validationContext.custom ?? {};
  const args = validationContext.arguments ?? {};
  const base: Record<string, unknown> = {
    output,
    arguments: args,
    tool_name: toolName,
    toolName,
    custom,
  };

  if (output && typeof output === 'object' && !Array.isArray(output)) {
    return {
      ...output as Record<string, unknown>,
      ...base,
    };
  }

  return base;
}

export function evaluateOutputRuleLift(
  rule: OutputRule,
  context: Record<string, unknown>,
  options: OutputRuleLiftOptions = {}
): OutputRuleLiftTrace | undefined {
  if (!rule.unless || rule.unless.length === 0) {
    return undefined;
  }

  const conditionResults = rule.unless.map((condition) => ({
    condition,
    matched: evaluateCondition(condition, context, {
      allowNestedObjectStringSearch: true,
      feedProvider: options.feedProvider,
      now: options.now,
      nowMs: options.nowMs,
      feedRefMissing: 'noMatch',
    }),
  }));

  if (!conditionResults.every((result) => result.matched)) {
    return undefined;
  }

  return {
    ruleId: rule.id,
    ruleName: rule.name,
    lifted: true,
    conditions: conditionResults.map(({ condition, matched }) => {
      const ref = isConditionValueRef(condition.value) ? condition.value : undefined;
      return {
        field: condition.field,
        operator: condition.operator,
        valueRef: ref?.kind,
        refId: ref?.kind === 'feed' ? ref.feed_id : ref?.pipeline_id,
        matched,
      };
    }),
  };
}

export class OutputValidator {
  private readonly logger: Logger;
  private readonly getRulesForTool: (toolName: string) => OutputRule[];
  private readonly feedProvider?: FeedProvider;

  constructor(options: OutputValidatorOptions) {
    this.logger = options.logger;
    this.getRulesForTool = options.getRulesForTool;
    this.feedProvider = options.feedProvider;
  }

  validate(
    toolName: string,
    output: unknown,
    validationContext: OutputValidationContext = {}
  ): OutputValidationResult {
    const rules = this.getRulesForTool(toolName);
    if (rules.length === 0) {
      return this.allowResult(output);
    }

    let transformedOutput: unknown;
    try {
      transformedOutput = copyResult(output);
    } catch (error) {
      // The agent sees the reason, and the error can quote the text that a rule hides.
      this.logger.warn("Tool output held back because it can't be checked", {
        tool: toolName,
        error: error instanceof Error ? error.message : String(error),
      });
      return createBlockedOutput("The result can't be checked, because reading it failed. Veto's log says why.");
    }

    const context = buildOutputEvaluationContext(toolName, transformedOutput, validationContext);
    const evaluations = rules.map((rule) => this.evaluateRule(rule, context, validationContext));
    const matchedRules = evaluations
      .filter((evaluation) => evaluation.matched && !evaluation.liftTrace)
      .map((evaluation) => evaluation.rule);
    const liftTrace = evaluations
      .flatMap((evaluation) => evaluation.liftTrace ? [evaluation.liftTrace] : []);
    const liftedRuleIds = liftTrace.map((trace) => trace.ruleId);

    if (matchedRules.length === 0) {
      return this.allowResult(output, liftedRuleIds, liftTrace);
    }

    const matchedRuleIds = matchedRules.map((rule) => rule.id);
    const blockRule = matchedRules.find((rule) => rule.action === 'block');
    if (blockRule) {
      const reason = blockRule.description ?? `Output blocked by rule: ${blockRule.name}`;
      this.logger.warn('Tool output blocked by output rule', {
        tool: toolName,
        ruleId: blockRule.id,
        reason,
      });
      return {
        decision: 'block',
        output: null,
        reason,
        matchedRuleIds,
        liftedRuleIds,
        redactions: 0,
        trace: [],
        liftTrace,
      };
    }

    // Decided before anything is hidden, because one rule can hide what the next one reads.
    const mustHide = new Set(
      matchedRules.flatMap((rule) => this.matchedConditions(rule, context, validationContext))
    );
    let redactions = 0;
    const trace: RedactionTrace[] = [];

    for (const rule of matchedRules) {
      if (rule.action === 'log') {
        this.logger.warn('Tool output matched log-only output rule', {
          tool: toolName,
          ruleId: rule.id,
          ruleName: rule.name,
        });
        continue;
      }

      if (rule.action === 'redact') {
        const redactResult = this.applyRedaction(toolName, rule, transformedOutput, mustHide, validationContext);
        if (!redactResult) {
          const reason = `Veto couldn't hide what this rule found in the result: ${rule.name}`;
          this.logger.warn("Tool output held back because it couldn't be redacted", {
            tool: toolName,
            ruleId: rule.id,
            reason,
          });
          return { ...createBlockedOutput(reason), matchedRuleIds, liftedRuleIds, liftTrace };
        }
        transformedOutput = redactResult.output;
        redactions += redactResult.redactions;
        trace.push(...redactResult.trace);

        if (redactResult.redactions > 0) {
          this.logger.info('Tool output redacted by output rule', {
            tool: toolName,
            ruleId: rule.id,
            redactions: redactResult.redactions,
          });
        }
      }
    }

    return {
      decision: 'allow',
      output: redactions > 0 ? transformedOutput : output,
      matchedRuleIds,
      liftedRuleIds,
      redactions,
      trace,
      liftTrace,
    };
  }

  private allowResult(
    output: unknown,
    liftedRuleIds: string[] = [],
    liftTrace: OutputRuleLiftTrace[] = []
  ): OutputValidationResult {
    return {
      decision: 'allow',
      output,
      matchedRuleIds: [],
      liftedRuleIds,
      redactions: 0,
      trace: [],
      liftTrace,
    };
  }

  private evaluateRule(
    rule: OutputRule,
    context: Record<string, unknown>,
    validationContext: OutputValidationContext
  ): { rule: OutputRule; matched: boolean; liftTrace?: OutputRuleLiftTrace } {
    if (!this.matchesRule(rule, context, validationContext)) {
      return { rule, matched: false };
    }

    const liftTrace = evaluateOutputRuleLift(rule, context, {
      feedProvider: this.feedProvider,
      now: validationContext.now,
      nowMs: validationContext.nowMs,
    });

    return { rule, matched: true, liftTrace };
  }

  private matchesRule(
    rule: OutputRule,
    context: Record<string, unknown>,
    validationContext: OutputValidationContext
  ): boolean {
    if (isSemanticOutputRule(rule) && !this.hasFallbackConditions(rule)) {
      return false;
    }

    return evaluateConditionCollections(
      rule.output_conditions,
      rule.output_condition_groups,
      context,
      {
        allowNestedObjectStringSearch: true,
        searchesInside: (field) => this.toOutputPath(field) !== null,
        searchesNames: rule.action === 'redact',
        feedProvider: this.feedProvider,
        now: validationContext.now,
        nowMs: validationContext.nowMs,
        feedRefMissing: 'useFallback',
        unreadableNumberMatches: true,
      }
    );
  }

  /** The conditions of each group that matches as a whole. */
  private matchedConditions(
    rule: OutputRule,
    context: Record<string, unknown>,
    validationContext: OutputValidationContext
  ): RuleCondition[] {
    return [rule.output_conditions ?? [], ...(rule.output_condition_groups ?? [])]
      .filter((group) => this.matchesRule(
        { ...rule, output_conditions: group, output_condition_groups: undefined },
        context,
        validationContext
      ))
      .flat();
  }

  private hasFallbackConditions(rule: OutputRule): boolean {
    return (rule.output_conditions?.length ?? 0) > 0
      || (rule.output_condition_groups?.length ?? 0) > 0;
  }

  /** Takes what a rule finds out of a copied result. Gives null if something it finds has to stay. */
  private applyRedaction(
    toolName: string,
    rule: OutputRule,
    copy: unknown,
    mustHide: ReadonlySet<RuleCondition>,
    validationContext: OutputValidationContext
  ): { output: unknown; redactions: number; trace: RedactionTrace[] } | null {
    const redactWith = rule.redact_with ?? DEFAULT_REDACT_WITH;
    let output = copy;
    let totalRedactions = 0;
    const trace: RedactionTrace[] = [];

    for (const condition of this.collectRedactionConditions(rule)) {
      const field = condition.field;
      const pattern = condition.value;
      if (!field || typeof pattern !== 'string') continue;

      const path = this.toOutputPath(field);
      if (path === null) continue;

      const regex = createSafeRegex(pattern, 'gi');
      if (!regex) {
        this.logger.warn('Skipping unsafe output redaction regex pattern', {
          ruleId: rule.id,
          pattern,
        });
        continue;
      }

      const result = this.redactAtPath(output, path, regex, redactWith);
      output = result.value;
      totalRedactions += result.count;

      if (result.count > 0) {
        trace.push({
          ruleId: rule.id,
          ruleName: rule.name,
          field,
          pattern,
          redactedCount: result.count,
          replacement: redactWith,
        });
        continue;
      }

      const context = buildOutputEvaluationContext(toolName, output, validationContext);
      const alone = { ...rule, output_conditions: [condition], output_condition_groups: undefined };
      if (mustHide.has(condition) && this.matchesRule(alone, context, validationContext)) return null;
    }

    return { output, redactions: totalRedactions, trace };
  }

  private collectRedactionConditions(rule: OutputRule): RuleCondition[] {
    const direct = (rule.output_conditions ?? [])
      .filter((condition) => condition.operator === 'matches');
    const grouped = (rule.output_condition_groups ?? [])
      .flatMap((group) => group)
      .filter((condition) => condition.operator === 'matches');
    return [...direct, ...grouped];
  }

  private toOutputPath(field: string): string | null {
    if (field === 'output') return '';
    if (field.startsWith('output.')) return field.slice('output.'.length);
    return NOT_OUTPUT.has(field.split('.')[0]) ? null : field;
  }

  private redactAtPath(
    output: unknown,
    path: string,
    regex: RegExp,
    replacement: string
  ): { value: unknown; count: number } {
    if (path === '') return hideInCopy(numberAsText(output), regex, replacement);

    const parentAndKey = this.resolveMutableParent(output, path);
    if (!parentAndKey) return { value: output, count: 0 };

    const { parent, key } = parentAndKey;
    const hidden = hideInCopy(numberAsText(parent[key]), regex, replacement);
    if (hidden.count > 0) parent[key] = hidden.value;
    return { value: output, count: hidden.count };
  }

  private resolveMutableParent(
    root: unknown,
    path: string
  ): { parent: Record<string, unknown>; key: string } | null {
    if (!root || typeof root !== 'object') return null;

    const parts = path.split('.');
    if (parts.length === 0) return null;

    let current: unknown = root;
    for (let i = 0; i < parts.length - 1; i += 1) {
      const segment = parts[i];
      if (!current || typeof current !== 'object') return null;
      current = (current as Record<string, unknown>)[segment];
    }

    // A date, for example, isn't a copy. Changing it would change the tool's own result.
    if (!isListOrRecord(current)) return null;
    return {
      parent: current as Record<string, unknown>,
      key: parts[parts.length - 1],
    };
  }
}
