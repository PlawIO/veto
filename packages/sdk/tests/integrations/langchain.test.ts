import { randomUUID } from 'node:crypto';
import { tool } from '@langchain/core/tools';
import { describe, it, expect, vi } from 'vitest';
import { z } from 'zod';
import {
  createVetoLangChainMiddleware,
  type VetoLangChainMiddlewareOptions,
} from '../../src/integrations/langchain/middleware.js';
import { createVetoToolNode } from '../../src/integrations/langchain/tool-node.js';
import { createVetoCallbackHandler } from '../../src/integrations/langchain/callback.js';
import { Veto } from '../../src/core/veto.js';
import type { Rule } from '../../src/rules/types.js';
import type { NamedValidator } from '../../src/types/config.js';

function createMockVeto(decision: 'allow' | 'deny' = 'allow', reason?: string) {
  return {
    validateToolCall: vi.fn().mockResolvedValue({
      allowed: decision !== 'deny',
      validationResult: { decision, reason },
      originalCall: { id: 'call_123', name: 'test', arguments: {} },
      finalArguments: { modified: true },
    }),
  } as any;
}

describe('LangChain Middleware', () => {
  describe('createVetoLangChainMiddleware', () => {
    it('should return a middleware with name and wrapToolCall', () => {
      const veto = createMockVeto();
      const middleware = createVetoLangChainMiddleware(veto);

      expect(middleware.name).toBe('VetoGuardrail');
      expect(middleware.wrapToolCall).toBeTypeOf('function');
    });

    it('should pass through allowed tool calls to handler', async () => {
      const veto = createMockVeto('allow');
      const middleware = createVetoLangChainMiddleware(veto);

      const handler = vi.fn().mockResolvedValue({ content: 'result' });
      const request = {
        toolCall: { name: 'search', args: { query: 'test' }, id: 'tc_1' },
      };

      await middleware.wrapToolCall(request, handler);

      expect(handler).toHaveBeenCalled();
      expect(veto.validateToolCall).toHaveBeenCalledWith(
        expect.objectContaining({ name: 'search', arguments: { query: 'test' } }),
      );
    });

    it('should block denied tool calls without calling handler', async () => {
      const veto = createMockVeto('deny', 'Blocked by policy');
      const middleware = createVetoLangChainMiddleware(veto);

      const handler = vi.fn();
      const request = {
        toolCall: { name: 'delete_file', args: { path: '/tmp' }, id: 'tc_1' },
      };

      const denied = await middleware.wrapToolCall(request, handler);

      expect(handler).not.toHaveBeenCalled();
      expect(denied).toHaveProperty('content');
      expect(denied.content).toContain('Tool call denied by Veto');
    });

    it('should throw ToolCallDeniedError when throwOnDeny is true', async () => {
      const veto = createMockVeto('deny', 'Blocked');
      const middleware = createVetoLangChainMiddleware(veto, { throwOnDeny: true });

      const handler = vi.fn();
      const request = {
        toolCall: { name: 'delete_file', args: { path: '/tmp' }, id: 'tc_1' },
      };

      await expect(middleware.wrapToolCall(request, handler)).rejects.toThrow(
        'Tool call denied: delete_file',
      );
      expect(handler).not.toHaveBeenCalled();
    });

    it('should call onAllow callback for allowed calls', async () => {
      const veto = createMockVeto('allow');
      const onAllow = vi.fn();
      const middleware = createVetoLangChainMiddleware(veto, { onAllow });

      const handler = vi.fn().mockResolvedValue({ content: 'ok' });
      const request = {
        toolCall: { name: 'search', args: { query: 'hello' }, id: 'tc_1' },
      };

      await middleware.wrapToolCall(request, handler);

      expect(onAllow).toHaveBeenCalledWith('search', { query: 'hello' });
    });

    it('should call onDeny callback for denied calls', async () => {
      const veto = createMockVeto('deny', 'Not allowed');
      const onDeny = vi.fn();
      const middleware = createVetoLangChainMiddleware(veto, { onDeny });

      const handler = vi.fn();
      const request = {
        toolCall: { name: 'delete_file', args: { path: '/root' }, id: 'tc_1' },
      };

      await middleware.wrapToolCall(request, handler);

      expect(onDeny).toHaveBeenCalledWith('delete_file', { path: '/root' }, 'Not allowed');
    });

    it('should forward modified arguments to handler', async () => {
      const modifiedArgs = { query: 'sanitized' };
      const veto = {
        validateToolCall: vi.fn().mockResolvedValue({
          allowed: true,
          validationResult: { decision: 'allow' },
          originalCall: { id: 'tc_1', name: 'search', arguments: {} },
          finalArguments: modifiedArgs,
        }),
      } as any;

      const middleware = createVetoLangChainMiddleware(veto);

      const handler = vi.fn().mockResolvedValue({ content: 'ok' });
      const request = {
        toolCall: { name: 'search', args: { query: 'original' }, id: 'tc_1' },
      };

      await middleware.wrapToolCall(request, handler);

      expect(handler).toHaveBeenCalledWith(
        expect.objectContaining({
          toolCall: expect.objectContaining({ args: modifiedArgs }),
        }),
      );
    });

    it('should pass original request when args are not modified', async () => {
      const veto = {
        validateToolCall: vi.fn().mockResolvedValue({
          allowed: true,
          validationResult: { decision: 'allow' },
          originalCall: { id: 'tc_1', name: 'search', arguments: {} },
          finalArguments: { query: 'test' }, // same as input
        }),
      } as any;

      const middleware = createVetoLangChainMiddleware(veto);

      const handler = vi.fn().mockResolvedValue({ content: 'ok' });
      const request = {
        toolCall: { name: 'search', args: { query: 'test' }, id: 'tc_1' },
      };

      await middleware.wrapToolCall(request, handler);

      // Handler called with original request (not spread with modified args)
      expect(handler).toHaveBeenCalledWith(request);
    });

    it('should generate a call ID when none is provided', async () => {
      const veto = createMockVeto('allow');
      const middleware = createVetoLangChainMiddleware(veto);

      const handler = vi.fn().mockResolvedValue({ content: 'ok' });
      const request = {
        toolCall: { name: 'search', args: { query: 'test' } },
      };

      await middleware.wrapToolCall(request, handler);

      const callArg = veto.validateToolCall.mock.calls[0][0];
      expect(callArg.id).toBeTruthy();
      expect(callArg.id).toMatch(/^call_/);
    });

    describe('when middleware after it changes the call', () => {
      type Request = { toolCall: { args: { amount: number } }; tool: { invoke: (call: unknown) => Promise<unknown> } };

      const makeRule = (name: string, parts: Partial<Rule>): Rule => ({
        // Every Veto in this process counts calls under the rule's ID.
        id: randomUUID(), name, enabled: true, severity: 'high', action: 'block', tools: ['transfer'], ...parts,
      });

      function setUp(options: VetoLangChainMiddlewareOptions = {}) {
        const ran: number[] = [];
        const transfer = tool(async ({ amount }) => { ran.push(amount); return 'sent'; }, {
          name: 'transfer',
          description: 'Sends money',
          schema: z.object({ amount: z.number() }),
        });
        const rules = [
          makeRule('Limit', { conditions: [{ field: 'arguments.amount', operator: 'greater_than', value: 1000 }] }),
          makeRule('Once', { blocked_by: [{ tool: 'transfer', within: 60 }] }),
          makeRule('Once per minute', { rate_limits: [{ scope: 'global', max_calls: 1, window_seconds: 60 }] }),
        ];
        const veto = Veto.fromRules({ rules, logLevel: 'silent' });
        const { wrapToolCall } = createVetoLangChainMiddleware(veto, options);
        const run = (later: (request: Request) => Promise<unknown>) => wrapToolCall(
          { toolCall: { name: 'transfer', args: { amount: 10 }, id: 'tc_1' }, tool: transfer },
          later,
        );
        return { ran, run };
      }

      const callTool = ({ tool: transfer, toolCall }: Request) => transfer.invoke({ ...toolCall, type: 'tool_call' });
      const edit = (amount: number) => (request: Request) => callTool({ ...request, toolCall: { ...request.toolCall, args: { amount } } });
      const editInPlace = (amount: number) => (request: Request) => {
        request.toolCall.args.amount = amount;
        return callTool(request);
      };

      it.each([['a copy', edit], ['the call itself', editInPlace]])('refuses an amount over the limit in %s', async (_, change) => {
        const onDeny = vi.fn();
        const { ran, run } = setUp({ onDeny });

        expect(await run(change(5000))).toMatchObject({ content: 'Tool call denied by Veto: Matched rule: Limit', tool_call_id: 'tc_1' });
        await expect(setUp({ throwOnDeny: true }).run(change(5000))).rejects.toThrow('Tool call denied: transfer');
        expect(onDeny).toHaveBeenCalledWith('transfer', { amount: 5000 }, 'Matched rule: Limit');
        expect(ran).toEqual([]);
      });

      it('runs an allowed change and counts it as one call', async () => {
        const { ran, run } = setUp();

        await run(async (request) => [await edit(500)(request), await edit(500)(request)]);
        expect(ran).toEqual([500, 500]);

        expect(await run(callTool)).toMatchObject({ content: 'Tool call denied by Veto: Matched rule: Once' });
        expect(ran).toEqual([500, 500]);
      });

      it('counts a second payment after the first one ran', async () => {
        const { ran, run } = setUp();

        const answers = await run(async (request) => [await edit(500)(request), await edit(600)(request)]);

        expect(ran).toEqual([500]);
        expect(answers).toEqual([
          expect.objectContaining({ content: 'sent' }),
          expect.objectContaining({ content: 'Tool call denied by Veto: Matched rule: Once' }),
        ]);
      });

      it('checks a call once when nothing changes it, also when it is tried again', async () => {
        const onAllow = vi.fn();
        const { ran, run } = setUp({ onAllow });

        await run(async (request) => [await callTool(request), await request.tool.invoke(request.toolCall.args)]);

        expect(ran).toEqual([10, 10]);
        expect(onAllow).toHaveBeenCalledTimes(1);
      });
    });
  });
});

describe('LangGraph ToolNode Wrapper', () => {
  describe('createVetoToolNode', () => {
    it('should delegate to toolNode when all calls are allowed', async () => {
      const veto = createMockVeto('allow');
      veto.validateToolCall.mockImplementation(async (call: { arguments: unknown }) => ({
        allowed: true,
        validationResult: { decision: 'allow' },
        originalCall: call,
        finalArguments: call.arguments,
      }));
      const toolNode = { invoke: vi.fn().mockResolvedValue({ messages: [{ content: 'result' }] }) };
      const vetoNode = createVetoToolNode(veto, toolNode);

      const state = {
        messages: [
          {
            tool_calls: [
              { name: 'search', args: { query: 'test' }, id: 'tc_1' },
            ],
          },
        ],
      };

      const result = await vetoNode(state);

      expect(toolNode.invoke).toHaveBeenCalledWith(state);
    });

    it('should return denied messages when a tool call is blocked', async () => {
      const veto = createMockVeto('deny', 'Blocked');
      const toolNode = { invoke: vi.fn() };
      const vetoNode = createVetoToolNode(veto, toolNode);

      const state = {
        messages: [
          {
            tool_calls: [
              { name: 'delete_file', args: { path: '/tmp' }, id: 'tc_1' },
            ],
          },
        ],
      };

      const result = await vetoNode(state);

      expect(toolNode.invoke).not.toHaveBeenCalled();
      expect(result.messages).toHaveLength(1);
      expect(result.messages[0].content).toContain('Tool call denied by Veto');
    });

    it('should delegate when no tool_calls present', async () => {
      const veto = createMockVeto('allow');
      const toolNode = { invoke: vi.fn().mockResolvedValue({ messages: [] }) };
      const vetoNode = createVetoToolNode(veto, toolNode);

      const state = { messages: [{ content: 'Hello' }] };

      await vetoNode(state);

      expect(toolNode.invoke).toHaveBeenCalledWith(state);
      expect(veto.validateToolCall).not.toHaveBeenCalled();
    });

    it('should call onAllow for allowed calls', async () => {
      const veto = createMockVeto('allow');
      const onAllow = vi.fn();
      const toolNode = { invoke: vi.fn().mockResolvedValue({ messages: [] }) };
      const vetoNode = createVetoToolNode(veto, toolNode, { onAllow });

      const state = {
        messages: [
          { tool_calls: [{ name: 'search', args: { q: 'hi' }, id: 'tc_1' }] },
        ],
      };

      await vetoNode(state);

      expect(onAllow).toHaveBeenCalledWith('search', { q: 'hi' });
    });

    it('should call onDeny for denied calls', async () => {
      const veto = createMockVeto('deny', 'Not allowed');
      const onDeny = vi.fn();
      const toolNode = { invoke: vi.fn() };
      const vetoNode = createVetoToolNode(veto, toolNode, { onDeny });

      const state = {
        messages: [
          { tool_calls: [{ name: 'rm', args: {}, id: 'tc_1' }] },
        ],
      };

      await vetoNode(state);

      expect(onDeny).toHaveBeenCalledWith('rm', {}, 'Not allowed');
    });

    it('should execute allowed calls and return denial messages for denied ones on partial denial', async () => {
      const veto = {
        validateToolCall: vi.fn()
          .mockResolvedValueOnce({
            allowed: true,
            validationResult: { decision: 'allow' },
            originalCall: { id: 'tc_1', name: 'search', arguments: {} },
            finalArguments: {},
          })
          .mockResolvedValueOnce({
            allowed: false,
            validationResult: { decision: 'deny', reason: 'Blocked' },
            originalCall: { id: 'tc_2', name: 'delete_file', arguments: {} },
            finalArguments: {},
          })
          .mockResolvedValueOnce({
            allowed: true,
            validationResult: { decision: 'allow' },
            originalCall: { id: 'tc_3', name: 'read_file', arguments: {} },
            finalArguments: {},
          }),
      } as any;

      const toolNode = {
        invoke: vi.fn().mockResolvedValue({
          messages: [
            { content: 'search result', tool_call_id: 'tc_1' },
            { content: 'file content', tool_call_id: 'tc_3' },
          ],
        }),
      };
      const vetoNode = createVetoToolNode(veto, toolNode);

      const state = {
        messages: [
          {
            tool_calls: [
              { name: 'search', args: { q: 'test' }, id: 'tc_1' },
              { name: 'delete_file', args: { path: '/tmp' }, id: 'tc_2' },
              { name: 'read_file', args: { path: 'readme' }, id: 'tc_3' },
            ],
          },
        ],
      };

      const result = await vetoNode(state);

      expect(veto.validateToolCall).toHaveBeenCalledTimes(3);
      // toolNode invoked with only allowed calls
      expect(toolNode.invoke).toHaveBeenCalledTimes(1);
      const invokedState = toolNode.invoke.mock.calls[0][0];
      expect(invokedState.messages[0].tool_calls).toHaveLength(2);
      expect(invokedState.messages[0].tool_calls[0].name).toBe('search');
      expect(invokedState.messages[0].tool_calls[1].name).toBe('read_file');
      // Merged results: 1 denial + 2 allowed
      expect(result.messages).toHaveLength(3);
      expect(result.messages[0].content).toContain('Blocked');
      expect(result.messages[0].tool_call_id).toBe('tc_2');
      expect(result.messages[1].content).toBe('search result');
      expect(result.messages[2].content).toBe('file content');
    });

    it('should correctly deny tool calls that have no explicit id', async () => {
      const veto = {
        validateToolCall: vi.fn()
          .mockResolvedValueOnce({
            allowed: true,
            validationResult: { decision: 'allow' },
            originalCall: { id: 'generated_1', name: 'search', arguments: {} },
            finalArguments: {},
          })
          .mockResolvedValueOnce({
            allowed: false,
            validationResult: { decision: 'deny', reason: 'Blocked' },
            originalCall: { id: 'generated_2', name: 'delete_file', arguments: {} },
            finalArguments: {},
          }),
      } as any;

      const toolNode = {
        invoke: vi.fn().mockResolvedValue({
          messages: [{ content: 'search result' }],
        }),
      };
      const vetoNode = createVetoToolNode(veto, toolNode);

      // Tool calls WITHOUT explicit ids
      const state = {
        messages: [
          {
            tool_calls: [
              { name: 'search', args: { q: 'test' } },
              { name: 'delete_file', args: { path: '/tmp' } },
            ],
          },
        ],
      };

      const result = await vetoNode(state);

      expect(veto.validateToolCall).toHaveBeenCalledTimes(2);
      // toolNode must be invoked with ONLY the allowed call
      expect(toolNode.invoke).toHaveBeenCalledTimes(1);
      const invokedState = toolNode.invoke.mock.calls[0][0];
      expect(invokedState.messages[0].tool_calls).toHaveLength(1);
      expect(invokedState.messages[0].tool_calls[0].name).toBe('search');
      // Result: 1 denial + 1 allowed
      expect(result.messages).toHaveLength(2);
      expect(result.messages[0].content).toContain('Blocked');
    });

    it('should return denial messages for multiple denied calls', async () => {
      const veto = {
        validateToolCall: vi.fn()
          .mockResolvedValueOnce({
            allowed: false,
            validationResult: { decision: 'deny', reason: 'No search' },
            originalCall: { id: 'tc_1', name: 'search', arguments: {} },
            finalArguments: {},
          })
          .mockResolvedValueOnce({
            allowed: false,
            validationResult: { decision: 'deny', reason: 'No delete' },
            originalCall: { id: 'tc_2', name: 'delete_file', arguments: {} },
            finalArguments: {},
          }),
      } as any;

      const toolNode = { invoke: vi.fn() };
      const vetoNode = createVetoToolNode(veto, toolNode);

      const state = {
        messages: [
          {
            tool_calls: [
              { name: 'search', args: {}, id: 'tc_1' },
              { name: 'delete_file', args: {}, id: 'tc_2' },
            ],
          },
        ],
      };

      const result = await vetoNode(state);

      expect(veto.validateToolCall).toHaveBeenCalledTimes(2);
      expect(result.messages).toHaveLength(2);
      expect(result.messages[0].content).toContain('No search');
      expect(result.messages[0].tool_call_id).toBe('tc_1');
      expect(result.messages[1].content).toContain('No delete');
      expect(result.messages[1].tool_call_id).toBe('tc_2');
      expect(toolNode.invoke).not.toHaveBeenCalled();
    });
  });
});

describe('createVetoToolNode with what LangGraph passes a node', () => {
  const limit = (action: 'block' | 'require_approval') => ({
    id: 'limit-transfers',
    name: 'Limit transfers',
    enabled: true,
    severity: 'high' as const,
    action,
    tools: ['transfer_funds'],
    conditions: [{ field: 'arguments.amount', operator: 'greater_than' as const, value: 1000 }],
  });
  const create = (
    action: 'block' | 'require_approval' = 'block',
    options: { mode?: 'strict' | 'log' | 'shadow'; validators?: NamedValidator[] } = {},
  ) => Veto.fromRules({ rules: [limit(action)], logLevel: 'silent', ...options });

  class AIMessage {
    constructor(public tool_calls: Array<{ name: string; args: { amount: number }; id: string }> = []) {}
    getType(): string { return 'ai'; }
  }
  const pay = { content: 'pay', getType: () => 'human' };
  const call = (amount: number, id = 'call-1') => ({ name: 'transfer_funds', args: { amount }, id });

  /** Finds the calls to run the way LangGraph's ToolNode does. */
  function createToolNode() {
    const sent: number[] = [];
    const invoke = async (state: any): Promise<any> => {
      const messages: any[] = Array.isArray(state) ? state : state.messages;
      const answered = messages?.map((message) => message.tool_call_id);
      const calls = state.lg_tool_call
        ? [state.lg_tool_call]
        : messages.findLast((message) => message.getType?.() === 'ai').tool_calls
          .filter(({ id }: { id: string }) => !answered.includes(id));
      sent.push(...calls.map((item: ReturnType<typeof call>) => item.args.amount));
      const answers = calls.map((item: ReturnType<typeof call>) => ({ content: 'sent', tool_call_id: item.id }));
      return Array.isArray(state) ? answers : { messages: answers };
    };
    return { sent, invoke };
  }

  const states: Record<string, (item: ReturnType<typeof call>) => unknown> = {
    'the model\'s message last': (item) => ({ messages: [pay, new AIMessage([item])] }),
    'a message after the model\'s': (item) => ({ messages: [new AIMessage([item]), pay] }),
    'a list of messages': (item) => [pay, new AIMessage([item])],
    'one call from Send': (item) => ({ messages: [new AIMessage([item, call(20, 'other')])], lg_tool_call: item }),
    'another call answered already': (item) => ({
      messages: [new AIMessage([call(5000, 'done'), item]), { content: 'sent', tool_call_id: 'done' }],
    }),
  };
  const contents = (result: any): string[] => (
    (Array.isArray(result) ? result : result.messages).map((message: { content: string }) => message.content)
  );

  describe.each(['block', 'require_approval'] as const)('and a rule with action %s', (action) => {
    it.each(Object.keys(states))('stops the call in %s', async (name) => {
      const toolNode = createToolNode();
      const node = createVetoToolNode(create(action), toolNode);

      expect(contents(await node(states[name](call(12000))))).toEqual([expect.stringContaining('denied by Veto')]);
      expect(toolNode.sent).toEqual([]);

      expect(contents(await node(states[name](call(10))))).toEqual(['sent']);
      expect(toolNode.sent).toEqual([10]);
    });
  });

  it('runs only the approved calls, in a message of the same class', async () => {
    const toolNode = createToolNode();
    const asked = new AIMessage([call(12000, 'a'), call(10, 'b')]);

    const result = await createVetoToolNode(create(), toolNode)({ messages: [asked] });

    expect(toolNode.sent).toEqual([10]);
    expect(contents(result)).toEqual([expect.stringContaining('Limit transfers'), 'sent']);
    expect(asked.tool_calls).toHaveLength(2);
  });

  it('passes on what a validator changed', async () => {
    const toolNode = createToolNode();
    const lower: NamedValidator = {
      name: 'lower',
      priority: 10,
      validate: () => ({ decision: 'modify', modifiedArguments: { amount: 500 } }),
    };

    await createVetoToolNode(create('block', { validators: [lower] }), toolNode)({ messages: [new AIMessage([call(12000)])] });

    expect(toolNode.sent).toEqual([500]);
  });

  it('puts denials next to a Command', async () => {
    const command = { goto: 'next' };
    const node = createVetoToolNode(create(), { invoke: async () => [command] });

    const [denied, returned] = await node({ messages: [new AIMessage([call(12000, 'a'), call(10, 'b')])] });

    expect(contents(denied)).toEqual([expect.stringContaining('Limit transfers')]);
    expect(returned).toBe(command);
  });

  it('refuses a state without messages', async () => {
    const node = createVetoToolNode(create(), createToolNode());

    await expect(node({ chat: [new AIMessage([call(12000)])] })).rejects.toThrow('found no messages');
  });

  it.each(['log', 'shadow'] as const)('runs the tool in %s mode', async (mode) => {
    const toolNode = createToolNode();

    await createVetoToolNode(create('block', { mode }), toolNode)({ messages: [new AIMessage([call(12000)])] });
    await createVetoToolNode(create('require_approval', { mode }), toolNode)({ messages: [new AIMessage([call(12000)])] });

    expect(toolNode.sent).toEqual([12000, 12000]);
  });
});

describe('LangChain Callback Handler', () => {
  describe('createVetoCallbackHandler', () => {
    it('should call onToolStart with tool name', async () => {
      const onToolStart = vi.fn();
      const handler = createVetoCallbackHandler({ onToolStart });

      await handler.handleToolStart({ name: 'search' }, '{"query":"test"}');

      expect(onToolStart).toHaveBeenCalledWith('search', '{"query":"test"}');
    });

    it('should call onToolEnd with output and preserve tool name via runId', async () => {
      const onToolStart = vi.fn();
      const onToolEnd = vi.fn();
      const handler = createVetoCallbackHandler({ onToolStart, onToolEnd });

      await handler.handleToolStart({ name: 'search' }, '{"q":"test"}', 'run_1');
      await handler.handleToolEnd('result data', 'run_1');

      expect(onToolEnd).toHaveBeenCalledWith('search', 'result data');
    });

    it('should call onToolEnd with empty name when no runId', async () => {
      const onToolEnd = vi.fn();
      const handler = createVetoCallbackHandler({ onToolEnd });

      await handler.handleToolEnd('result data');

      expect(onToolEnd).toHaveBeenCalledWith('', 'result data');
    });

    it('should call onToolError with error and preserve tool name via runId', async () => {
      const onToolStart = vi.fn();
      const onToolError = vi.fn();
      const handler = createVetoCallbackHandler({ onToolStart, onToolError });

      const error = new Error('Something failed');
      await handler.handleToolStart({ name: 'dangerous_tool' }, '{}', 'run_2');
      await handler.handleToolError(error, 'run_2');

      expect(onToolError).toHaveBeenCalledWith('dangerous_tool', error);
    });

    it('should call onToolError with empty name when no runId', async () => {
      const onToolError = vi.fn();
      const handler = createVetoCallbackHandler({ onToolError });

      const error = new Error('Something failed');
      await handler.handleToolError(error);

      expect(onToolError).toHaveBeenCalledWith('', error);
    });

    it('should handle missing tool name gracefully', async () => {
      const onToolStart = vi.fn();
      const handler = createVetoCallbackHandler({ onToolStart });

      await handler.handleToolStart({}, '{}');

      expect(onToolStart).toHaveBeenCalledWith('unknown', '{}');
    });
  });
});
