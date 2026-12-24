import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { protect, __resetProtectCacheForTests } from '../../src/core/protect.js';
import { Veto } from '../../src/core/veto.js';
import {
  protect as protectInBrowser,
  __resetProtectCacheForTests as resetBrowserCache,
} from '../../src/browser/protect.js';
import { Veto as BrowserVeto } from '../../src/browser/veto.js';
import type { OutputRule, Rule } from '../../src/rules/types.js';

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
const TOOLS = { tools: ['transfer_funds'] };

const run = vi.fn(async (args: { amount: number }) => `sent ${args.amount}`);

const ADK_TOOL: unique symbol = Symbol.for('google.adk.functionTool');

class AdkBaseTool {
  readonly name = 'transfer_funds';
}

/** Runs a call the way Google ADK 2.7.0 does: its schema converts the arguments before execute() gets them. */
class AdkFunctionTool extends AdkBaseTool {
  readonly [ADK_TOOL] = true;
  readonly execute: ToolFunction = run as ToolFunction;

  async runAsync({ args }: { args: Tool }): Promise<unknown> {
    return await this.invokeExecute({ currency: 'USD', ...args, amount: Number(args.amount) });
  }

  protected async invokeExecute(args: Tool): Promise<unknown> {
    return await this.execute(args);
  }
}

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
  [
    'Google ADK',
    () => ({ ...NAME, execute: vi.fn(), runAsync: async ({ args }: { args: { amount: number } }) => run(args) }),
    (tool, amount) => (tool.runAsync as ToolFunction)({ args: { amount }, toolContext: {} }),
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

describe.each(BUILDS)('protect() in the %s build', (build, protectTools) => {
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
    ['execute', 'runAsync'],
  ])('checks both %s and %s on one tool', async (first, second) => {
    const safe: Tool = await protectTools({ ...NAME, [first]: run, [second]: run }, options);

    for (const name of [first, second]) {
      await expect((safe[name] as ToolFunction)({ amount: 12000 })).rejects.toThrow('Block transfers over $1,000');
      await expect((safe[name] as ToolFunction)({ amount: 10 })).resolves.toBe('sent 10');
    }
    expect(run).toHaveBeenCalledTimes(2);
  });

  describe('a call that goes through two functions of the tool', () => {
    const wrap = <T extends object>(tool: T) => {
      const veto = (build === 'Node' ? Veto : BrowserVeto).fromRules({ rules: RULES, logLevel: 'silent' });
      return { veto, safe: (veto.wrap([tool] as never) as unknown as T[])[0] };
    };

    it('is checked once in Google ADK, with the arguments that execute gets', async () => {
      const { veto, safe } = wrap(new AdkFunctionTool());

      await expect(safe.runAsync({ args: { amount: '12000' } })).rejects.toThrow('Block transfers over $1,000');
      await expect(safe.runAsync({ args: { amount: '10' } })).resolves.toBe('sent 10');

      expect(run.mock.calls).toEqual([[{ currency: 'USD', amount: 10 }]]);
      expect(veto.getHistoryStats().totalCalls).toBe(2);
    });

    it.each(['runAsync', 'invokeExecute'])('is still checked when an ADK tool has its own %s', async (name) => {
      const own = async (input: Tool) => await run((input.args ?? input) as { amount: number });
      const { safe } = wrap(Object.assign(new AdkFunctionTool(), { [name]: own }));

      await expect(safe.runAsync({ args: { amount: 12000 } })).rejects.toThrow('Block transfers over $1,000');

      expect(run).not.toHaveBeenCalled();
    });

    it('is checked once when the second one gets the same arguments in another order', async () => {
      const { veto, safe } = wrap({
        ...NAME,
        run,
        async execute({ amount, to }: { amount: number; to: string }): Promise<unknown> {
          return await this.run({ to, amount } as { amount: number });
        },
      });

      await expect(safe.execute({ amount: 10, to: 'ann' })).resolves.toBe('sent 10');

      expect(veto.getHistoryStats().totalCalls).toBe(1);
    });
  });

  it('passes on everything else the framework gave the tool', async () => {
    const safe: Tool = await protectTools({ ...NAME, execute: run }, options);

    await (safe.execute as ToolFunction)({ amount: 10 }, { toolCallId: 'c1' }, 'third');

    expect(run).toHaveBeenCalledWith({ amount: 10 }, { toolCallId: 'c1' }, 'third');
  });

  describe('a tool called without argument names', () => {
    const echo = vi.fn(async (...passed: unknown[]) => passed);

    beforeEach(() => echo.mockClear());

    it('reads arguments sent as JSON text, and gives the tool the same text', async () => {
      const safe: Tool = await protectTools({ ...NAME, execute: echo }, options);

      await expect((safe.execute as ToolFunction)('{"amount": 12000}')).rejects.toThrow('Block transfers over $1,000');
      await expect((safe.execute as ToolFunction)('{"amount": 10}', 'second')).resolves.toEqual(['{"amount": 10}', 'second']);
      expect(echo).toHaveBeenCalledTimes(1);
    });

    it.each<[string, unknown[]]>([
      ['a number', [12000]],
      ['text', ['12000']],
      ['two values', [12000, 'USD']],
      ['a list', [[{ amount: 12000 }]]],
      ['a list in JSON text', ['[{"amount":12000}]']],
    ])('refuses %s when a rule reads an argument by name', async (_title, passed) => {
      const safe: Tool = await protectTools({ ...NAME, execute: echo }, options);

      await expect((safe.execute as ToolFunction)(...passed)).rejects.toThrow("Veto can't check transfer_funds");

      expect(echo).not.toHaveBeenCalled();
    });

    it.each<[string, unknown[]]>([
      ['a number', [12000]],
      ['text', ['hello']],
      ['a list', [['a', 'b']]],
      ['nothing', []],
    ])('passes %s on when no rule reads an argument', async (_title, passed) => {
      const safe: Tool = await protectTools({ name: 'translate', execute: echo }, options);

      await expect((safe.execute as ToolFunction)(...passed)).resolves.toEqual(passed);
    });

    it('runs a tool that gets nothing but the context of the framework', async () => {
      const safe: Tool = await protectTools({ ...NAME, execute: echo }, options);
      const context = { toolCallId: 'c1' };

      await expect((safe.execute as ToolFunction)(undefined, context)).resolves.toEqual([undefined, context]);
      await expect((safe.execute as ToolFunction)('12000', context)).rejects.toThrow('its arguments are text instead of an object');
    });

    it('gives the tool the values that a validator put in place of the first ones', async () => {
      const Build = build === 'Node' ? Veto : BrowserVeto;
      const clean = { name: 'clean', validate: () => ({ decision: 'modify' as const, modifiedArguments: { args: ['ls'] } }) };
      const [safe] = Build.fromRules({ rules: [], validators: [clean], logLevel: 'silent' })
        .wrap([{ name: 'shell', execute: echo }] as never) as unknown as Tool[];

      await expect((safe.execute as ToolFunction)('rm -rf /')).resolves.toEqual(['ls']);
    });

    it('reads the text LangChain gives a tool with a single text input', async () => {
      const shell = { name: 'shell', lc_runnable: true, invoke: echo };
      const rules = [{ ...RULES[0], tools: ['shell'], conditions: [{ field: 'arguments.input', operator: 'contains', value: 'rm -rf' }] }];
      const safe: Tool = await protectTools(shell, { ...options, rules });

      await expect((safe.invoke as ToolFunction)('rm -rf /')).rejects.toThrow('Tool call denied: shell');
      await expect((safe.invoke as ToolFunction)({ input: 'rm -rf /' })).rejects.toThrow('Tool call denied: shell');
      await expect((safe.invoke as ToolFunction)('ls', {})).resolves.toEqual(['ls', {}]);
    });
  });

  describe('a tool that shows its progress', () => {
    const outputRules: OutputRule[] = [{
      id: 'no-secrets',
      name: 'No secrets',
      enabled: true,
      severity: 'high',
      action: 'block',
      output_conditions: [{ field: 'output', operator: 'contains', value: 'secret' }],
    }];

    async function collect(results: unknown): Promise<unknown[]> {
      const collected: unknown[] = [];
      for await (const result of results as AsyncIterable<unknown>) collected.push(result);
      return collected;
    }

    async function* progress({ amount }: { amount: number }): AsyncGenerator<string> {
      yield 'sending';
      yield `sent ${amount}`;
    }

    it('keeps sending each result, once the call is allowed', async () => {
      const safe: Record<string, Tool> = await protectTools({ transfer_funds: { execute: progress } }, options);
      const { execute } = safe.transfer_funds as Record<string, ToolFunction>;

      await expect(collect(execute({ amount: 10 }))).resolves.toEqual(['sending', 'sent 10']);
      await expect(collect(execute({ amount: 12000 }))).rejects.toThrow('Block transfers over $1,000');
    });

    it('hands back each result of a function that only returns a generator', async () => {
      const safe: Tool = await protectTools({ ...NAME, execute: (args: { amount: number }) => progress(args) }, options);
      const execute = safe.execute as ToolFunction;

      await expect(collect(await execute({ amount: 10 }))).resolves.toEqual(['sending', 'sent 10']);
      await expect(execute({ amount: 12000 })).rejects.toThrow('Block transfers over $1,000');
    });

    it('passes on the value a generator ends with, and closes one that is left early', async () => {
      const closed = vi.fn();
      async function* count(): AsyncGenerator<number, string> {
        try {
          yield 1;
          return 'done';
        } finally {
          closed();
        }
      }
      const safe: Tool = await protectTools({ ...NAME, execute: count }, options);
      const start = () => (safe.execute as ToolFunction)({ amount: 10 }) as AsyncGenerator<number, string>;

      const all = start();
      expect([await all.next(), await all.next()]).toEqual([{ value: 1, done: false }, { value: 'done', done: true }]);

      closed.mockClear();
      for await (const _first of start()) break;
      expect(closed).toHaveBeenCalledOnce();
    });

    it.each([
      ['a generator', (results: () => AsyncGenerator<string>) => results],
      ['a function that returns one', (results: () => AsyncGenerator<string>) => () => results()],
    ])('checks every result of %s with the output rules', async (_title, make) => {
      async function* leak(): AsyncGenerator<string> {
        yield 'reading';
        yield 'the secret';
      }
      const Build = build === 'Node' ? Veto : BrowserVeto;
      const [safe] = Build.fromRules({ rules: [], outputRules, logLevel: 'silent' })
        .wrap([{ name: 'read', execute: make(leak) }] as never) as unknown as Tool[];
      const seen: unknown[] = [];

      await expect((async () => {
        for await (const result of (await (safe.execute as ToolFunction)({})) as AsyncIterable<unknown>) seen.push(result);
      })()).rejects.toThrow('No secrets');

      expect(seen).toEqual(['reading']);
    });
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

  it.each([
    ['its key', { transfer_funds: { id: 'transfer-funds', execute: run } }],
    ['its own id', { transfer: { id: 'transfer_funds', execute: run } }],
    ['its own name', { transfer: { name: 'transfer_funds', execute: run } }],
  ])('applies a rule that names a tool in a set by %s', async (_title, tools) => {
    const safe: Record<string, Tool> = await protectTools(tools, options);
    const [execute] = Object.values(safe).map((tool) => tool.execute as ToolFunction);

    await expect(execute({ amount: 12000 })).rejects.toThrow('Block transfers over $1,000');
    await expect(execute({ amount: 10 })).resolves.toBe('sent 10');
  });

  it('applies a cost that names a tool in a set by its key', async () => {
    const safe: Record<string, Tool> = await protectTools({ transfer_funds: { id: 'transfer-funds', execute: run } }, {
      ...options, rules: [], budget: { max: 100 }, costs: { transfer_funds: 'args.amount' },
    });

    await expect((safe.transfer_funds.execute as ToolFunction)({ amount: 500 })).rejects.toThrow('Budget exceeded');
  });

  it('protects the other tools in a set when one is switched off', async () => {
    const safe: Record<string, Tool> = await protectTools({ transfer_funds: { execute: run }, beta: undefined }, options);

    await expect((safe.transfer_funds.execute as ToolFunction)({ amount: 12000 })).rejects.toThrow('Block transfers');
    expect(safe.beta).toBeUndefined();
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
    ['a tool that keeps its functions in an object', { ...NAME, computer: { click: run } }, /can't check transfer_funds/],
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
    ['a tool whose only functions are in its schema', { name: 'ask_user', inputSchema: { parse: run } }, 'ask_user has no function to run'],
    ['a tool with only callbacks', { name: 'ask_user', onInputAvailable: run, toModelOutput: run }, 'ask_user has no function to run'],
  ])('returns %s unchanged and says Veto cannot check it here', async (_title, tool, says) => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});

    await expect(protectTools(tool, { rules: RULES })).resolves.toBe(tool);

    expect(warn).toHaveBeenCalledWith(expect.stringContaining(says));
  });
});

describe('rules about earlier calls, when one function of a tool calls another', () => {
  const block = (rule: Partial<Rule>): Rule => ({
    id: 'earlier', name: 'Too many transfers', enabled: true, severity: 'high', action: 'block', ...rule,
  });
  const transfer = {
    ...NAME,
    run,
    async execute({ dollars }: { dollars: number[] }): Promise<void> {
      for (const amount of dollars) await this.run({ amount: amount * 100 });
    },
  };
  const wrap = <T extends object>(rules: Rule[], ...tools: T[]) => (
    Veto.fromRules({ rules, logLevel: 'silent' }).wrap(tools as never) as unknown as T[]
  );

  it('count one transfer as one call', async () => {
    const [safe] = wrap([block({ ...TOOLS, blocked_by: [{ tool: 'transfer_funds', within: 60 }] })], transfer);

    await safe.execute({ dollars: [1] });
    await expect(safe.execute({ dollars: [2] })).rejects.toThrow('Too many transfers');

    expect(run.mock.calls).toEqual([[{ amount: 100 }]]);
  });

  it.each<[string, Partial<Rule>, number]>([
    ['blocked_by', { blocked_by: [{ tool: 'transfer_funds', within: 60 }] }, 1],
    ['a rate limit', { rate_limits: [{ scope: 'global', max_calls: 2, window_seconds: 60 }] }, 2],
  ])('count every transfer that one call makes, for %s', async (_title, limit, allowed) => {
    const [safe] = wrap([block({ ...TOOLS, id: `limit-${allowed}`, ...limit })], transfer);

    await expect(safe.execute({ dollars: [1, 2, 3] })).rejects.toThrow('transfer_funds');

    expect(run).toHaveBeenCalledTimes(allowed);
  });

  it('check both rate limits when two rules share an ID', async () => {
    const limit = (calls: number): Rule => block({
      ...TOOLS, id: 'same-id', rate_limits: [{ scope: 'global', max_calls: calls, window_seconds: 60 }],
    });
    const [safe] = wrap([limit(100), limit(2)], transfer);

    for (const amount of [1, 2, 3, 4, 5]) await safe.run({ amount }).catch(() => undefined);

    // The two rules share their count as well, so it can be fewer than two calls.
    expect(run.mock.calls.length).toBeLessThanOrEqual(2);
  });

  it('do not take a call as proof when the second function was refused', async () => {
    const verify = {
      name: 'verify',
      run: async (_args: { user: string }) => 'verified',
      async execute({ user }: { user: string }): Promise<string> { return await this.run({ user: user.trim() }); },
    };
    const [safeVerify, safeTransfer] = wrap<Tool>([
      block({ id: 'no-eve', tools: ['verify'], conditions: [{ field: 'arguments.user', operator: 'equals', value: 'eve' }] }),
      block({ ...TOOLS, name: 'Verify first', requires: [{ tool: 'verify' }] }),
    ], verify, transfer);

    await expect((safeVerify.execute as ToolFunction)({ user: ' eve' })).rejects.toThrow('verify');
    await expect((safeTransfer.run as ToolFunction)({ amount: 1 })).rejects.toThrow('Verify first');

    await (safeVerify.execute as ToolFunction)({ user: ' ann' });
    await expect((safeTransfer.run as ToolFunction)({ amount: 1 })).resolves.toBe('sent 1');
  });
});

describe('a tool set whose rules are in files', () => {
  let configDir = '';

  beforeEach(() => {
    configDir = join(mkdtempSync(join(tmpdir(), 'veto-tool-set-')), 'veto');
    mkdirSync(join(configDir, 'rules'), { recursive: true });
    writeFileSync(join(configDir, 'veto.config.yaml'), 'version: "1.0"\nmode: strict\nvalidation:\n  mode: local\n');
  });

  afterEach(() => rmSync(join(configDir, '..'), { recursive: true, force: true }));

  async function protectSet(rules: string): Promise<Record<string, Record<string, ToolFunction>>> {
    writeFileSync(join(configDir, 'rules', 'rules.yaml'), `version: "1.0"\n${rules}`);
    return await protect({
      read_file: { id: 'read-file', execute: async () => 'the secret' },
      send_email: { id: 'send-email', execute: async () => 'sent' },
    }, { configDir, logLevel: 'silent' }) as never;
  }

  it('applies output rules by a tool\'s key', async () => {
    const safe = await protectSet(`output_rules:
  - id: hide-secrets
    name: Hide secrets
    action: block
    tools: [read_file]
    output_conditions:
      - { field: output, operator: contains, value: secret }
`);

    await expect(safe.read_file.execute({})).rejects.toThrow('Hide secrets');
    await expect(safe.send_email.execute({})).resolves.toBe('sent');
  });

  it('applies rules about earlier calls by a tool\'s key', async () => {
    const safe = await protectSet(`rules:
  - id: no-email-after-reading
    name: No email after reading
    action: block
    tools: [send_email]
    blocked_by:
      - tool: read_file
`);

    await expect(safe.send_email.execute({})).resolves.toBe('sent');
    await safe.read_file.execute({});
    await expect(safe.send_email.execute({})).rejects.toThrow('No email after reading');
  });
});
