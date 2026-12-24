import { isUnreadableNumber, readNumber } from '../deterministic/numbers.js';
import { show } from '../utils/show.js';
import type { Logger } from '../utils/logger.js';

export interface BudgetConfig {
  max: number;
  currency?: string;
  window?: 'session';
}

export interface ToolCostMap {
  [toolName: string]: number | string;
}

export interface BudgetTrackerOptions {
  config: BudgetConfig;
  costs: ToolCostMap;
  logger: Logger;
  /** Every name a tool goes by. Costs may use any of them. */
  namesOf?: (toolName: string) => string[];
  /** True in the modes that run a tool even when Veto can't tell what it costs. */
  onlyRecords?: boolean;
}

/** Says why a budget can't be applied, or nothing when it can. */
export function describeBudgetProblem(budget: unknown): string | undefined {
  if (budget === undefined || budget === null) return undefined;
  const { max } = budget as { max?: unknown };
  return readNumber(max) === undefined
    ? 'The budget can\'t be applied, because its "max" isn\'t a number. Write it like this: budget: { max: 100 }.'
    : undefined;
}

export interface BudgetStatus {
  spent: number;
  limit: number;
  remaining: number;
  currency: string;
}

export class BudgetExceededError extends Error {
  readonly spent: number;
  readonly limit: number;
  readonly remaining: number;
  readonly toolName: string;
  readonly toolCost: number;

  constructor(
    toolName: string,
    toolCost: number,
    spent: number,
    limit: number,
    message?: string
  ) {
    const remaining = Math.max(0, limit - spent);
    super(
      message
      ?? `Budget exceeded: ${toolName} costs ${toolCost}, but only ${remaining.toFixed(2)} of ${limit.toFixed(2)} remaining`
    );
    this.name = 'BudgetExceededError';
    this.toolName = toolName;
    this.toolCost = toolCost;
    this.spent = spent;
    this.limit = limit;
    this.remaining = remaining;
  }
}

/**
 * Token issued by {@link BudgetTracker.reserveCall}. Pass it to
 * {@link BudgetTracker.releaseReservation} to release the exact reservation
 * idempotently — refunding the same token twice is a safe no-op, which
 * prevents the historical "double-refund silently zeroes ``spent``" footgun
 * around {@link BudgetTracker.refund}.
 */
export interface BudgetReservation {
  readonly toolName: string;
  readonly cost: number;
}

interface MutableReservation {
  toolName: string;
  cost: number;
  released: boolean;
}

export class BudgetTracker {
  private spent = 0;
  private readonly config: BudgetConfig;
  private readonly costs: ToolCostMap;
  private readonly logger: Logger;
  private readonly namesOf: (toolName: string) => string[];
  private readonly onlyRecords: boolean;

  constructor(options: BudgetTrackerOptions) {
    this.config = { ...options.config, max: readNumber(options.config.max) ?? options.config.max };
    this.costs = options.costs;
    this.logger = options.logger;
    this.namesOf = options.namesOf ?? ((toolName) => [toolName]);
    this.onlyRecords = options.onlyRecords ?? false;
  }

  private findCost(toolName: string): number | string | undefined {
    return this.namesOf(toolName).map((name) => this.costs[name]).find((cost) => cost !== undefined);
  }

  /** The cost to hold against the budget. An amount that was sent but can't be read isn't free. */
  private requireCost(toolName: string, args: Record<string, unknown>): number {
    const path = this.findCost(toolName);
    const value = typeof path === 'string' ? this.resolveArgPath(path, args) : undefined;
    if (this.onlyRecords || !isUnreadableNumber(value)) return this.resolveCost(toolName, args);

    const message = `Veto can't check the budget for ${toolName}, because ${String(path)} is ${show(value)} instead of a number.`;
    this.logger.warn(message);
    throw new BudgetExceededError(toolName, NaN, this.spent, this.config.max, message);
  }

  resolveCost(
    toolName: string,
    args: Record<string, unknown>
  ): number {
    const costDef = this.findCost(toolName);
    if (costDef === undefined) return 0;

    if (typeof costDef === 'number') return costDef;

    // Dynamic cost from arguments path (e.g. "args.amount")
    const value = this.resolveArgPath(costDef, args);
    const cost = readNumber(value);
    if (cost !== undefined && cost >= 0) return cost;

    this.logger.warn('Dynamic cost resolved to non-numeric value, defaulting to 0', {
      toolName,
      path: costDef,
      resolved: value,
    });
    return 0;
  }

  private resolveArgPath(
    path: string,
    args: Record<string, unknown>
  ): unknown {
    // Strip leading "args." prefix if present
    const cleanPath = path.startsWith('args.') ? path.slice(5) : path;
    const parts = cleanPath.split('.');

    let current: unknown = args;
    for (const part of parts) {
      if (current === null || current === undefined || typeof current !== 'object') {
        return undefined;
      }
      current = (current as Record<string, unknown>)[part];
    }
    return current;
  }

  check(toolName: string, args: Record<string, unknown>): void {
    const cost = this.requireCost(toolName, args);
    if (cost === 0) return;

    if (this.spent + cost > this.config.max) {
      this.logger.warn('Budget would be exceeded', {
        toolName,
        cost,
        spent: this.spent,
        limit: this.config.max,
      });
      throw new BudgetExceededError(
        toolName,
        cost,
        this.spent,
        this.config.max
      );
    }
  }

  record(toolName: string, args: Record<string, unknown>): number {
    const cost = this.resolveCost(toolName, args);
    this.spent += cost;

    if (cost > 0) {
      this.logger.debug('Budget charge recorded', {
        toolName,
        cost,
        totalSpent: this.spent,
        remaining: this.config.max - this.spent,
      });
    }

    return cost;
  }

  reserve(toolName: string, args: Record<string, unknown>, alreadyReserved = 0): number {
    const cost = this.requireCost(toolName, args) - alreadyReserved;
    if (cost <= 0) return 0;

    if (this.spent + cost > this.config.max) {
      this.logger.warn('Budget would be exceeded', {
        toolName,
        cost,
        spent: this.spent,
        limit: this.config.max,
      });
      throw new BudgetExceededError(
        toolName,
        cost,
        this.spent,
        this.config.max
      );
    }

    this.spent += cost;
    this.logger.debug('Budget reserved', {
      toolName,
      cost,
      totalSpent: this.spent,
      remaining: this.config.max - this.spent,
    });
    return cost;
  }

  /**
   * Token-based reserve. Same effect as {@link reserve} but returns a
   * {@link BudgetReservation} — pass it to {@link releaseReservation} for
   * an idempotent refund. Returns ``null`` when the resolved cost is 0.
   *
   * Prefer this over the legacy ``reserve``/``refund`` pair in new code:
   * tokenised refunds can't accidentally double-spend, which is the main
   * accounting bug ``refund(amount)`` made possible.
   *
   * With ``previousArguments``, what those cost is already reserved for the
   * same call, so only a higher amount adds to it.
   */
  reserveCall(
    toolName: string,
    args: Record<string, unknown>,
    previousArguments?: Record<string, unknown>,
  ): BudgetReservation | null {
    const cost = this.reserve(toolName, args, previousArguments && this.resolveCost(toolName, previousArguments));
    if (cost === 0) return null;
    const reservation: MutableReservation = { toolName, cost, released: false };
    return reservation;
  }

  /**
   * Idempotent counterpart to {@link reserveCall}. Refunding the same token
   * twice is a no-op; refunding ``null`` is a no-op (so callers never need
   * to null-check the reservation they got back).
   */
  releaseReservation(reservation: BudgetReservation | null): void {
    if (reservation === null) return;
    const live = reservation as MutableReservation;
    if (live.released) {
      this.logger.debug('Budget refund ignored — reservation already released', {
        toolName: live.toolName,
        cost: live.cost,
      });
      return;
    }
    live.released = true;
    this.spent = Math.max(0, this.spent - live.cost);
    this.logger.debug('Budget refunded', {
      toolName: live.toolName,
      amount: live.cost,
      totalSpent: this.spent,
      remaining: this.config.max - this.spent,
    });
  }

  /**
   * Legacy refund path. Subtracts ``amount`` from ``spent`` and clamps to 0.
   *
   * NOT idempotent — a buggy caller that fires this twice for the same
   * reservation will silently zero ``spent`` and let subsequent calls
   * bypass the limit. New code should use {@link reserveCall} +
   * {@link releaseReservation} which can't be double-refunded.
   */
  refund(amount: number): void {
    if (amount <= 0) return;
    this.spent = Math.max(0, this.spent - amount);
    this.logger.debug('Budget refunded', {
      amount,
      totalSpent: this.spent,
      remaining: this.config.max - this.spent,
    });
  }

  getStatus(): BudgetStatus {
    return {
      spent: this.spent,
      limit: this.config.max,
      remaining: Math.max(0, this.config.max - this.spent),
      currency: this.config.currency ?? 'USD',
    };
  }

  reset(): void {
    const previous = this.spent;
    this.spent = 0;
    this.logger.debug('Budget reset', { previousSpent: previous });
  }
}
