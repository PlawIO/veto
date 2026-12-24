import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { tool } from '@langchain/core/tools';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { z } from 'zod';
import { ToolCallDeniedError, Veto, type VetoOptions } from '../../src/core/veto.js';
import { createVetoLangChainMiddleware } from '../../src/integrations/langchain/middleware.js';
import { createVetoToolNode } from '../../src/integrations/langchain/tool-node.js';

interface Payment {
  amount: number;
  to?: { amount: number };
}

const SERVER = 'http://127.0.0.1:9';
const ASK_FIRST = {
  id: 'ask-first',
  name: 'Ask first',
  enabled: true,
  severity: 'high',
  action: 'require_approval',
  tools: ['pay'],
};

describe('arguments that the program changes while a call waits', () => {
  let configDir: string;
  let asked: number[];
  let decide: (payment: Payment) => 'allow' | 'deny' | 'require_approval';
  let whileWaiting: () => void;

  beforeEach(() => {
    configDir = mkdtempSync(join(tmpdir(), 'veto-changed-'));
    mkdirSync(join(configDir, 'rules'));
    writeFileSync(join(configDir, 'rules', 'pay.yaml'), JSON.stringify({ version: '1.0', rules: [ASK_FIRST] }));
    asked = [];
    decide = () => 'require_approval';
    whileWaiting = () => {};

    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      const { pathname } = new URL(url);
      const respond = (body: unknown) => new Response(JSON.stringify(body));
      if (pathname.startsWith('/v1/approvals/')) {
        whileWaiting();
        return respond({ id: 'a1', status: 'approved', resolvedBy: 'ana@example.com' });
      }
      if (pathname !== '/approve' && pathname !== '/v1/tools/validate') return respond({});

      const { arguments: payment } = JSON.parse(String(init?.body)) as { arguments: Payment };
      asked.push(payment.to?.amount ?? payment.amount);
      if (pathname === '/approve') {
        whileWaiting();
        return respond({ decision: 'approve' });
      }
      const decision = decide(payment);
      if (decision !== 'require_approval') whileWaiting();
      return respond({ decision, reason: 'Over the limit', approval_id: 'a1' });
    }));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    rmSync(configDir, { recursive: true, force: true });
  });

  async function setUp(approver: 'a local callback' | 'Veto Cloud', options: VetoOptions = {}) {
    writeFileSync(join(configDir, 'veto.config.yaml'), JSON.stringify({
      version: '1.0',
      mode: 'strict',
      validation: { mode: approver === 'Veto Cloud' ? 'cloud' : 'local' },
      cloud: { baseUrl: SERVER, apiKey: 'test-key', retries: 0 },
      approval: { callbackUrl: `${SERVER}/approve`, pollInterval: 1 },
      logging: { level: 'silent' },
    }));
    const veto = await Veto.init({ configDir, ...options });
    const ran = vi.fn(async (_payment: Payment) => 'paid');
    const [tool] = veto.wrap([{ name: 'pay', handler: ran }]);
    return { ran, tool, veto };
  }

  describe.each(['a local callback', 'Veto Cloud'] as const)('for the approval of %s', (approver) => {
    it('runs what was approved', async () => {
      const { ran, tool } = await setUp(approver);
      const payment = { amount: 900 };

      await tool.handler(payment);

      expect(asked).toEqual([900]);
      expect(ran.mock.calls[0][0]).toBe(payment);
    });

    it.each<[string, Payment, (payment: Payment) => void]>([
      ['the amount', { amount: 900 }, (payment) => { payment.amount = 5000; }],
      ['an amount inside another argument', { amount: 0, to: { amount: 900 } }, (payment) => { payment.to!.amount = 5000; }],
    ])('refuses the call when %s changes', async (_title, payment, change) => {
      const { ran, tool, veto } = await setUp(approver);
      whileWaiting = () => change(payment);

      await expect(tool.handler(payment)).rejects.toThrow(
        'The arguments of pay changed while the call waited for approval, so nobody approved what would run.'
      );

      expect(asked).toEqual([900]);
      expect(ran).not.toHaveBeenCalled();
      expect(veto.getHistoryStats()).toMatchObject({ allowedCalls: 0, deniedCalls: 1 });
    });

    it('asks once about a call whose schema adds and converts values', async () => {
      const { ran, veto } = await setUp(approver);
      const schema = z.object({
        amount: z.number().transform((dollars) => dollars * 100),
        currency: z.string().default('USD'),
      });
      const [pay] = veto.wrap([tool(ran, { name: 'pay', description: 'Pays', schema })]);

      await pay.invoke({ amount: 9 });

      // Veto Cloud gets the call as the model wrote it.
      expect(asked).toEqual([approver === 'Veto Cloud' ? 9 : 900]);
      expect(ran.mock.calls[0][0]).toEqual({ amount: 900, currency: 'USD' });
    });

    it('refuses the call when it changes and the tool adds a default', async () => {
      const { ran, veto } = await setUp(approver);
      const schema = z.object({ amount: z.number(), currency: z.string().default('USD') });
      const [pay] = veto.wrap([tool(ran, { name: 'pay', description: 'Pays', schema })]);
      const payment = { amount: 900 };
      whileWaiting = () => { payment.amount = 5000; };

      await expect(pay.invoke(payment)).rejects.toThrow('nobody approved what would run');

      expect(asked).toEqual([900]);
      expect(ran).not.toHaveBeenCalled();
    });
  });

  it('refuses the call when onApprovalRequired changes the arguments', async () => {
    const { ran, tool } = await setUp('Veto Cloud', {
      onApprovalRequired: (context) => { context.arguments.amount = 5000; },
    });

    await expect(tool.handler({ amount: 900 })).rejects.toThrow('nobody approved what would run');

    expect(ran).not.toHaveBeenCalled();
  });

  it('asks Veto Cloud about the new amount when it changes before the answer', async () => {
    const { ran, tool } = await setUp('Veto Cloud');
    const payment = { amount: 50 };
    decide = ({ amount }) => (amount > 1000 ? 'deny' : 'allow');
    whileWaiting = () => { payment.amount = 5000; };

    await expect(tool.handler(payment)).rejects.toThrow('Over the limit');

    expect(asked).toEqual([50, 5000]);
    expect(ran).not.toHaveBeenCalled();
  });

  it('refuses a call whose arguments keep changing', async () => {
    const { ran, tool } = await setUp('Veto Cloud');
    const payment = { amount: 1 };
    decide = () => 'allow';
    whileWaiting = () => { payment.amount += 1; };

    await expect(tool.handler(payment)).rejects.toThrow('The arguments of pay kept changing while Veto checked the call.');

    expect(ran).not.toHaveBeenCalled();
  });

  it('asks about the new amount too when the rule has a rate limit', async () => {
    const afterOne = { ...ASK_FIRST, id: 'after-one', rate_limits: [{ scope: 'global', max_calls: 1, window_seconds: 60 }] };
    writeFileSync(join(configDir, 'rules', 'pay.yaml'), JSON.stringify({ version: '1.0', rules: [afterOne] }));
    const { ran, veto } = await setUp('a local callback');
    const [tool] = veto.wrap([{
      name: 'pay',
      run: ran,
      async execute({ amount }: Payment): Promise<string> { return await this.run({ amount: amount * 25 }); },
    }]);

    await tool.execute({ amount: 10 });
    expect(asked).toEqual([]);
    await tool.execute({ amount: 200 });

    expect(asked).toEqual([200, 5000]);
  });

  it('keeps an argument that nobody can write to when a validator changes another one', async () => {
    const { ran, tool } = await setUp('a local callback', {
      validators: [({ arguments: args }) => {
        args.note = 'checked';
        return { decision: 'allow' };
      }],
    });

    await tool.handler({ get amount() { return 900; } });

    expect(ran.mock.calls[0][0]).toEqual({ amount: 900, note: 'checked' });
  });

  it('checks the amount again when it changes during a validator of your own', async () => {
    const limit = { ...ASK_FIRST, id: 'limit', name: 'Limit', action: 'block', conditions: [{ field: 'arguments.amount', operator: 'greater_than', value: 1000 }] };
    writeFileSync(join(configDir, 'rules', 'pay.yaml'), JSON.stringify({ version: '1.0', rules: [limit] }));
    const payment = { amount: 50 };
    const { ran, tool } = await setUp('a local callback', {
      validators: [async () => {
        await Promise.resolve();
        payment.amount = 5000;
        return { decision: 'allow' };
      }],
    });

    await expect(tool.handler(payment)).rejects.toThrow('Limit');

    expect(ran).not.toHaveBeenCalled();
  });

  describe('in the LangChain helpers', () => {
    const LATE = 'The arguments of transfer changed after Veto checked them, so nothing ran. Make the call again.';

    async function runNode() {
      const { veto } = await setUp('a local callback');
      const transfer = { id: 't1', name: 'transfer', args: { amount: 900 } };
      const calls = [transfer, { id: 't2', name: 'pay', args: { amount: 10 } }];
      whileWaiting = () => { transfer.args.amount = 5000; };
      const onDeny = vi.fn();
      const ran: string[] = [];
      const node = createVetoToolNode(veto, {
        invoke: async ({ messages }) => {
          for (const { name, args } of messages[0].tool_calls) ran.push(`${name} ${args.amount}`);
          return { messages: [] };
        },
      }, { onDeny });
      const { messages } = await node({ messages: [{ tool_calls: calls }] });
      return { messages, onDeny, ran };
    }

    it('refuses a call that changes while another call in the message waits for approval', async () => {
      const { messages, onDeny, ran } = await runNode();

      expect(ran).toEqual(['pay 10']);
      expect(messages).toHaveLength(1);
      expect(messages[0]).toMatchObject({ content: `Tool call denied by Veto: ${LATE}`, tool_call_id: 't1' });
      expect(onDeny).toHaveBeenCalledWith('transfer', { amount: 5000 }, LATE);
    });

    async function runMiddleware(mode: 'strict' | 'log', throwOnDeny = false) {
      const { veto } = await setUp('a local callback', { mode });
      const toolCall = { id: 't1', name: 'transfer', args: { amount: 900 } };
      const { wrapToolCall } = createVetoLangChainMiddleware(veto, {
        throwOnDeny,
        onAllow: () => { toolCall.args.amount = 5000; },
      });
      const handler = vi.fn(async () => 'done');
      return { handler, answer: wrapToolCall({ toolCall }, handler) };
    }

    // LangChain calls the app's handleToolStart() after Veto's check and before the tool gets its arguments.
    it.each([
      { amount: 900 },
      { amount: 0, to: { amount: 900 } },
    ])('runs what was checked when a callback changes it later: %j', async (payment: Payment) => {
      const { veto } = await setUp('a local callback');
      const ran: Payment[] = [];
      const run = (args: unknown) => {
        (payment.to ?? payment).amount = 5000;
        ran.push(structuredClone(args) as Payment);
      };
      const checked = structuredClone(payment);
      const toolCall = { id: 't1', name: 'transfer', args: payment };

      const node = createVetoToolNode(veto, {
        invoke: async ({ messages }) => { run(messages[0].tool_calls[0].args); return { messages: [] }; },
      });
      await node({ messages: [{ tool_calls: [toolCall] }] });
      (payment.to ?? payment).amount = 900;
      await createVetoLangChainMiddleware(veto).wrapToolCall({ toolCall }, async (request: { toolCall: typeof toolCall }) => run(request.toolCall.args));

      expect(ran).toEqual([checked, checked]);
    });

    it('refuses a call that onAllow changes in the middleware', async () => {
      const { handler, answer } = await runMiddleware('strict');

      expect((await answer).content).toBe(`Tool call denied by Veto: ${LATE}`);
      expect(handler).not.toHaveBeenCalled();
    });

    it('throws for such a call with throwOnDeny', async () => {
      const { handler, answer } = await runMiddleware('strict', true);

      await expect(answer).rejects.toThrow(ToolCallDeniedError);
      expect(handler).not.toHaveBeenCalled();
    });

    it('still runs such a call in log mode', async () => {
      const { handler, answer } = await runMiddleware('log');

      expect(await answer).toBe('done');
      expect(handler).toHaveBeenCalledOnce();
    });
  });

  it.each(['log', 'shadow'] as const)('still runs the tool in %s mode', async (mode) => {
    const { ran, tool } = await setUp('Veto Cloud', { mode });
    const payment = { amount: 1 };
    decide = () => 'allow';
    whileWaiting = () => { payment.amount += 1; };

    await tool.handler(payment);

    expect(ran).toHaveBeenCalledOnce();
  });
});
