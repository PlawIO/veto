import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Veto as BrowserVeto } from '../../src/browser/veto.js';
import { Veto, type VetoMode } from '../../src/core/veto.js';
import { evaluateRulesLocally } from '../../src/rules/local-evaluator.js';
import type { Rule } from '../../src/rules/types.js';

const RULE: Rule = {
  id: 'large-transfers',
  name: 'Block transfers over $1,000',
  enabled: true,
  severity: 'high',
  action: 'block',
  tools: ['transfer'],
  conditions: [{ field: 'arguments.amount', operator: 'greater_than', value: 1000 }],
};

const OVER_THE_LIMIT = [12000, 12000n, '12000', ' 12000.50 ', '+12000', '1.2e4', '1000.01'];
const UNREADABLE = ['12,000', '$12000', '12_000', '12k', '0x2EE0', 'Infinity', 'all', true, NaN, Infinity, [12000], { value: 12000 }];
const WITHIN_THE_LIMIT = [10, 1000, '10', '1000', '1e2', '-5', '', '  ', null, undefined];

let vetoDir = '';

beforeEach(() => {
  vetoDir = join(mkdtempSync(join(tmpdir(), 'veto-amounts-')), 'veto');
});

afterEach(() => {
  rmSync(join(vetoDir, '..'), { recursive: true, force: true });
});

async function createVeto(rules: Rule[] = [RULE], mode: VetoMode = 'strict'): Promise<Veto> {
  mkdirSync(join(vetoDir, 'rules'), { recursive: true });
  writeFileSync(join(vetoDir, 'veto.config.yaml'), `version: "1.0"\nmode: ${mode}\nvalidation:\n  mode: local\n`);
  writeFileSync(join(vetoDir, 'rules', 'rules.yaml'), JSON.stringify({ version: '1.0', rules }));
  return Veto.init({ configDir: vetoDir, logLevel: 'silent' });
}

function withLimit(operator: string, value: number, action: Rule['action'] = 'block'): Rule {
  return { ...RULE, action, conditions: [{ field: 'arguments.amount', operator, value }] } as Rule;
}

describe('amounts sent as text', () => {
  it('stops an amount over the limit, whether it is a number or text', async () => {
    const veto = await createVeto();
    for (const amount of OVER_THE_LIMIT) {
      const result = await veto.guard('transfer', { amount });
      expect([amount, result.decision, result.reason]).toEqual([amount, 'deny', 'Matched rule: Block transfers over $1,000']);
    }
  });

  it('stops an amount it cannot read as a number and says so', async () => {
    const veto = await createVeto();
    for (const amount of UNREADABLE) {
      const result = await veto.guard('transfer', { amount });
      expect([amount, result.decision]).toEqual([amount, 'deny']);
      expect(result.reason).toContain('arguments.amount is');
    }
    expect((await veto.guard('transfer', { amount: '12,000' })).reason)
      .toBe('Matched rule: Block transfers over $1,000 (arguments.amount is "12,000", which Veto can\'t read as a number)');
    expect((await veto.guard('transfer', { amount: [12000] })).reason)
      .toBe('Matched rule: Block transfers over $1,000 (arguments.amount isn\'t a number)');
  });

  it('allows an amount within the limit, and a call without one', async () => {
    const veto = await createVeto();
    for (const amount of WITHIN_THE_LIMIT) {
      expect([amount, (await veto.guard('transfer', { amount })).decision]).toEqual([amount, 'allow']);
    }
    expect((await veto.guard('transfer', {})).decision).toBe('allow');
  });

  it('does not run a wrapped tool with an amount over the limit in text', async () => {
    const veto = await createVeto();
    const sent: unknown[] = [];
    const [transfer] = veto.wrap([{ name: 'transfer', handler: async (args: { amount: unknown }) => { sent.push(args.amount); } }]);
    await expect(transfer.handler({ amount: '12000' })).rejects.toThrow('Block transfers over $1,000');
    await expect(transfer.handler({ amount: '12,000' })).rejects.toThrow('which Veto can\'t read as a number');
    await transfer.handler({ amount: '10' });
    expect(sent).toEqual(['10']);
  });

  it.each([
    ['greater_than_or_equal', 1000, '1000', '999'],
    ['less_than', 10, '5', '10'],
    ['less_than_or_equal', 10, '10', '11'],
  ])('reads text for %s', async (operator, limit, stopped, allowed) => {
    const veto = await createVeto([withLimit(operator, limit)]);
    expect((await veto.guard('transfer', { amount: stopped })).decision).toBe('deny');
    expect((await veto.guard('transfer', { amount: 'twelve' })).decision).toBe('deny');
    expect((await veto.guard('transfer', { amount: allowed })).decision).toBe('allow');
  });

  it('asks for approval when the amount is text', async () => {
    const veto = await createVeto([withLimit('greater_than', 1000, 'require_approval')]);
    expect((await veto.guard('transfer', { amount: '12000' })).decision).toBe('require_approval');
    expect((await veto.guard('transfer', { amount: '12,000' })).decision).toBe('require_approval');
    expect((await veto.guard('transfer', { amount: '10' })).decision).toBe('allow');
  });

  it('compares text with a share of another number', async () => {
    const share = { ...RULE, conditions: [{ field: 'arguments.amount', operator: 'percent_of', value: 10, reference: 'arguments.balance' }] } as Rule;
    const veto = await createVeto([share]);
    expect((await veto.guard('transfer', { amount: '200', balance: 1000 })).decision).toBe('deny');
    expect((await veto.guard('transfer', { amount: '2,000', balance: 1000 })).decision).toBe('deny');
    expect((await veto.guard('transfer', { amount: '50', balance: 1000 })).decision).toBe('allow');
  });

  it('compares with a share exactly, also when the other number is negative', async () => {
    const share = (value: number) => ({
      ...RULE, conditions: [{ field: 'arguments.amount', operator: 'percent_of', value, reference: 'arguments.balance' }],
    }) as Rule;
    const decide = async (percent: number, amount: number, balance: number) => {
      const node = await createVeto([share(percent)]);
      const browser = BrowserVeto.fromRules({ rules: [share(percent)], logLevel: 'silent' });
      return [(await node.guard('transfer', { amount, balance })).decision, (await browser.guard('transfer', { amount, balance })).decision];
    };

    expect(await decide(10, 5000, -500)).toEqual(['deny', 'deny']);
    for (const percent of [7, 14, 28, 55, 56, 110]) {
      expect([percent, await decide(percent, percent, 100)]).toEqual([percent, ['allow', 'allow']]);
      expect([percent, await decide(percent, percent + 0.01, 100)]).toEqual([percent, ['deny', 'deny']]);
    }
  });

  it('stops an amount when it cannot read what the amount is a share of', async () => {
    const share = { ...RULE, conditions: [{ field: 'arguments.amount', operator: 'percent_of', value: 10, reference: 'arguments.balance' }] } as Rule;
    const browser = BrowserVeto.fromRules({ rules: [share], logLevel: 'silent' });
    const veto = await createVeto([share]);

    for (const balance of ['1,000', '$1000', [1000], true]) {
      for (const build of [veto, browser]) {
        const result = await build.guard('transfer', { amount: 50, balance });
        expect([balance, result.decision]).toEqual([balance, 'deny']);
        expect(result.reason).toContain('arguments.balance');
      }
      expect(evaluateRulesLocally([share], 'transfer', { arguments: { amount: 50, balance } }).decision).toBe('deny');
    }
    for (const balance of [1000, '1000', 0, '', null, undefined]) {
      expect([balance, (await veto.guard('transfer', { amount: 50, balance })).decision]).toEqual([balance, 'allow']);
    }
  });

  it('stops an amount that an expression cannot compare in the browser build', async () => {
    const veto = BrowserVeto.fromRules({ rules: [{ ...RULE, conditions: [{ expression: 'arguments.amount > 1000' }] }], logLevel: 'silent' });

    for (const amount of ['12,000', '$12000', [12000], { value: 12000 }]) {
      const result = await veto.guard('transfer', { amount });
      expect([amount, result.decision]).toEqual([amount, 'deny']);
      expect(result.reason).toContain('can\'t be checked');
    }
    expect((await veto.guard('transfer', { amount: '12000' })).decision).toBe('deny');
    for (const amount of [10, '10', null, undefined]) {
      expect([amount, (await veto.guard('transfer', { amount })).decision]).toEqual([amount, 'allow']);
    }
  });

  it('leaves the call alone when another condition rules it out', async () => {
    const veto = await createVeto([{ ...RULE, conditions: [...RULE.conditions!, { field: 'arguments.currency', operator: 'equals', value: 'USD' }] }]);
    expect((await veto.guard('transfer', { amount: '12,000', currency: 'EUR' })).decision).toBe('allow');
    expect((await veto.guard('transfer', { amount: '12,000', currency: 'USD' })).decision).toBe('deny');
  });

  it.each(['log', 'shadow'] as const)('keeps running and records it in %s mode', async (mode) => {
    const veto = await createVeto([RULE], mode);
    const [transfer] = veto.wrap([{ name: 'transfer', handler: async () => 'sent' }]);
    await expect(transfer.handler({ amount: '12,000' })).resolves.toBe('sent');
  });

  it('counts an earlier amount in text against a rule about earlier calls', async () => {
    const later: Rule = {
      ...RULE,
      id: 'no-withdrawal-after-large-deposit',
      tools: ['withdraw'],
      conditions: undefined,
      blocked_by: [{ tool: 'deposit', conditions: [{ field: 'arguments.amount', operator: 'greater_than', value: 1000 }] }],
    };
    for (const [amount, ran] of [['12000', false], ['12,000', false], ['10', true]] as const) {
      const veto = await createVeto([later]);
      const [deposit, withdraw] = veto.wrap([
        { name: 'deposit', handler: async () => 'done' },
        { name: 'withdraw', handler: async () => 'done' },
      ]);
      await deposit.handler({ amount });
      expect([amount, await withdraw.handler({}).then(() => true, () => false)]).toEqual([amount, ran]);
    }
  });

  it('gives the same answers in the browser build and in evaluateRulesLocally', async () => {
    const veto = BrowserVeto.fromRules({ rules: [RULE], logLevel: 'silent' });
    for (const [amounts, decision, local] of [
      [[...OVER_THE_LIMIT, ...UNREADABLE], 'deny', 'deny'],
      [WITHIN_THE_LIMIT, 'allow', null],
    ] as const) {
      for (const amount of amounts) {
        expect([amount, (await veto.guard('transfer', { amount })).decision]).toEqual([amount, decision]);
        expect([amount, evaluateRulesLocally([RULE], 'transfer', { arguments: { amount } }).decision]).toEqual([amount, local]);
      }
    }
  });

  it('does not let an unreadable amount satisfy a rule that allows', () => {
    const allow = withLimit('less_than', 100, 'allow');
    expect(evaluateRulesLocally([allow], 'transfer', { arguments: { amount: '50' } }).decision).toBe('allow');
    expect(evaluateRulesLocally([allow], 'transfer', { arguments: { amount: 'all' } }).decision).toBeNull();
  });
});
