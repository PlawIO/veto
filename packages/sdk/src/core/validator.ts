/**
 * Validation engine for tool calls.
 *
 * This module handles running validators and aggregating their results.
 *
 * @module core/validator
 */

import type {
  NamedValidator,
  SchemaReader,
  ValidationContext,
  ValidationResult,
  Validator,
} from '../types/config.js';
import { normalizeValidator } from '../types/config.js';
import type { Logger } from '../utils/logger.js';
import { copyArguments, isSameData, serializeArguments } from '../utils/tool-arguments.js';
import type { VetoTracer } from '../observability/otel.js';

/**
 * Options for the validation engine.
 */
export interface ValidationEngineOptions {
  /** Logger instance */
  logger: Logger;
  /** Default decision when no validators match */
  defaultDecision: 'allow' | 'deny' | 'modify';
  /** Name of the validator that checks the rules. It runs once more when the arguments changed after it. */
  ruleValidator?: string;
  /** True when a server or a model checks the rules. It gets each call once, as the model wrote it. */
  checksElsewhere?: boolean;
  /** True in the modes that never stop a tool. */
  onlyRecords?: boolean;
  /** Optional OpenTelemetry tracer — no-op when null */
  otelTracer?: VetoTracer | null;
}

/**
 * Result of running all validators.
 */
export interface AggregatedValidationResult {
  /** Final decision after running all validators */
  finalResult: ValidationResult;
  /** The arguments that were checked last, with every change validators made. The tool has to run with these. */
  finalArguments: Record<string, unknown>;
  /** finalArguments with the defaults that the tool's schema adds. Budgets and the history go by these. */
  filledArguments: Record<string, unknown>;
  /** Whether finalArguments still hold what was checked. The program that made the call can change them until the tool runs. */
  isCurrent: () => boolean;
  /** Results from individual validators */
  validatorResults: Array<{
    validatorName: string;
    result: ValidationResult;
    durationMs: number;
  }>;
  /** Total duration of validation in milliseconds */
  totalDurationMs: number;
}

const DECISIONS: ReadonlySet<unknown> = new Set(['allow', 'deny', 'modify', 'require_approval']);

/** How often the rules check a call whose arguments keep changing, before Veto refuses it. */
const MAX_CHECKS = 5;

function describeAnswer(answer: unknown): string {
  if (answer === undefined) return 'nothing';
  const text = JSON.stringify(answer) ?? String(answer);
  return text.length > 200 ? `${text.slice(0, 200)}...` : text;
}

/**
 * The arguments that a program passed. It still holds them, so it can change them
 * while Veto checks the call. Validators get a copy, so that what they write into
 * it isn't mistaken for such a change.
 */
class PassedArguments {
  private readonly text: string | undefined;
  private copyText: string | undefined;
  copy: Record<string, unknown>;

  constructor(private readonly passed: Record<string, unknown>, makesCopy: boolean) {
    this.text = serializeArguments(passed);
    this.copyText = this.text;
    this.copy = (makesCopy && this.text !== undefined ? copyArguments(passed) : undefined) ?? passed;
  }

  /** Lets validators see the defaults of the tool's schema, too. */
  async fillIn(read: SchemaReader): Promise<void> {
    if (this.copy === this.passed) return;
    const call = await read(this.copy);
    const filled = call && copyArguments(call.filled);
    if (filled === undefined) return;
    this.copy = filled;
    this.copyText = serializeArguments(filled);
  }

  /** Whether the program changed them since. Without a copy that can't be told from what a validator wrote. */
  haveChanged(): boolean {
    return this.copy !== this.passed && serializeArguments(this.passed) !== this.text;
  }

  /** The program's own object, unless a validator changed the arguments. Rules read this one, so an approval sees every change. */
  forRules(current: Record<string, unknown>): Record<string, unknown> {
    return current === this.copy && serializeArguments(this.copy) === this.copyText ? this.passed : current;
  }

  /** What the tool runs with: the program's own object, with what validators changed. The tool's schema adds the defaults. */
  finish(current: Record<string, unknown>): Record<string, unknown> {
    if (this.copy === this.passed || this.copyText === undefined) return current;
    const given = JSON.parse(this.copyText) as Record<string, unknown>;
    if (current !== this.copy) {
      const isDefault = ([name, value]: [string, unknown]) => !(name in this.passed) && isSameData(given[name], value);
      const entries = Object.entries(current);
      return entries.some(isDefault) ? Object.fromEntries(entries.filter((entry) => !isDefault(entry))) : current;
    }
    for (const name of Object.keys(this.passed)) if (!(name in this.copy)) delete this.passed[name];
    for (const [name, value] of Object.entries(this.copy)) {
      if (!isSameData(given[name], value)) this.passed[name] = value;
    }
    return this.passed;
  }
}

/** Reads each call with the tool's schema once, however often it's checked with the same arguments. */
function readOnce(read: SchemaReader): SchemaReader {
  let last: { text: string | undefined; call: ReturnType<SchemaReader> } | undefined;
  return (args) => {
    const text = serializeArguments(args);
    if (last === undefined || text === undefined || last.text !== text) last = { text, call: read(args) };
    return last.call;
  };
}

function isAllowed({ decision, metadata }: ValidationResult): boolean {
  return decision === 'allow' && metadata?.blocked_in_strict_mode !== true;
}

/** The arguments of a call that the rules checked. */
class CheckedArguments {
  private readonly text: string | undefined;
  /** What the tool gets, when its schema makes something else of the arguments. */
  converted?: Record<string, unknown>;

  constructor(private readonly args: Record<string, unknown>) {
    this.text = serializeArguments(args);
  }

  /** The arguments as they were when the rules saw them. */
  get original(): Record<string, unknown> {
    if (this.converted) return this.converted;
    return this.text === undefined ? this.args : JSON.parse(this.text) as Record<string, unknown>;
  }

  differFrom(current: Record<string, unknown>): boolean {
    return this.text === undefined ? this.args !== current : this.text !== serializeArguments(current);
  }
}

interface CheckOutcome {
  finalResult: ValidationResult;
  finalArguments: Record<string, unknown>;
  /** What finalArguments held when the last check was done. */
  checked: CheckedArguments;
  checkedByRules?: CheckedArguments;
  /** True when the program changed the arguments before every validator had run. */
  isCutShort: boolean;
}

/**
 * Validation engine that runs multiple validators in sequence.
 */
export class ValidationEngine {
  private readonly validators: NamedValidator[] = [];
  private readonly logger: Logger;
  private readonly defaultDecision: 'allow' | 'deny' | 'modify';
  private readonly ruleValidator?: string;
  private readonly checksElsewhere: boolean;
  private readonly onlyRecords: boolean;
  private readonly otelTracer: VetoTracer | null;

  constructor(options: ValidationEngineOptions) {
    this.logger = options.logger;
    this.defaultDecision = options.defaultDecision;
    this.ruleValidator = options.ruleValidator;
    this.checksElsewhere = options.checksElsewhere ?? false;
    this.onlyRecords = options.onlyRecords ?? false;
    this.otelTracer = options.otelTracer ?? null;
  }

  /**
   * Add a validator to the engine.
   *
   * @param validator - Validator function or named validator
   */
  addValidator(validator: Validator | NamedValidator): void {
    const normalized = normalizeValidator(validator, this.validators.length);
    this.validators.push(normalized);
    this.sortValidators();
    this.logger.debug('Validator added', {
      name: normalized.name,
      priority: normalized.priority,
      totalValidators: this.validators.length,
    });
  }

  /**
   * Add multiple validators at once.
   *
   * @param validators - Array of validators to add
   */
  addValidators(validators: Array<Validator | NamedValidator>): void {
    for (const validator of validators) {
      const normalized = normalizeValidator(validator, this.validators.length);
      this.validators.push(normalized);
    }
    this.sortValidators();
    this.logger.debug('Validators added', {
      count: validators.length,
      totalValidators: this.validators.length,
    });
  }

  /**
   * Remove a validator by name.
   *
   * @param name - Name of the validator to remove
   * @returns True if the validator was found and removed
   */
  removeValidator(name: string): boolean {
    const index = this.validators.findIndex((v) => v.name === name);
    if (index !== -1) {
      this.validators.splice(index, 1);
      this.logger.debug('Validator removed', { name });
      return true;
    }
    return false;
  }

  /**
   * Clear all validators.
   */
  clearValidators(): void {
    this.validators.length = 0;
    this.logger.debug('All validators cleared');
  }

  /**
   * Get the current list of validators.
   */
  getValidators(): readonly NamedValidator[] {
    return this.validators;
  }

  /**
   * Run all applicable validators for a tool call.
   *
   * Validators run in priority order. If any validator returns 'deny',
   * validation stops immediately and returns the denial. When a validator
   * changes the arguments, the rules check them again. When the program that
   * made the call changes them, everything runs again. When the tool's schema
   * adds or converts values, the rules check what the tool gets and what the
   * model wrote.
   *
   * @param given - Validation context
   * @returns Aggregated validation result
   */
  async validate({ readCall, ...given }: ValidationContext): Promise<AggregatedValidationResult> {
    const context: ValidationContext = { ...given, progress: given.progress ?? { rateLimits: new Map() } };
    const read = readCall && readOnce(readCall);
    const span = this.otelTracer?.startSpan('veto.validate') ?? null;
    const startTime = performance.now();
    const validatorResults: AggregatedValidationResult['validatorResults'] = [];

    try {
      // Get validators that apply to this tool
      const applicableValidators = this.getApplicableValidators(context.toolName);

      this.logger.debug('Starting validation', {
        toolName: context.toolName,
        callId: context.callId,
        validatorCount: applicableValidators.length,
      });

      // If no validators, return default decision
      if (applicableValidators.length === 0) {
        const defaultResult: ValidationResult = { decision: this.defaultDecision };
        this.logger.debug('No applicable validators, using default decision', {
          decision: this.defaultDecision,
        });
        const totalDurationMs = performance.now() - startTime;
        span?.setAttribute('tool.name', context.toolName);
        span?.setAttribute('veto.decision', defaultResult.decision);
        span?.setAttribute('veto.duration_ms', totalDurationMs);
        span?.end();
        return {
          finalResult: defaultResult,
          finalArguments: context.arguments,
          filledArguments: (await read?.(context.arguments))?.filled ?? context.arguments,
          isCurrent: () => true,
          validatorResults: [],
          totalDurationMs,
        };
      }

      let outcome: CheckOutcome | undefined;
      for (let checks = 1; ; checks += 1) {
        const passed = new PassedArguments(context.arguments, !this.onlyRecords);
        if (read) await passed.fillIn(read);
        outcome = await this.runAll(applicableValidators, context, passed, outcome?.checkedByRules, validatorResults, read);
        if (this.onlyRecords || outcome.finalResult.decision === 'deny') break;
        if (!outcome.isCutShort && !passed.haveChanged() && !outcome.checked.differFrom(outcome.finalArguments)) {
          outcome.finalArguments = passed.finish(outcome.finalArguments);
          outcome.checked = new CheckedArguments(outcome.finalArguments);
          break;
        }
        if (checks === MAX_CHECKS) {
          outcome.finalResult = this.refuseChanging(context);
          break;
        }
      }
      const { finalResult, finalArguments, checked } = outcome;
      const filledArguments = (await read?.(finalArguments))?.filled ?? finalArguments;

      const totalDurationMs = performance.now() - startTime;

      this.logger.debug('Validation complete', {
        toolName: context.toolName,
        callId: context.callId,
        finalDecision: finalResult.decision,
        totalDurationMs: Math.round(totalDurationMs * 100) / 100,
      });

      span?.setAttribute('tool.name', context.toolName);
      span?.setAttribute('veto.decision', finalResult.decision);
      if (finalResult.metadata?.ruleId !== undefined) {
        span?.setAttribute('veto.rule_id', String(finalResult.metadata.ruleId));
      }
      span?.setAttribute('veto.duration_ms', totalDurationMs);
      span?.end();

      return {
        finalResult,
        finalArguments,
        filledArguments,
        isCurrent: () => this.onlyRecords || !checked.differFrom(finalArguments),
        validatorResults,
        totalDurationMs,
      };
    } catch (err) {
      span?.setStatus({ code: 2 }); // SpanStatusCode.ERROR
      span?.end();
      throw err;
    }
  }

  /** Runs every validator once, and the rules again for as long as the arguments changed after them. */
  private async runAll(
    validators: NamedValidator[],
    context: ValidationContext,
    passed: PassedArguments,
    checkedBefore: CheckedArguments | undefined,
    validatorResults: AggregatedValidationResult['validatorResults'],
    read: SchemaReader | undefined
  ): Promise<CheckOutcome> {
    let finalResult: ValidationResult = { decision: 'allow' };
    let approval: ValidationResult | undefined;
    let currentContext: ValidationContext = { ...context, arguments: passed.copy };
    let checkedByRules = checkedBefore;
    let isCutShort = false;

    const runRules = async (rules: NamedValidator): Promise<ValidationResult> => {
      const again = checkedByRules && { previousArguments: checkedByRules.original, hasOnlyKnownValues: false };
      const args = passed.forRules(currentContext.arguments);
      checkedByRules = new CheckedArguments(args);
      const converted = this.checksElsewhere ? undefined : (await read?.(args))?.converted;
      if (!converted) return await this.runValidator(rules, { ...currentContext, arguments: args, ...again }, validatorResults);

      checkedByRules.converted = converted;
      const readContext = { ...currentContext, passedArguments: args };
      const result = await this.runValidator(rules, { ...readContext, arguments: converted, ...again }, validatorResults);
      if (!isAllowed(result)) return result;
      const second = await this.runValidator(rules, {
        ...readContext,
        arguments: args,
        previousArguments: converted,
        hasOnlyKnownValues: true,
      }, validatorResults);
      return isAllowed(second) ? result : second;
    };

    // Run validators in sequence
    for (const validator of validators) {
      isCutShort = passed.haveChanged();
      if (isCutShort) break;

      const result = validator.name === this.ruleValidator
        ? await runRules(validator)
        : await this.runValidator(validator, currentContext, validatorResults);

      if (result.decision === 'deny') {
        // Stop on first denial
        finalResult = result;
        break;
      } else if (result.decision === 'require_approval') {
        approval ??= result;
        // Whoever calls guard() can ask for the approval, so a later denial has to reach them first.
        if (context.source !== 'guard') break;
      } else if (result.decision === 'modify' && result.modifiedArguments) {
        // Update context with modified arguments for next validator
        currentContext = {
          ...currentContext,
          arguments: result.modifiedArguments,
        };
        finalResult = result;
      } else if (result.decision === 'allow' && (result.reason ?? result.metadata) !== undefined) {
        // Continue to next validator
        finalResult = result;
      }
    }

    // Whoever calls guard() never sees what a validator returned, and runs the tool with their own arguments.
    const isGuard = context.source === 'guard';
    if (isGuard) currentContext = { ...currentContext, arguments: passed.copy };

    const rules = validators.find((validator) => validator.name === this.ruleValidator);
    const isOpen = () => (
      !passed.haveChanged() && finalResult.decision !== 'deny' && (isGuard ? !this.onlyRecords : approval === undefined)
    );
    const haveChangedSince = () => checkedByRules?.differFrom(passed.forRules(currentContext.arguments));
    for (let checks = 1; rules && isOpen() && haveChangedSince(); checks += 1) {
      if (checks === MAX_CHECKS) {
        if (!this.onlyRecords) finalResult = this.refuseChanging(context);
        break;
      }
      const result = await runRules(rules);
      if (result.decision === 'require_approval') {
        approval ??= result;
      } else if (result.decision !== 'allow' || result.metadata?.blocked_in_strict_mode === true) {
        finalResult = result;
      }
    }

    if (approval && finalResult.decision !== 'deny') finalResult = approval;
    const finalArguments = currentContext.arguments;
    return { finalResult, finalArguments, checked: new CheckedArguments(finalArguments), checkedByRules, isCutShort };
  }

  private refuseChanging({ toolName, callId }: ValidationContext): ValidationResult {
    this.logger.warn('Tool call denied because its arguments kept changing', { toolName, callId });
    return {
      decision: 'deny',
      reason: `The arguments of ${toolName} kept changing while Veto checked the call. `
        + 'Give each call its own arguments, and make it again.',
    };
  }

  private async runValidator(
    validator: NamedValidator,
    context: ValidationContext,
    validatorResults: AggregatedValidationResult['validatorResults']
  ): Promise<ValidationResult> {
    const startTime = performance.now();

    try {
      const result = this.readAnswer(validator.name, await validator.validate(context), context);
      const durationMs = performance.now() - startTime;

      validatorResults.push({
        validatorName: validator.name,
        result,
        durationMs,
      });

      this.logger.debug('Validator completed', {
        validatorName: validator.name,
        decision: result.decision,
        durationMs: Math.round(durationMs * 100) / 100,
      });

      if (result.decision === 'deny' || result.decision === 'require_approval') {
        this.logger.info(
          result.decision === 'deny'
            ? 'Tool call denied by validator'
            : 'Tool call requires approval by validator',
          {
            toolName: context.toolName,
            callId: context.callId,
            validator: validator.name,
            reason: result.reason,
          }
        );
      }

      return result;
    } catch (error) {
      const errorMessage = error instanceof Error ? error.message : String(error);

      this.logger.error(
        'Validator threw an error',
        {
          validatorName: validator.name,
          toolName: context.toolName,
          callId: context.callId,
        },
        error instanceof Error ? error : new Error(errorMessage)
      );

      // Treat validator errors as denials for safety
      validatorResults.push({
        validatorName: validator.name,
        result: {
          decision: 'deny',
          reason: `Validator error: ${errorMessage}`,
        },
        durationMs: performance.now() - startTime,
      });

      return {
        decision: 'deny',
        reason: `Validator "${validator.name}" threw an error: ${errorMessage}`,
      };
    }
  }

  /** Turns what a validator returned into a decision. An answer Veto doesn't know refuses the call. */
  private readAnswer(validatorName: string, answer: unknown, context: ValidationContext): ValidationResult {
    if (answer === true) return { decision: 'allow' };
    if (answer !== null && typeof answer === 'object' && DECISIONS.has((answer as ValidationResult).decision)) {
      return answer as ValidationResult;
    }

    const ownReason = (answer as { reason?: unknown } | null | undefined)?.reason;
    const reason = `Validator "${validatorName}" returned ${describeAnswer(answer)}, so Veto can't tell whether it allows this call. `
      + 'It has to return an object whose decision is "allow", "deny", "modify" or "require_approval".'
      + (typeof ownReason === 'string' && ownReason ? ` The validator's reason: ${ownReason}` : '');
    if (!this.onlyRecords) return { decision: 'deny', reason };

    this.logger.warn("Tool call would be blocked because a validator's answer can't be read", {
      toolName: context.toolName,
      callId: context.callId,
      reason,
    });
    return { decision: 'allow' };
  }

  /**
   * Sort validators by priority (lower runs first).
   */
  private sortValidators(): void {
    this.validators.sort((a, b) => (a.priority ?? 100) - (b.priority ?? 100));
  }

  /**
   * Get validators that apply to a specific tool.
   */
  private getApplicableValidators(toolName: string): NamedValidator[] {
    return this.validators.filter((validator) => {
      // If no filter specified, validator applies to all tools
      if (!validator.toolFilter || validator.toolFilter.length === 0) {
        return true;
      }
      // Check if tool name is in the filter list
      return validator.toolFilter.includes(toolName);
    });
  }
}

/**
 * Create a simple validator that always allows.
 * Useful as a placeholder or for testing.
 */
export function createPassthroughValidator(): NamedValidator {
  return {
    name: 'passthrough',
    description: 'Allows all tool calls without validation',
    priority: 1000, // Run last
    validate: () => ({ decision: 'allow' }),
  };
}

/**
 * Create a validator that denies specific tools.
 *
 * @param toolNames - Names of tools to deny
 * @param reason - Reason for denial
 */
export function createBlocklistValidator(
  toolNames: string[],
  reason = 'Tool is blocked'
): NamedValidator {
  return {
    name: 'blocklist',
    description: `Blocks tools: ${toolNames.join(', ')}`,
    priority: 1, // Run first
    toolFilter: toolNames,
    validate: (context) => ({
      decision: 'deny',
      reason: `${reason}: ${context.toolName}`,
    }),
  };
}

/**
 * Create a validator that only allows specific tools.
 *
 * @param toolNames - Names of tools to allow
 * @param reason - Reason for denial of other tools
 */
export function createAllowlistValidator(
  toolNames: string[],
  reason = 'Tool is not in allowlist'
): NamedValidator {
  const toolSet = new Set(toolNames);
  return {
    name: 'allowlist',
    description: `Only allows tools: ${toolNames.join(', ')}`,
    priority: 1, // Run first
    validate: (context) => {
      if (toolSet.has(context.toolName)) {
        return { decision: 'allow' };
      }
      return {
        decision: 'deny',
        reason: `${reason}: ${context.toolName}`,
      };
    },
  };
}
