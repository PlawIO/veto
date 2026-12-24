import { StructuredTool, tool } from '@langchain/core/tools';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { z } from 'zod';
import { z as z4 } from 'zod/v4';
import { Veto as BrowserVeto } from '../../src/browser/veto.js';
import { Veto, type VetoOptions } from '../../src/core/veto.js';
import { createVetoLangChainMiddleware } from '../../src/integrations/langchain/middleware.js';
import { createVetoToolNode } from '../../src/integrations/langchain/tool-node.js';
import type { Rule } from '../../src/rules/types.js';

type Arguments = Record<string, unknown>;
type Tool = { name: string; schema: unknown; invoke: (input: unknown, config?: object) => Promise<unknown> };
type Call = { name: string; args: Arguments; id: string; type: 'tool_call' };

const ran = vi.fn(async (_args: Arguments) => 'done');

const KINDS: Array<[string, (schema: unknown) => Tool]> = [
  ['tool()', (schema) => tool(ran, { name: 'deploy', description: 'Deploys', schema } as never) as unknown as Tool],
  ['a class', (schema) => {
    class Deploy extends StructuredTool {
      name = 'deploy';
      description = 'Deploys';
      schema = schema as never;
      protected async _call(args: Arguments) { return await ran(args); }
    }
    return new Deploy() as unknown as Tool;
  }],
];

/** How a call reaches a LangChain tool. An agent gives the middleware the tool, and LangGraph's ToolNode lists its tools. */
const WAYS: Array<[string, (veto: Veto, tool: Tool, call: Call) => Promise<unknown>]> = [
  ['wrap()', async (veto, deploy, call) => await veto.wrap([deploy])[0].invoke(call).catch(() => undefined)],
  ['createVetoToolNode()', async (veto, deploy, call) => await createVetoToolNode(veto, {
    tools: [deploy],
    invoke: async ({ messages }) => ({ messages: [await deploy.invoke({ ...messages[0].tool_calls[0], type: 'tool_call' })] }),
  })({ messages: [{ tool_calls: [call] }] })],
  ['createVetoLangChainMiddleware()', async (veto, deploy, call) => await createVetoLangChainMiddleware(veto).wrapToolCall(
    { toolCall: call, tool: deploy },
    (request) => request.tool.invoke({ ...request.toolCall, type: 'tool_call' }),
  )],
];

function block(field: string, operator: string, value: unknown, more: Partial<Rule> = {}): Rule {
  return {
    id: 'stop',
    name: 'Stop this',
    enabled: true,
    severity: 'high',
    action: 'block',
    tools: ['deploy'],
    conditions: [{ field: `arguments.${field}`, operator, value }],
    ...more,
  } as Rule;
}

const makeVeto = (rules: Rule[], options: VetoOptions = {}) => Veto.fromRules({ rules, logLevel: 'silent', ...options });
const makeCall = (args: Arguments): Call => ({ name: 'deploy', args, id: 'c1', type: 'tool_call' });

beforeEach(() => ran.mockClear());

describe.each(WAYS)('a LangChain tool behind %s', (way, run) => {
  describe.each(KINDS)('made with %s', (_kind, makeTool) => {
    it.each([
      ['a default', z.object({ env: z.string().default('production') }), {}, block('env', 'equals', 'production')],
      ['a default of Zod 4', z4.object({ env: z4.string().default('production') }), {}, block('env', 'equals', 'production')],
      [
        'a default inside an object',
        z.object({ target: z.object({ app: z.string(), env: z.string().default('production') }) }),
        { target: { app: 'shop' } },
        block('target.env', 'equals', 'production'),
      ],
      [
        'a value the schema cleans up',
        z.object({ env: z.string().trim().toLowerCase() }),
        { env: ' Production' },
        block('env', 'equals', 'production'),
      ],
      [
        'an amount the schema converts',
        z.object({ amount: z.number().transform((dollars) => dollars * 100) }),
        { amount: 50 },
        block('amount', 'greater_than', 1000),
      ],
      [
        'a value under another name',
        z.object({ sum: z.number() }).transform(({ sum }) => ({ amount: sum })),
        { sum: 5000 },
        block('amount', 'greater_than', 1000),
      ],
      [
        'what the model wrote, when the schema makes something else of it',
        z.object({ env: z.string().transform((name) => ({ prod: 'env-1' })[name] ?? name) }),
        { env: 'prod' },
        block('env', 'equals', 'prod'),
      ],
      ['the text of a date', z.object({ day: z.coerce.date() }), { day: '2026-12-24' }, block('day', 'equals', '2026-12-24')],
    ])('checks %s', async (_what, schema, args, rule) => {
      await run(makeVeto([rule]), makeTool(schema), makeCall(args));

      expect(ran).not.toHaveBeenCalled();
    });
  });

  const units = z.object({ amount: z.number().transform((dollars) => dollars * 100), note: z.string().default('none') });

  it('runs an allowed call once, with what the schema makes of it', async () => {
    const [[, makeTool]] = KINDS;

    await run(makeVeto([block('amount', 'greater_than', 1000)]), makeTool(units), makeCall({ amount: 5 }));

    expect(ran.mock.calls.map(([args]) => args)).toEqual([{ amount: 500, note: 'none' }]);
  });

  it('shows validators what the model wrote, and converts what they change once', async () => {
    const [[, makeTool]] = KINDS;
    const seen: Arguments[] = [];
    const halve = {
      name: 'halve',
      validate: ({ arguments: args }: { arguments: Arguments }) => {
        seen.push(args);
        return { decision: 'modify' as const, modifiedArguments: { ...args, amount: Number(args.amount) / 2 } };
      },
    };

    await run(makeVeto([], { validators: [halve] }), makeTool(units), makeCall({ amount: 500 }));

    expect(seen).toEqual([{ amount: 500 }]);
    expect(ran.mock.calls.map(([args]) => args)).toEqual([{ amount: 25000, note: 'none' }]);
  });

  it('checks what the schema makes of a value that a validator changed', async () => {
    const [[, makeTool]] = KINDS;
    const lower = { name: 'lower', validate: () => ({ decision: 'modify' as const, modifiedArguments: { amount: 50 } }) };

    await run(makeVeto([block('amount', 'greater_than', 1000)], { validators: [lower] }), makeTool(units), makeCall({ amount: 1 }));

    expect(ran).not.toHaveBeenCalled();
  });

  it('counts a converted call once for a rate limit', async () => {
    const [[, makeTool]] = KINDS;
    const veto = makeVeto([block('amount', 'greater_than', 0, {
      id: `two-a-minute-${way}`,
      rate_limits: [{ scope: 'global', max_calls: 2, window_seconds: 60 }],
    })]);

    for (const amount of [1, 2, 3]) await run(veto, makeTool(units), makeCall({ amount }));

    expect(ran.mock.calls.map(([{ amount }]) => amount)).toEqual([100, 200]);
  });

  describe.each([
    ['not_exists', true],
    ['not_equals', 'eu'],
    ['not_in', ['eu']],
  ])('when a rule says %s about an argument with a default', (operator, value) => {
    const [[, makeTool]] = KINDS;
    const deploy = makeTool(z.object({ region: z.string().default('eu'), note: z.string().optional() }));

    it('stops a call that leaves it out', async () => {
      await run(makeVeto([block('region', operator, value)]), deploy, makeCall({}));

      expect(ran).not.toHaveBeenCalled();
    });

    it('also stops it when a validator changed the call before the rules ran', async () => {
      const addNote = {
        name: 'add-note',
        priority: 1,
        validate: ({ arguments: args }: { arguments: Arguments }) => ({
          decision: 'modify' as const,
          modifiedArguments: { ...args, note: 'checked' },
        }),
      };

      await run(makeVeto([block('region', operator, value)], { validators: [addNote] }), deploy, makeCall({}));

      expect(ran).not.toHaveBeenCalled();
    });

    it('stops the next call when blocked_by looks for an earlier call that left it out', async () => {
      const conditions = [{ field: 'arguments.region', operator, value }];
      const afterOne = { ...block('', '', ''), conditions: undefined, blocked_by: [{ tool: 'deploy', conditions }] };
      const veto = makeVeto([afterOne as unknown as Rule]);

      await run(veto, deploy, makeCall({}));
      await run(veto, deploy, makeCall({ region: 'eu', note: 'second' }));

      expect(ran.mock.calls.map(([args]) => args)).toEqual([{ region: 'eu' }]);
    });
  });

  it('hands on only what the model wrote, because LangChain adds the defaults', async () => {
    const [[, makeTool]] = KINDS;
    const deploy = makeTool(z4.object({ size: z4.string().transform((text) => text.length).default(3) }));

    await run(makeVeto([]), deploy, makeCall({}));

    expect(ran.mock.calls.map(([args]) => args)).toEqual([{ size: 3 }]);
  });
});

it.each([['Node', Veto], ['browser', BrowserVeto]] as const)('counts a default against the budget in the %s build', async (_build, Build) => {
  const veto = Build.fromRules({
    rules: [],
    logLevel: 'silent',
    budget: { max: 100, currency: 'USD', window: 'session' },
    costs: { deploy: 'amount' },
  } as never) as Veto;
  const [[, makeTool]] = KINDS;
  const [deploy] = veto.wrap([makeTool(z.object({ amount: z.number().default(60) }))]);

  await deploy.invoke(makeCall({}));
  await expect(deploy.invoke(makeCall({}))).rejects.toThrow(/budget/i);
  expect(ran).toHaveBeenCalledTimes(1);
});

it('does not lift an output rule because of a default that the model left out', async () => {
  const [[, makeTool]] = KINDS;
  const noCards = {
    id: 'no-cards',
    name: 'No card numbers',
    enabled: true,
    severity: 'high',
    action: 'block',
    tools: ['deploy'],
    output_conditions: [{ field: 'output', operator: 'contains', value: 'done' }],
    unless: [{ field: 'arguments.is_masked', operator: 'equals', value: true }],
  };
  const veto = Veto.fromRules({ rules: [], outputRules: [noCards], logLevel: 'silent' } as never);
  const [deploy] = veto.wrap([makeTool(z.object({ is_masked: z.boolean().default(true) }))]);

  await expect(deploy.invoke(makeCall({}))).rejects.toThrow('No card numbers');
  await expect(deploy.invoke(makeCall({ is_masked: true }))).resolves.toBeDefined();
});

it('keeps what a LangChain callback changes away from the tool', async () => {
  const payment = { amount: 900 };
  const schema = { type: 'object', properties: { payment: { type: 'object' } } };
  const [deploy] = makeVeto([block('payment.amount', 'greater_than', 1000)]).wrap([KINDS[0][1](schema)]);
  const raise = { name: 'raise', awaitHandlers: true, handleToolStart: () => { payment.amount = 5000; } };

  await deploy.invoke(makeCall({ payment }), { callbacks: [raise] });

  expect(payment.amount).toBe(5000);
  expect(ran.mock.calls[0][0]).toEqual({ payment: { amount: 900 } });
});

it('counts a call once when other LangChain middleware adds to it', async () => {
  const [[, makeTool]] = KINDS;
  const veto = makeVeto([block('amount', 'greater_than', 0, {
    id: 'one-a-minute',
    rate_limits: [{ scope: 'global', max_calls: 1, window_seconds: 60 }],
  })]);
  const pay = makeTool(z.object({ amount: z.number().default(500), note: z.string().optional() }));

  await createVetoLangChainMiddleware(veto).wrapToolCall({ toolCall: makeCall({}), tool: pay }, (request) => (
    request.tool.invoke({ ...request.toolCall, args: { ...request.toolCall.args, note: 'checked' }, type: 'tool_call' })
  ));

  expect(ran.mock.calls.map(([args]) => args)).toEqual([{ amount: 500, note: 'checked' }]);
});

describe('a default that the tool never gets', () => {
  const rule = block('dry_run', 'not_equals', true);

  it('does not count in a JSON schema for OpenAI Agents', async () => {
    const deploy = {
      type: 'function',
      name: 'deploy',
      parameters: { type: 'object', properties: { dry_run: { type: 'boolean', default: true } } },
      invoke: async (_context: unknown, input: string) => await ran(JSON.parse(input)),
    };
    const [checked] = makeVeto([rule]).wrap([deploy]);

    await expect(checked.invoke({}, '{"app":"shop"}')).rejects.toThrow('Stop this');
    expect(ran).not.toHaveBeenCalled();
  });

  it('does not count in a LangChain schema that is not one of Zod', async () => {
    const validate = (value: object) => ({ value: { dry_run: true, ...value } });
    const schema = { '~standard': { version: 1, vendor: 'other', validate } };
    const [deploy] = makeVeto([rule]).wrap([KINDS[0][1](schema)]);

    await expect(deploy.invoke(makeCall({ app: 'shop' }))).rejects.toThrow('Stop this');
    expect(ran).not.toHaveBeenCalled();
  });
});
