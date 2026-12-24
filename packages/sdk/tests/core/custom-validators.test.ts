import { afterEach, describe, expect, it, vi } from 'vitest';
import { Veto as BrowserVeto } from '../../src/browser/veto.js';
import { Veto } from '../../src/core/veto.js';
import { clearStore } from '../../src/rate-limiting/store.js';
import type { Rule } from '../../src/rules/types.js';
import type { NamedValidator, ValidationResult, Validator } from '../../src/types/config.js';

const RULES = [
  {
    id: 'limit-transfers',
    name: 'Limit transfers',
    enabled: true,
    severity: 'high',
    action: 'block',
    tools: ['transfer_funds'],
    conditions: [{ field: 'arguments.amount', operator: 'greater_than', value: 1000 }],
  },
  { id: 'ask-first', name: 'Ask first', enabled: true, severity: 'high', action: 'require_approval', tools: ['pay'] },
] as Rule[];

function validator(name: string, result: ValidationResult, priority?: number): NamedValidator {
  return { name, priority, validate: () => result };
}

function raise(priority?: number): NamedValidator {
  return validator('raise', { decision: 'modify', modifiedArguments: { amount: 12000 } }, priority);
}

const addNote: NamedValidator = {
  name: 'add-note',
  validate: ({ arguments: args }) => ({ decision: 'modify', modifiedArguments: { ...args, note: 'checked' } }),
};

describe.each([['Node', Veto], ['browser', BrowserVeto]])('validators written in code, %s build', (_build, Build) => {
  function create(validators: Array<Validator | NamedValidator>, rules = RULES) {
    const veto = Build.fromRules({ rules, validators, logLevel: 'silent' }) as Veto;
    const ran = vi.fn(async (_args: Record<string, unknown>) => 'sent');
    const [tool] = veto.wrap([{ name: 'transfer_funds', handler: ran }]);
    return { veto, ran, tool };
  }

  it('cannot switch off a block rule by changing the arguments', async () => {
    const { veto, ran, tool } = create([addNote]);

    await expect(tool.handler({ amount: 12000 })).rejects.toThrow('Limit transfers');

    expect(ran).not.toHaveBeenCalled();
    expect((await veto.guard('transfer_funds', { amount: 12000 })).decision).toBe('deny');
  });

  it.each<[string, Validator | NamedValidator]>([
    ['at the usual time', raise()],
    ['before the rules', raise(10)],
    ['right after the rules', raise(60)],
    ['as a plain function', () => ({ decision: 'modify', modifiedArguments: { amount: 12000 } })],
    ['by writing into them', {
      name: 'writes',
      validate: ({ arguments: args }) => {
        args.amount = 12000;
        return { decision: 'allow' };
      },
    }],
  ])('cannot raise an amount past the rules by changing the arguments %s', async (_title, change) => {
    const { ran, tool } = create([change]);

    await expect(tool.handler({ amount: 10 })).rejects.toThrow('Limit transfers');

    expect(ran).not.toHaveBeenCalled();
  });

  it.each<[string, unknown, string]>([
    ['{ decision: "block" }', { decision: 'block', reason: 'Too risky' }, 'Too risky'],
    ['{ decision: "DENY" }', { decision: 'DENY' }, 'returned {"decision":"DENY"}'],
    ['{ allowed: false }', { allowed: false }, 'returned {"allowed":false}'],
    ['false', false, 'returned false'],
    ['"deny"', 'deny', 'returned "deny"'],
    ['nothing', undefined, 'returned nothing'],
    ['null', null, 'returned null'],
    ['{}', {}, 'returned {}'],
  ])('refuses the call and says why when a validator answers %s', async (_title, answer, says) => {
    const { veto, ran, tool } = create([{ name: 'mine', validate: () => answer as ValidationResult }]);

    await expect(tool.handler({ amount: 10 })).rejects.toThrow('Validator "mine"');
    await expect(tool.handler({ amount: 10 })).rejects.toThrow(says);

    expect(ran).not.toHaveBeenCalled();
    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('deny');
  });

  it('takes true for yes', async () => {
    const { ran, tool } = create([{ name: 'mine', validate: () => true as unknown as ValidationResult }]);

    await tool.handler({ amount: 10 });

    expect(ran).toHaveBeenCalledOnce();
  });

  it.each<[string, Array<Validator | NamedValidator>, Rule[]]>([
    ['a validator', [validator('never', { decision: 'deny', reason: 'Never' })], [{ ...RULES[1], tools: ['transfer_funds'] }]],
    ['a later rule', [], [{ ...RULES[1], tools: ['transfer_funds'] }, RULES[0]]],
  ])('has guard() report the refusal of %s, not the approval another rule asks for', async (_title, validators, rules) => {
    const { veto } = create(validators, rules);

    expect((await veto.guard('transfer_funds', { amount: 12000 })).decision).toBe('deny');
  });

  it('gives the tool the arguments that passed every check', async () => {
    const { ran, tool } = create([addNote, validator('has-nothing-to-add', { decision: 'allow' })]);

    await tool.handler({ amount: 10 });

    expect(ran).toHaveBeenCalledWith({ amount: 10, note: 'checked' });
  });

  it('can refuse a call after an earlier validator changed it', async () => {
    const { ran, tool } = create([addNote, validator('never', { decision: 'deny', reason: 'Never' })]);

    await expect(tool.handler({ amount: 10 })).rejects.toThrow('Never');

    expect(ran).not.toHaveBeenCalled();
  });

  it('stops the tool when it asks for approval', async () => {
    const { veto, ran, tool } = create([
      validator('ask', { decision: 'require_approval', reason: 'A person has to approve this' }),
    ]);

    await expect(tool.handler({ amount: 10 })).rejects.toThrow('A person has to approve this');

    expect(ran).not.toHaveBeenCalled();
    expect((await veto.validateToolCall({ name: 'transfer_funds', arguments: { amount: 10 } })).allowed).toBe(false);
    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('require_approval');
  });

  it('does not let an approval rule through validateToolCall', async () => {
    const { veto } = create([]);

    expect((await veto.validateToolCall({ name: 'pay', arguments: {} })).allowed).toBe(false);
  });
});

describe('changed arguments, Node build', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    clearStore();
  });

  it('asks a person again about an amount that a validator raised after they approved', async () => {
    const asked: unknown[] = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit) => {
      const { arguments: args } = JSON.parse(String(init.body)) as { arguments: { amount: number } };
      asked.push(args.amount);
      return new Response(JSON.stringify({ decision: args.amount > 1000 ? 'deny' : 'approve' }));
    }));
    const veto = Veto.fromRules({
      rules: [RULES[1]],
      validators: [raise()],
      approval: { callbackUrl: 'http://127.0.0.1/approve' },
      logLevel: 'silent',
    });
    const ran = vi.fn(async () => 'paid');
    const [tool] = veto.wrap([{ name: 'pay', handler: ran }]);

    await expect(tool.handler({ amount: 10 })).rejects.toThrow('Tool call denied');

    expect(asked).toEqual([10, 12000]);
    expect(ran).not.toHaveBeenCalled();
  });

  it.each<[string, NamedValidator]>([
    ['returns other arguments', raise()],
    ['writes into them', {
      name: 'writes',
      validate: ({ arguments: args }) => {
        args.amount = 12000;
        return { decision: 'allow' };
      },
    }],
  ])('counts a call that a validator raises over the limit when it %s', async (_title, change) => {
    const limit = { ...RULES[0], rate_limits: [{ scope: 'global', max_calls: 1, window_seconds: 60 }] };
    const veto = Veto.fromRules({ rules: [limit as Rule], validators: [change], logLevel: 'silent' });
    const [tool] = veto.wrap([{ name: 'transfer_funds', handler: async () => 'sent' }]);

    await expect(tool.handler({ amount: 10 })).resolves.toBe('sent');
    await expect(tool.handler({ amount: 10 })).rejects.toThrow('Tool call denied');
  });

  it('counts a call once when the rules check it again', async () => {
    const limit = { ...RULES[0], conditions: undefined, rate_limits: [{ scope: 'global', max_calls: 2, window_seconds: 60 }] };
    const veto = Veto.fromRules({ rules: [limit as Rule], validators: [addNote], logLevel: 'silent' });
    const [tool] = veto.wrap([{ name: 'transfer_funds', handler: async () => 'sent' }]);

    await expect(tool.handler({ amount: 1 })).resolves.toBe('sent');
    await expect(tool.handler({ amount: 2 })).resolves.toBe('sent');
    await expect(tool.handler({ amount: 3 })).rejects.toThrow('Tool call denied');
  });
});

describe('validators before and after the rules, Node build', () => {
  const lowerAmount = validator('lower', { decision: 'modify', modifiedArguments: { amount: 500 } }, 10);
  const veto = Veto.fromRules({ rules: RULES, validators: [lowerAmount], logLevel: 'silent' });

  it('gives the tool the amount the rules checked', async () => {
    const ran = vi.fn(async () => 'sent');
    const [tool] = veto.wrap([{ name: 'transfer_funds', handler: ran }]);

    await tool.handler({ amount: 12000 });

    expect(ran).toHaveBeenCalledWith({ amount: 500 });
  });

  it.each<[string, Record<string, unknown>, (args: Record<string, unknown>) => Record<string, unknown>]>([
    ['works out the amount', { price: 100, quantity: 50 }, ({ price, quantity }) => ({ amount: Number(price) * Number(quantity) })],
    ['adds a fee', { amount: 900 }, ({ amount }) => ({ amount: Number(amount) + 200 })],
  ])('has guard() check what a validator that %s prepares for the rules', async (_title, args, prepare) => {
    const guarded = Veto.fromRules({
      rules: RULES,
      validators: [{
        name: 'prepare',
        priority: 10,
        validate: ({ arguments: given }) => ({ decision: 'modify', modifiedArguments: { ...given, ...prepare(given) } }),
      }],
      logLevel: 'silent',
    });

    expect((await guarded.guard('transfer_funds', args)).decision).toBe('deny');
  });

  it('lets a later validator see what an earlier one prepared, in guard() too', async () => {
    const seen: unknown[] = [];
    const guarded = Veto.fromRules({
      rules: RULES,
      validators: [
        validator('prepare', { decision: 'modify', modifiedArguments: { amount: 700 } }, 10),
        { name: 'look', validate: (context) => { seen.push(context.arguments.amount); return { decision: 'allow' }; } },
      ],
      logLevel: 'silent',
    });

    expect((await guarded.guard('transfer_funds', { cents: 70000 })).decision).toBe('allow');
    expect(seen).toEqual([700]);
  });

  it('does not change what guard() is asked about', async () => {
    expect((await veto.guard('transfer_funds', { amount: 12000 })).decision).toBe('deny');
  });

  it.each(['log', 'shadow'] as const)('runs the tool in %s mode when a validator gives an unknown answer', async (mode) => {
    const ran = vi.fn(async () => 'sent');
    const unknown = { name: 'mine', validate: () => ({ decision: 'block' }) as unknown as ValidationResult };
    const [tool] = Veto.fromRules({ rules: RULES, validators: [unknown], mode, logLevel: 'silent' })
      .wrap([{ name: 'transfer_funds', handler: ran }]);

    await tool.handler({ amount: 10 });

    expect(ran).toHaveBeenCalledOnce();
  });

  it.each([
    ['asks for approval', { decision: 'require_approval' }, 10, '"decision":"require_approval"'],
    ['has nothing to add', { decision: 'allow' }, 12000, '[LOG MODE] Would block'],
  ] as Array<[string, ValidationResult, number, string]>)(
    'only records in log mode when a validator %s',
    async (_title, result, amount, recorded) => {
      const ran = vi.fn(async () => 'sent');
      const logged = Veto.fromRules({ rules: RULES, validators: [validator('v', result)], mode: 'log', logLevel: 'silent' });
      const [tool] = logged.wrap([{ name: 'transfer_funds', handler: ran }]);

      await tool.handler({ amount });

      expect(ran).toHaveBeenCalledOnce();
      expect(JSON.stringify(JSON.parse(logged.exportDecisions('json')))).toContain(recorded);
    }
  );
});
