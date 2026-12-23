import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { protect, __resetProtectCacheForTests } from '../../src/core/protect.js';
import {
  protect as protectInBrowser,
  __resetProtectCacheForTests as resetBrowserCache,
} from '../../src/browser/protect.js';
import type { Rule } from '../../src/rules/types.js';

type ToolFunction = (...passed: unknown[]) => unknown;
type Tool = Record<string, unknown>;

const RULES: Rule[] = [{
  id: 'block-large-transfers',
  name: 'Block transfers over $1,000',
  enabled: true,
  severity: 'high',
  action: 'block',
  tools: ['transfer_funds'],
  conditions: [{ field: 'arguments.amount', operator: 'greater_than', value: 1000 }],
}];
const NAME = { name: 'transfer_funds' };

const run = vi.fn(async (args: { amount: number }) => `sent ${args.amount}`);

/** One row for each framework: the tool it builds, and how its agent calls that tool. */
const FRAMEWORKS: Array<[string, () => Tool, (tool: Tool, amount: number) => unknown]> = [
  [
    'a LangChain tool()',
    () => ({
      ...NAME,
      lc_runnable: true,
      func: run,
      invoke: async (input: Tool) => run((input.type === 'tool_call' ? input.args : input) as { amount: number }),
    }),
    (tool, amount) => (tool.invoke as ToolFunction)({ ...NAME, args: { amount }, id: 'c1', type: 'tool_call' }, {}),
  ],
  [
    'a LangChain class',
    () => {
      class Transfer {
        name = 'transfer_funds';
        lc_runnable = true;
        async _call(args: { amount: number }) { return run(args); }
        async invoke(input: Tool) {
          return this._call((input.type === 'tool_call' ? input.args : input) as { amount: number });
        }
      }
      return new Transfer() as unknown as Tool;
    },
    (tool, amount) => (tool.invoke as ToolFunction)({ ...NAME, args: { amount }, id: 'c1', type: 'tool_call' }, {}),
  ],
  [
    'OpenAI Agents',
    () => ({ ...NAME, type: 'function', invoke: async (_context: unknown, input: string) => run(JSON.parse(input)) }),
    (tool, amount) => (tool.invoke as ToolFunction)({ context: {} }, JSON.stringify({ amount }), { toolCall: {} }),
  ],
  [
    'Mastra',
    () => ({ id: 'transfer_funds', execute: run }),
    (tool, amount) => (tool.execute as ToolFunction)({ amount }, { requestContext: {} }),
  ],
  [
    'the Vercel AI SDK',
    () => ({ ...NAME, execute: run }),
    (tool, amount) => (tool.execute as ToolFunction)({ amount }, { toolCallId: 'c1', messages: [] }),
  ],
  [
    'the Claude Agent SDK',
    () => ({ ...NAME, handler: run }),
    (tool, amount) => (tool.handler as ToolFunction)({ amount }, { signal: {} }),
  ],
];

const BUILDS = [
  ['Node', protect],
  ['browser', protectInBrowser],
] as unknown as Array<[string, (tools: unknown, options: Record<string, unknown>) => Promise<never>]>;

beforeEach(() => {
  __resetProtectCacheForTests();
  resetBrowserCache();
  run.mockClear();
});

afterEach(() => vi.restoreAllMocks());

describe.each(BUILDS)('protect() in the %s build', (_build, protectTools) => {
  const options = { rules: RULES, logLevel: 'silent' };

  it.each(FRAMEWORKS)('checks the arguments of %s', async (_framework, makeTool, call) => {
    const safe = await protectTools(makeTool(), options);

    await expect(call(safe, 12000)).rejects.toThrow('Block transfers over $1,000');
    expect(run).not.toHaveBeenCalled();

    await expect(call(safe, 10)).resolves.toBe('sent 10');
    expect(run).toHaveBeenCalledTimes(1);
    expect(run.mock.calls[0][0]).toEqual({ amount: 10 });
  });

  it.each([
    ['handler', 'execute'],
    ['handler', 'run'],
    ['execute', 'run'],
    ['invoke', 'execute'],
    ['invoke', 'func'],
    ['call', '_call'],
  ])('checks both %s and %s on one tool', async (first, second) => {
    const safe: Tool = await protectTools({ ...NAME, [first]: run, [second]: run }, options);

    for (const name of [first, second]) {
      await expect((safe[name] as ToolFunction)({ amount: 12000 })).rejects.toThrow('Block transfers over $1,000');
      await expect((safe[name] as ToolFunction)({ amount: 10 })).resolves.toBe('sent 10');
    }
    expect(run).toHaveBeenCalledTimes(2);
  });

  it('passes on everything else the framework gave the tool', async () => {
    const safe: Tool = await protectTools({ ...NAME, execute: run }, options);

    await (safe.execute as ToolFunction)({ amount: 10 }, { toolCallId: 'c1' }, 'third');

    expect(run).toHaveBeenCalledWith({ amount: 10 }, { toolCallId: 'c1' }, 'third');
  });

  it('leaves the original tool as it was', async () => {
    const tool = { ...NAME, execute: run };

    await protectTools(tool, options);

    expect(tool.execute).toBe(run);
  });

  it('names the tools in a Vercel tool set by their keys', async () => {
    const tools = {
      transfer_funds: { description: 'Send money', execute: run },
      get_price: { description: 'Look up a price', execute: async () => 42 },
      ask_user: { description: 'Ask the person', inputSchema: { type: 'object' } },
    };

    const safe: Record<string, Tool> = await protectTools(tools, options);

    expect(Object.keys(safe)).toEqual(['transfer_funds', 'get_price', 'ask_user']);
    await expect((safe.transfer_funds.execute as ToolFunction)({ amount: 12000 })).rejects.toThrow('Block transfers');
    await expect((safe.transfer_funds.execute as ToolFunction)({ amount: 10 })).resolves.toBe('sent 10');
    await expect((safe.get_price.execute as ToolFunction)({})).resolves.toBe(42);
  });

  it('names a Vercel provider tool by its key, not by its id', async () => {
    const execute = vi.fn();
    const rules = [{ ...RULES[0], tools: ['bash'], conditions: [] }];

    const safe: Record<string, Tool> = await protectTools(
      { bash: { type: 'provider', id: 'anthropic.bash_20250124', execute } },
      { ...options, rules },
    );

    await expect((safe.bash.execute as ToolFunction)({ command: 'rm -rf /' })).rejects.toThrow('Tool call denied: bash');
    expect(execute).not.toHaveBeenCalled();
  });

  const uncheckable: Array<[string, unknown, RegExp]> = [
    ['a tool without a name', { execute: run }, /can't check a tool without a name/],
    ['a tool with an unknown function', { ...NAME, perform: run }, /can't check transfer_funds.*Name that function execute/],
    ['an unknown function in a tool set', { transfer_funds: { perform: run } }, /can't check transfer_funds/],
    ['a class with an unknown function', new (class { name = 'transfer_funds'; perform() { return run({ amount: 1 }); } })(), /can't check transfer_funds/],
    ['a function inside a tool without a name', { type: 'function', function: { name: 'transfer_funds', function: run } }, /can't check a tool without a name/],
    ['a Vercel provider tool outside a tool set', { type: 'provider', id: 'anthropic.bash_20250124', execute: run }, /can't check a tool without a name/],
  ];

  it.each(uncheckable)('strict mode refuses %s', async (_title, tool, says) => {
    await expect(protectTools(tool, options)).rejects.toThrow(says);
  });

  it.each(uncheckable)('log mode returns %s and warns', async (_title, tool, says) => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});

    await expect(protectTools(tool, { rules: RULES, mode: 'log' })).resolves.toMatchObject(tool as object);

    expect(warn).toHaveBeenCalledWith(expect.stringMatching(says));
  });

  it.each([
    ['an MCP definition', { name: 'read_file', inputSchema: { type: 'object' } }, 'read_file has no function to run'],
    ['a hosted tool', { type: 'hosted_tool', name: 'web_search', onUse: run }, 'web_search has no function to run'],
    ['a provider tool', { type: 'provider', id: 'openai.web_search', inputSchema: run }, 'openai.web_search has no function to run'],
  ])('returns %s unchanged and says Veto cannot check it here', async (_title, tool, says) => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});

    await expect(protectTools(tool, { rules: RULES })).resolves.toBe(tool);

    expect(warn).toHaveBeenCalledWith(expect.stringContaining(says));
  });
});
