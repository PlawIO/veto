import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { protect, Veto, wrapAction, type Rule } from '../index.js';
import { __resetProtectCacheForTests } from '../protect.js';

const LARGE_TRANSFER = { amount: 12000 };

function transferRule(change: Record<string, unknown> = {}): Rule {
  return {
    id: 'block-large-transfers',
    name: 'Block transfers over $1,000',
    action: 'block',
    tools: ['transfer_funds'],
    conditions: [{ field: 'arguments.amount', operator: 'greater_than', value: 1000 }],
    ...change,
  } as unknown as Rule;
}

function transferTool() {
  return { name: 'transfer_funds', handler: vi.fn(async () => 'sent') };
}

function stubServer(answer: () => unknown): void {
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => answer(), text: async () => '' })));
}

beforeEach(() => __resetProtectCacheForTests());

afterEach(() => {
  __resetProtectCacheForTests();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('protect() without usable rules', () => {
  const cases: Array<[string, Parameters<typeof protect>[1], RegExp]> = [
    ['no options', { logLevel: 'silent' }, /No rules were passed to protect\(\).*protect\(tools, \{ rules \}\)/],
    ['a policy pack', { pack: '@veto/financial', logLevel: 'silent' }, /can't read rule files or policy packs/],
    ['a config folder', { configDir: './veto', logLevel: 'silent' }, /can't read rule files or policy packs/],
    ['an empty apiKey', { apiKey: '', logLevel: 'silent' }, /apiKey was passed, but it's empty/],
    ['an apiKey that is not set', { apiKey: undefined, logLevel: 'silent' }, /apiKey was passed, but it's empty/],
    ['a rule Veto cannot use', { rules: [transferRule({ action: 'deny' })], logLevel: 'silent' }, /block-large-transfers.*"deny"/],
    ['a payment rule', { rules: [transferRule({ action: 'require_payment' })], logLevel: 'silent' }, /block-large-transfers.*"require_payment".*browser/],
  ];

  it.each(cases)('refuses every call with %s', async (_title, options, says) => {
    const onInitError = vi.fn();
    const tool = transferTool();
    const wrapped = await protect(tool, { ...options, onInitError });

    await expect(wrapped.handler(LARGE_TRANSFER)).rejects.toThrow(says);
    expect(tool.handler).not.toHaveBeenCalled();
    expect(onInitError).toHaveBeenCalledWith(expect.objectContaining({ message: expect.stringMatching(says) }));
  });

  it.each(cases)('log mode runs the tool with %s', async (_title, options) => {
    const wrapped = await protect(transferTool(), { ...options, mode: 'log' });

    await expect(wrapped.handler(LARGE_TRANSFER)).resolves.toBe('sent');
  });

  it('allowAllOnInitError stays an opt-out', async () => {
    const logger = { warn: vi.fn() };
    const wrapped = await protect(transferTool(), { allowAllOnInitError: true, logLevel: 'silent', logger });

    await expect(wrapped.handler(LARGE_TRANSFER)).resolves.toBe('sent');
    expect(logger.warn).toHaveBeenCalledWith(expect.stringContaining('UNSAFE'), expect.anything());
  });

  it('an explicit empty list allows calls and says so at startup', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const wrapped = await protect(transferTool(), { rules: [] });

    await expect(wrapped.handler(LARGE_TRANSFER)).resolves.toBe('sent');
    expect(warn).toHaveBeenCalledWith(expect.stringContaining('no active rules'));
  });

  it('says at startup what to fix', async () => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});
    await protect(transferTool());

    const printed = error.mock.calls.flat().join('\n');
    expect(printed).toMatch(/refuse every tool call/);
    expect(printed).toMatch(/No rules were passed to protect\(\)/);
  });
});

describe('an instance without usable rules', () => {
  const broken = () => Veto.fromRules({ rules: [transferRule({ action: 'deny' })], logLevel: 'silent' });

  it('refuses guard(), validateToolCall(), wrapAction() and output checks', async () => {
    const veto = broken();
    const handler = vi.fn(async () => 'sent');

    expect((await veto.guard('any_tool', {})).decision).toBe('deny');
    expect((await veto.validateToolCall({ name: 'any_tool', arguments: {} })).allowed).toBe(false);
    await expect(wrapAction(veto, 'any_tool', handler)({})).rejects.toThrow(/"deny"/);
    expect(handler).not.toHaveBeenCalled();
    expect(veto.validateOutput('any_tool', 'card 4111 1111 1111 1111')).toMatchObject({ decision: 'block', output: null });
  });

  it('refuses before a check the app adds itself', async () => {
    const validate = vi.fn(() => ({ decision: 'modify' as const, modifiedArguments: {} }));
    const veto = Veto.fromRules({
      rules: [transferRule({ action: 'deny' })],
      validators: [{ name: 'mine', priority: 1, validate }],
      logLevel: 'silent',
    });

    expect((await veto.guard('any_tool', {})).decision).toBe('deny');
    expect(validate).not.toHaveBeenCalled();
  });

  it('recovers when addRules() replaces the rule, and refuses again after a bad one', async () => {
    const veto = Veto.fromRules({ rules: [], logLevel: 'silent' });
    veto.addRules([transferRule({ action: 'deny' })]);
    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('deny');

    veto.addRules([transferRule()]);
    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('allow');
    expect((await veto.guard('transfer_funds', LARGE_TRANSFER)).ruleId).toBe('block-large-transfers');
  });
});

describe('log and shadow modes', () => {
  const rules = [
    transferRule(),
    transferRule({ id: 'approve-refunds', name: 'Approve refunds', action: 'require_approval', tools: ['refund'], conditions: undefined }),
  ];

  it.each([
    ['log', 'transfer_funds', /^\[LOG MODE\] Would block: /],
    ['log', 'refund', /^\[LOG MODE\] Would require approval: /],
    ['shadow', 'transfer_funds', /Block transfers over/],
    ['shadow', 'refund', /Approve refunds/],
  ] as const)('%s mode runs %s and records what strict would do', async (mode, name, reason) => {
    const decisions: Array<{ reason?: string }> = [];
    const veto = Veto.fromRules({ rules, mode, logLevel: 'silent', onDecisionMade: (result) => { decisions.push(result); } });
    const tool = { name, handler: vi.fn(async () => 'done') };

    await expect(veto.wrapTool(tool).handler(LARGE_TRANSFER)).resolves.toBe('done');
    expect(decisions[0].reason).toMatch(reason);
    expect((await veto.validateToolCall({ name, arguments: LARGE_TRANSFER })).allowed).toBe(true);
  });

  it('guard() still answers what strict would do in log mode', async () => {
    const veto = Veto.fromRules({ rules, mode: 'log', logLevel: 'silent' });

    expect((await veto.guard('transfer_funds', LARGE_TRANSFER)).decision).toBe('deny');
    expect((await veto.guard('refund', {})).decision).toBe('require_approval');
  });

  it('strict mode still stops both', async () => {
    const veto = Veto.fromRules({ rules, logLevel: 'silent' });

    for (const name of ['transfer_funds', 'refund']) {
      const tool = { name, handler: vi.fn(async () => 'done') };
      await expect(veto.wrapTool(tool).handler(LARGE_TRANSFER)).rejects.toThrow(/denied/);
      expect(tool.handler).not.toHaveBeenCalled();
    }
  });
});

describe('rules from a server', () => {
  const serverPolicy = {
    id: 'policy_1',
    toolName: 'transfer_funds',
    isActive: true,
    constraints: [{ argumentName: 'amount', enabled: true, maximum: 1000 }],
  };

  it('refuses rules in another format and says what to do', async () => {
    stubServer(() => ({ data: [serverPolicy] }));
    const tool = transferTool();
    const wrapped = await protect(tool, { apiKey: 'veto_test', logLevel: 'silent' });

    await expect(wrapped.handler(LARGE_TRANSFER)).rejects.toThrow(/Veto\.fromRules\(\{ rules \}\)/);
    expect(tool.handler).not.toHaveBeenCalled();
  });

  it('keeps log mode when protect() gets an apiKey', async () => {
    stubServer(() => ({ data: [serverPolicy] }));
    const wrapped = await protect(transferTool(), { apiKey: 'veto_test', mode: 'log', logLevel: 'silent' });

    await expect(wrapped.handler(LARGE_TRANSFER)).resolves.toBe('sent');
  });

  it('stops at startup when the answer has no list of rules', async () => {
    stubServer(() => ({ error: 'maintenance' }));

    await expect(protect(transferTool(), { apiKey: 'veto_test', logLevel: 'silent' })).rejects.toThrow(/no list of rules/);
  });

  it('refuses after a refresh brings unusable rules, and recovers', async () => {
    let answer: unknown = { policies: [transferRule()] };
    stubServer(() => answer);
    const veto = await Veto.fromCloud({ apiKey: 'veto_test', logLevel: 'silent' });
    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('allow');

    answer = { data: [serverPolicy] };
    await veto.refreshRules();
    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('deny');

    answer = { policies: [transferRule()] };
    await veto.refreshRules();
    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('allow');
    expect((await veto.guard('transfer_funds', LARGE_TRANSFER)).ruleId).toBe('block-large-transfers');
  });
});
