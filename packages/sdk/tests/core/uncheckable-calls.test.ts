import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Veto } from '../../src/core/veto.js';
import { Veto as BrowserVeto } from '../../src/browser/veto.js';
import { guardAutoGenToolCall } from '../../src/integrations/autogen/index.js';
import { guardCrewAIToolCall } from '../../src/integrations/crewai/index.js';
import { guardGoogleADKFunctionCall } from '../../src/integrations/google-adk/index.js';
import { guardLangChainToolCall } from '../../src/integrations/langchain/guard.js';
import { guardMastraToolCall } from '../../src/integrations/mastra/index.js';
import { guardVercelAIToolCall } from '../../src/integrations/vercel-ai/guard.js';
import { createVetoToolGuardrails } from '../../src/integrations/openai-agents/index.js';
import { fromOpenAIToolCall } from '../../src/providers/adapters.js';

const RULE = {
  id: 'block-large-transfers',
  name: 'Block transfers over $1,000',
  enabled: true,
  severity: 'high' as const,
  action: 'block' as const,
  tools: ['transfer_funds'],
  conditions: [{ field: 'arguments.amount', operator: 'greater_than' as const, value: 1000 }],
};

let root = '';

async function createNodeVeto(mode = 'strict'): Promise<Veto> {
  const configDir = join(root, mode);
  mkdirSync(join(configDir, 'rules'), { recursive: true });
  writeFileSync(
    join(configDir, 'veto.config.yaml'),
    `version: "1.0"\nmode: ${mode}\nvalidation:\n  mode: local\nlogging:\n  level: silent\n`,
  );
  writeFileSync(join(configDir, 'rules', 'rules.json.yaml'), JSON.stringify({ version: '1.0', rules: [RULE] }));
  return await Veto.init({ configDir });
}

const createBrowserVeto = async (mode = 'strict'): Promise<Veto> => (
  BrowserVeto.fromRules({ rules: [RULE], mode: mode as 'strict', logLevel: 'silent' }) as unknown as Veto
);

const NAMES: Array<[string, unknown, RegExp]> = [
  ['an object', { name: 'transfer_funds' }, /its tool name is an object instead of text/],
  ['a list', ['transfer_funds'], /its tool name is a list instead of text/],
  ['a number', 5, /its tool name is a number instead of text/],
  ['nothing', undefined, /without a tool name/],
  ['null', null, /without a tool name/],
  ['empty text', '', /without a tool name/],
  ['spaces', '  ', /without a tool name/],
];
const ARGUMENTS: Array<[string, unknown, RegExp]> = [
  ['JSON text', '{"amount":12000}', /its arguments are text instead of an object.*parse it first/],
  ['a list', [12000], /its arguments are a list instead of an object/],
  ['a number', 12000, /its arguments are a number instead of an object/],
];

describe.each([['Node', createNodeVeto], ['the browser', createBrowserVeto]])('calls Veto can\'t check in %s', (_build, create) => {
  beforeAll(() => { root = mkdtempSync(join(tmpdir(), 'veto-uncheckable-')); });
  afterAll(() => { rmSync(root, { recursive: true, force: true }); });

  it.each(NAMES)('refuses %s as the tool name', async (_label, name, reason) => {
    const veto = await create();
    const result = await veto.guard(name as string, { amount: 10 });
    expect(result.decision).toBe('deny');
    expect(result.reason).toMatch(reason);
    expect((await veto.validateToolCall({ id: 'call_1', name: name as string, arguments: { amount: 10 } })).allowed).toBe(false);
  });

  it.each(ARGUMENTS)('refuses %s as the arguments', async (_label, args, reason) => {
    const veto = await create();
    const result = await veto.guard('transfer_funds', args as Record<string, unknown>);
    expect(result.decision).toBe('deny');
    expect(result.reason).toMatch(reason);
    expect((await veto.validateToolCall({ id: 'call_1', name: 'transfer_funds', arguments: args as Record<string, unknown> })).allowed).toBe(false);
  });

  it('still allows and blocks calls that are passed as they should be', async () => {
    const veto = await create();
    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('allow');
    expect((await veto.guard('transfer_funds', { amount: 12000 })).ruleId).toBe('block-large-transfers');
    expect((await veto.guard('another_tool', {})).decision).toBe('allow');
  });

  it.each(['log', 'shadow'])('lets them run in %s mode', async (mode) => {
    const veto = await create(mode);
    const call = { id: 'call_1', name: 'transfer_funds', arguments: '{"amount":12000}' as unknown as Record<string, unknown> };
    expect((await veto.validateToolCall(call)).allowed).toBe(true);

    const result = await veto.guard(call.name, call.arguments);
    expect(result.decision).toBe('allow');
    expect(result.shadowDecision).toBe(mode === 'shadow' ? 'deny' : undefined);
    expect(result.reason).toMatch(/its arguments are text instead of an object/);
  });
});

describe('a rule that can\'t be compared with a call', () => {
  const rule = { ...RULE, conditions: [{ expression: 'arguments.amount > 1000' }] };
  const unreadable = { amount: 'n/a' };

  it.each([['Node', Veto], ['browser', BrowserVeto as unknown as typeof Veto]])('is named in the refusal, %s build', async (_build, Build) => {
    const veto = Build.fromRules({ rules: [rule], logLevel: 'silent' });
    const [tool] = veto.wrap([{ name: 'transfer_funds', execute: async (_args: unknown) => 'sent' }]);

    await expect(tool.execute(unreadable)).rejects.toThrow('Rule "Block transfers over $1,000" can\'t be checked');
    expect(await veto.guard('transfer_funds', unreadable)).toMatchObject({ decision: 'deny', ruleId: 'block-large-transfers' });
  });

  it.each(['log', 'shadow'] as const)('lets the call run in %s mode in the browser build', async (mode) => {
    const veto = BrowserVeto.fromRules({ rules: [rule], mode, logLevel: 'silent' });
    const [tool] = veto.wrap([{ name: 'transfer_funds', execute: async (_args: unknown) => 'sent' }]);
    const result = await veto.guard('transfer_funds', unreadable);

    await expect(tool.execute(unreadable)).resolves.toBe('sent');
    expect(result.decision).toBe('allow');
    expect(result.reason).toContain('Rule "Block transfers over $1,000" can\'t be checked');
    expect(result.shadowDecision).toBe(mode === 'shadow' ? 'deny' : undefined);
  });
});

describe('a rule that matches in the browser build', () => {
  const TOO_MUCH = { amount: 12_000 };
  const setUp = (mode: string, action: 'block' | 'require_approval') => (
    BrowserVeto.fromRules({ rules: [{ ...RULE, action }], mode: mode as 'strict', logLevel: 'silent' })
  );

  it.each([
    ['strict', 'block', true],
    ['strict', 'require_approval', true],
    ['log', 'block', true],
    ['log', 'require_approval', true],
    ['shadow', 'block', false],
    ['shadow', 'require_approval', false],
  ] as const)('in %s mode with %s, a wrapped tool is stopped: %s', async (mode, action, stops) => {
    const run = vi.fn();
    const [tool] = setUp(mode, action).wrap([{ name: 'transfer_funds', execute: run }]);
    const result = tool.execute(TOO_MUCH);
    if (stops) await expect(result).rejects.toThrow('Tool call denied: transfer_funds');
    else await result;
    expect(run).toHaveBeenCalledTimes(stops ? 0 : 1);
  });

  it.each([
    ['strict', 'block', false],
    ['strict', 'require_approval', false],
    ['log', 'block', false],
    ['log', 'require_approval', true],
    ['shadow', 'block', true],
  ] as const)('in %s mode with %s, validateToolCall allows the call: %s', async (mode, action, allowed) => {
    const result = await setUp(mode, action).validateToolCall({ name: 'transfer_funds', arguments: TOO_MUCH });
    expect(result.allowed).toBe(allowed);
  });
});

describe('helpers that read the model\'s JSON', () => {
  beforeAll(() => { root = mkdtempSync(join(tmpdir(), 'veto-unreadable-')); });
  afterAll(() => { rmSync(root, { recursive: true, force: true }); });

  // Some parsers accept a line break inside JSON text. JSON.parse doesn't.
  const UNREADABLE = '{"amount": 12000, "note": "a\nb"}';

  it.each([
    ['AutoGen', async (veto: Veto, text: string) => (await guardAutoGenToolCall(veto, { name: 'transfer_funds', arguments: text })).allowed],
    ['CrewAI', async (veto: Veto, text: string) => (await guardCrewAIToolCall(veto, { name: 'transfer_funds', input: text })).allowed],
    ['Vercel AI', async (veto: Veto, text: string) => (await guardVercelAIToolCall(veto, { toolName: 'transfer_funds', input: text })).allowed],
    ['LangChain', async (veto: Veto, text: string) => (await guardLangChainToolCall(veto, { name: 'transfer_funds', args: text as never })).allowed],
    ['Mastra', async (veto: Veto, text: string) => (await guardMastraToolCall(veto, 'transfer_funds', text)).allowed],
    ['Google ADK', async (veto: Veto, text: string) => (await guardGoogleADKFunctionCall(veto, { name: 'transfer_funds', args: text as never })).allowed],
    ['fromOpenAIToolCall', async (veto: Veto, text: string) => {
      const call = fromOpenAIToolCall({ id: 'call_1', type: 'function', function: { name: 'transfer_funds', arguments: text } });
      return (await veto.guard(call.name, call.arguments)).decision === 'allow';
    }],
    ['OpenAI Agents', async (veto: Veto, text: string) => {
      const [input] = createVetoToolGuardrails(veto);
      const { behavior } = await input.guardrailFunction({ context: { toolName: 'transfer_funds', toolArguments: text } });
      return behavior.type === 'allow';
    }],
  ])('%s refuses arguments it can\'t read', async (_name, isAllowed) => {
    const veto = await createNodeVeto();
    expect(await isAllowed(veto, UNREADABLE)).toBe(false);
    expect(await isAllowed(veto, '{"amount":12000}')).toBe(false);
    expect(await isAllowed(veto, '{"amount":10}')).toBe(true);
    expect(await isAllowed(veto, '')).toBe(true);
  });
});

describe('a validator that runs first', () => {
  it('can\'t let through a call without a tool name', async () => {
    root = mkdtempSync(join(tmpdir(), 'veto-first-validator-'));
    const configDir = join(root, 'veto');
    mkdirSync(join(configDir, 'rules'), { recursive: true });
    writeFileSync(join(configDir, 'veto.config.yaml'), 'version: "1.0"\nmode: strict\nvalidation:\n  mode: local\n');
    writeFileSync(join(configDir, 'rules', 'rules.yaml'), 'version: "1.0"\nrules: []\n');
    const validate = vi.fn(() => ({ decision: 'require_approval' as const }));
    const veto = await Veto.init({ configDir, logLevel: 'silent', validators: [{ name: 'first', priority: -1000, validate }] });

    expect((await veto.guard({ name: 'transfer_funds' } as unknown as string, {})).decision).toBe('deny');
    expect(validate).not.toHaveBeenCalled();
    rmSync(root, { recursive: true, force: true });
  });
});
