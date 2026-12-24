import { describe, it, expect, beforeEach, vi } from 'vitest';
import {
  protect as protectInBrowser,
  __resetProtectCacheForTests as resetBrowserCache,
} from '../../src/browser/protect.js';
import { BudgetTracker, BudgetExceededError } from '../../src/core/budget.js';
import { protect, __resetProtectCacheForTests } from '../../src/core/protect.js';

const createMockLogger = () => ({
  debug: vi.fn(),
  info: vi.fn(),
  warn: vi.fn(),
  error: vi.fn(),
});

describe('BudgetTracker', () => {
  let tracker: BudgetTracker;
  let mockLogger: ReturnType<typeof createMockLogger>;

  beforeEach(() => {
    mockLogger = createMockLogger();
    tracker = new BudgetTracker({
      config: { max: 50, currency: 'USD', window: 'session' },
      costs: {
        send_email: 0,
        api_call: 0.01,
        purchase: 'args.amount',
        nested_cost: 'args.order.total',
      },
      logger: mockLogger,
    });
  });

  describe('resolveCost', () => {
    it('should return 0 for tools not in cost map', () => {
      expect(tracker.resolveCost('unknown_tool', {})).toBe(0);
    });

    it('should return 0 for tools with zero cost', () => {
      expect(tracker.resolveCost('send_email', {})).toBe(0);
    });

    it('should return fixed numeric cost', () => {
      expect(tracker.resolveCost('api_call', {})).toBe(0.01);
    });

    it('should resolve dynamic cost from args', () => {
      expect(tracker.resolveCost('purchase', { amount: 25.50 })).toBe(25.50);
    });

    it('should resolve nested arg paths', () => {
      expect(tracker.resolveCost('nested_cost', { order: { total: 99.99 } })).toBe(99.99);
    });

    it('should return 0 for missing arg path', () => {
      expect(tracker.resolveCost('purchase', {})).toBe(0);
    });

    it('should return 0 for non-numeric resolved value', () => {
      expect(tracker.resolveCost('purchase', { amount: 'not-a-number' })).toBe(0);
      expect(mockLogger.warn).toHaveBeenCalled();
    });

    it('should return 0 for negative resolved value', () => {
      expect(tracker.resolveCost('purchase', { amount: -5 })).toBe(0);
    });

    it('should return 0 for NaN resolved value', () => {
      expect(tracker.resolveCost('purchase', { amount: NaN })).toBe(0);
    });

    it('should return 0 for Infinity resolved value', () => {
      expect(tracker.resolveCost('purchase', { amount: Infinity })).toBe(0);
    });
  });

  describe('check', () => {
    it('should not throw when within budget', () => {
      expect(() => tracker.check('api_call', {})).not.toThrow();
    });

    it('should not throw for zero-cost tools', () => {
      expect(() => tracker.check('send_email', {})).not.toThrow();
    });

    it('should throw BudgetExceededError when over budget', () => {
      // Spend most of the budget
      tracker.record('purchase', { amount: 49 });

      expect(() => tracker.check('purchase', { amount: 2 })).toThrow(BudgetExceededError);
    });

    it('should include correct fields in BudgetExceededError', () => {
      tracker.record('purchase', { amount: 45 });

      try {
        tracker.check('purchase', { amount: 10 });
        expect.fail('Should have thrown');
      } catch (e) {
        expect(e).toBeInstanceOf(BudgetExceededError);
        const err = e as BudgetExceededError;
        expect(err.toolName).toBe('purchase');
        expect(err.toolCost).toBe(10);
        expect(err.spent).toBe(45);
        expect(err.limit).toBe(50);
        expect(err.remaining).toBe(5);
      }
    });

    it('should not throw for unknown tools (cost is 0)', () => {
      tracker.record('purchase', { amount: 50 });
      expect(() => tracker.check('unknown_tool', {})).not.toThrow();
    });
  });

  describe('record', () => {
    it('should accumulate costs', () => {
      tracker.record('api_call', {});
      tracker.record('api_call', {});
      tracker.record('api_call', {});

      const status = tracker.getStatus();
      expect(status.spent).toBeCloseTo(0.03);
    });

    it('should return the cost that was recorded', () => {
      const cost = tracker.record('purchase', { amount: 10 });
      expect(cost).toBe(10);
    });

    it('should return 0 for zero-cost tools', () => {
      const cost = tracker.record('send_email', {});
      expect(cost).toBe(0);
    });

    it('should handle dynamic costs from arguments', () => {
      tracker.record('purchase', { amount: 15 });
      tracker.record('purchase', { amount: 20 });

      const status = tracker.getStatus();
      expect(status.spent).toBe(35);
      expect(status.remaining).toBe(15);
    });
  });

  describe('getStatus', () => {
    it('should return initial status', () => {
      const status = tracker.getStatus();

      expect(status.spent).toBe(0);
      expect(status.limit).toBe(50);
      expect(status.remaining).toBe(50);
      expect(status.currency).toBe('USD');
    });

    it('should reflect spending', () => {
      tracker.record('purchase', { amount: 30 });

      const status = tracker.getStatus();
      expect(status.spent).toBe(30);
      expect(status.remaining).toBe(20);
    });

    it('should clamp remaining to 0 when overspent', () => {
      // Record at exactly the limit
      tracker.record('purchase', { amount: 50 });

      const status = tracker.getStatus();
      expect(status.remaining).toBe(0);
    });

    it('should default currency to USD', () => {
      const noCurrencyTracker = new BudgetTracker({
        config: { max: 100 },
        costs: {},
        logger: mockLogger,
      });

      expect(noCurrencyTracker.getStatus().currency).toBe('USD');
    });
  });

  describe('reset', () => {
    it('should clear spent amount', () => {
      tracker.record('purchase', { amount: 30 });
      tracker.reset();

      const status = tracker.getStatus();
      expect(status.spent).toBe(0);
      expect(status.remaining).toBe(50);
    });

    it('should allow spending again after reset', () => {
      tracker.record('purchase', { amount: 49 });
      tracker.reset();

      expect(() => tracker.check('purchase', { amount: 49 })).not.toThrow();
    });
  });

  describe('reserve', () => {
    it('should atomically check and deduct cost', () => {
      const cost = tracker.reserve('purchase', { amount: 20 });
      expect(cost).toBe(20);

      const status = tracker.getStatus();
      expect(status.spent).toBe(20);
      expect(status.remaining).toBe(30);
    });

    it('should return 0 for zero-cost tools without modifying spent', () => {
      const cost = tracker.reserve('send_email', {});
      expect(cost).toBe(0);
      expect(tracker.getStatus().spent).toBe(0);
    });

    it('should throw BudgetExceededError without deducting when over budget', () => {
      tracker.reserve('purchase', { amount: 45 });

      expect(() => tracker.reserve('purchase', { amount: 10 })).toThrow(BudgetExceededError);
      // Spent should remain at 45, not 55
      expect(tracker.getStatus().spent).toBe(45);
    });

    it('should prevent concurrent overrun by deducting immediately', () => {
      // Simulate two concurrent calls both trying to reserve 30 out of 50
      tracker.reserve('purchase', { amount: 30 });
      // Second reserve should fail because 30 + 30 > 50
      expect(() => tracker.reserve('purchase', { amount: 30 })).toThrow(BudgetExceededError);
      expect(tracker.getStatus().spent).toBe(30);
    });
  });

  describe('refund', () => {
    it('should restore spent amount', () => {
      tracker.reserve('purchase', { amount: 30 });
      tracker.refund(30);

      expect(tracker.getStatus().spent).toBe(0);
      expect(tracker.getStatus().remaining).toBe(50);
    });

    it('should not go below zero', () => {
      tracker.reserve('purchase', { amount: 5 });
      tracker.refund(10);

      expect(tracker.getStatus().spent).toBe(0);
    });

    it('should be a no-op for zero or negative amounts', () => {
      tracker.reserve('purchase', { amount: 20 });
      tracker.refund(0);
      expect(tracker.getStatus().spent).toBe(20);

      tracker.refund(-5);
      expect(tracker.getStatus().spent).toBe(20);
    });

    it('should allow re-reserving after refund', () => {
      tracker.reserve('purchase', { amount: 45 });
      // Would fail without refund
      expect(() => tracker.reserve('purchase', { amount: 10 })).toThrow(BudgetExceededError);

      tracker.refund(45);
      // Now should succeed
      expect(() => tracker.reserve('purchase', { amount: 10 })).not.toThrow();
      expect(tracker.getStatus().spent).toBe(10);
    });
  });

  describe('BudgetExceededError', () => {
    it('should have correct name', () => {
      const err = new BudgetExceededError('tool', 10, 45, 50);
      expect(err.name).toBe('BudgetExceededError');
    });

    it('should have descriptive message', () => {
      const err = new BudgetExceededError('purchase', 10, 45, 50);
      expect(err.message).toContain('purchase');
      expect(err.message).toContain('10');
      expect(err.message).toContain('5.00');
      expect(err.message).toContain('50.00');
    });

    it('should be instanceof Error', () => {
      const err = new BudgetExceededError('tool', 1, 0, 0);
      expect(err).toBeInstanceOf(Error);
    });
  });
});

describe.each([['Node', protect], ['browser', protectInBrowser]])('protect() with a budget, %s build', (_build, protectTools) => {
  async function pay(args: unknown, options: Record<string, unknown> = {}): Promise<unknown> {
    const [tool] = await protectTools([{ name: 'purchase', execute: async () => 'paid' }], {
      rules: [], budget: { max: 100 }, costs: { purchase: 'args.amount' }, logLevel: 'silent', ...options,
    } as never) as unknown as Array<{ execute: (args: unknown) => Promise<unknown> }>;
    return tool.execute(args);
  }

  beforeEach(() => {
    __resetProtectCacheForTests();
    resetBrowserCache();
  });

  it.each([5000, '5000', ' 5000 ', '5e3'])('stops a purchase of %j', async (amount) => {
    await expect(pay({ amount })).rejects.toThrow('Budget exceeded: purchase costs 5000, but only 100.00 of 100.00 remaining');
  });

  it.each([['5,000', '"5,000"'], ['$5000', '"$5000"'], [[5000], '[5000]'], [{ value: 5000 }, '{"value":5000}'], [true, 'true']])(
    'stops a purchase when it cannot read the amount %j',
    async (amount, shown) => {
      await expect(pay({ amount })).rejects.toThrow(
        `Veto can't check the budget for purchase, because args.amount is ${shown} instead of a number.`
      );
    }
  );

  it.each([{ amount: 50 }, { amount: '50' }, { amount: '' }, { amount: null }, {}])('allows %j', async (args) => {
    await expect(pay(args)).resolves.toBe('paid');
  });

  it('needs no rules', async () => {
    await expect(pay({ amount: 50 }, { rules: undefined })).resolves.toBe('paid');
    await expect(pay({ amount: 5000 }, { rules: undefined })).rejects.toThrow('Budget exceeded');
  });

  it('reads a limit in quotes, and refuses every call when the limit is not a number', async () => {
    await expect(pay({ amount: 5000 }, { budget: { max: '100' } })).rejects.toThrow('but only 100.00 of 100.00 remaining');
    await expect(pay({ amount: 50 }, { budget: { max: '100' } })).resolves.toBe('paid');
    await expect(pay({ amount: 1 }, { budget: { max: '100 dollars' } })).rejects.toThrow('its "max" isn\'t a number');
  });

  it.each(['log', 'shadow'])('counts an amount it cannot read as 0 in %s mode', async (mode) => {
    await expect(pay({ amount: '5,000' }, { mode })).resolves.toBe('paid');
  });
});
