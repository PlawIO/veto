import { describe, expect, it, vi } from 'vitest';
import { Veto as BrowserVeto } from '../../src/browser/veto.js';
import { Veto } from '../../src/core/veto.js';
import type { Rule } from '../../src/rules/types.js';
import type { NamedValidator, ValidationResult } from '../../src/types/config.js';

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

const addNote: NamedValidator = {
  name: 'add-note',
  validate: ({ arguments: args }) => ({ decision: 'modify', modifiedArguments: { ...args, note: 'checked' } }),
};

describe.each([['Node', Veto], ['browser', BrowserVeto]])('validators written in code, %s build', (_build, Build) => {
  function create(validators: NamedValidator[]) {
    const veto = Build.fromRules({ rules: RULES, validators, logLevel: 'silent' }) as Veto;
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

describe('validators before and after the rules, Node build', () => {
  const lowerAmount = validator('lower', { decision: 'modify', modifiedArguments: { amount: 500 } }, 10);
  const veto = Veto.fromRules({ rules: RULES, validators: [lowerAmount], logLevel: 'silent' });

  it('gives the tool the amount the rules checked', async () => {
    const ran = vi.fn(async () => 'sent');
    const [tool] = veto.wrap([{ name: 'transfer_funds', handler: ran }]);

    await tool.handler({ amount: 12000 });

    expect(ran).toHaveBeenCalledWith({ amount: 500 });
  });

  it('does not change what guard() is asked about', async () => {
    expect((await veto.guard('transfer_funds', { amount: 12000 })).decision).toBe('deny');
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
