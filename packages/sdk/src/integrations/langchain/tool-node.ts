import { denyLateChange, hasChangedLate, type InterceptionResult } from '../../core/interceptor.js';
import { getSchemaReader } from '../../core/tool-schema.js';
import type { Veto } from '../../core/veto.js';
import { generateToolCallId } from '../../utils/id.js';
import { copyArguments } from '../../utils/tool-arguments.js';

export interface VetoToolNodeOptions {
  /** Called when a tool call is allowed. */
  onAllow?: (toolName: string, args: Record<string, unknown>) => void | Promise<void>;
  /** Called when a tool call is denied. */
  onDeny?: (toolName: string, args: Record<string, unknown>, reason: string) => void | Promise<void>;
}

interface NodeToolCall {
  name: string;
  args: Record<string, unknown>;
  id?: string;
}

interface PendingCalls {
  /** The calls that LangGraph's ToolNode would run. */
  calls: NodeToolCall[];
  /** The state for a ToolNode that should run only these. */
  withCalls: (calls: NodeToolCall[]) => unknown;
}

async function loadOptionalModule<T>(moduleName: string): Promise<T> {
  return await import(moduleName) as T;
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

function isFromModel(message: any): boolean {
  return Array.isArray(message?.tool_calls) || message?.getType?.() === 'ai' || message?._getType?.() === 'ai';
}

function findCalls(state: any): PendingCalls {
  // Send('tools', { ...state, lg_tool_call }) asks for this one call only.
  if (isObject(state) && 'lg_tool_call' in state) {
    return {
      calls: [state.lg_tool_call as NodeToolCall],
      withCalls: ([call]) => ({ ...state, lg_tool_call: call }),
    };
  }

  const messages: unknown = Array.isArray(state) ? state : state?.messages;
  if (!Array.isArray(messages)) {
    throw new Error(
      'Veto found no messages in this state, so it can\'t check which tools LangGraph would run. '
      + 'Pass what LangGraph gives a node: { messages }, a list of messages, or { lg_tool_call }.'
    );
  }

  // LangGraph runs the calls in the model's latest message, even when other messages follow it.
  let index = messages.length - 1;
  while (index >= 0 && !isFromModel(messages[index])) index -= 1;
  const message = messages[index];
  const answered = new Set(messages.map((item) => item?.tool_call_id).filter((id) => id !== undefined));
  const calls: NodeToolCall[] = message?.tool_calls ?? [];

  return {
    calls: calls.filter(({ id }) => id === undefined || !answered.has(id)),
    withCalls: (replacements) => {
      if (replacements.length === 0) return state;
      const copy = Object.assign(Object.create(Object.getPrototypeOf(message)), message, { tool_calls: replacements });
      const changed = messages.map((item, position) => (position === index ? copy : item));
      return Array.isArray(state) ? changed : { ...state, messages: changed };
    },
  };
}

/** Puts the messages for denied calls in front of what the ToolNode returned for the others. */
function addDenials(state: unknown, denials: unknown[], result: any): unknown {
  if (!Array.isArray(result)) return { ...result, messages: [...denials, ...(result?.messages ?? [])] };
  if (Array.isArray(state) && result.every((item) => isObject(item) && 'tool_call_id' in item)) {
    return [...denials, ...result];
  }
  // A tool returned a Command, so LangGraph takes a list with one update per item.
  return [Array.isArray(state) ? denials : { messages: denials }, ...result];
}

/**
 * Create a LangGraph-compatible node function that validates tool calls
 * through Veto before delegating to a real ToolNode.
 *
 * This is for users building raw LangGraph graphs who want per-node
 * validation without using `createAgent` + middleware.
 *
 * @example
 * ```ts
 * import { StateGraph, MessagesAnnotation, START, END } from '@langchain/langgraph';
 * import { ToolNode, toolsCondition } from '@langchain/langgraph/prebuilt';
 * import { Veto } from 'veto-sdk';
 * import { createVetoToolNode } from 'veto-sdk/integrations/langchain';
 *
 * const veto = await Veto.init();
 * const toolNode = new ToolNode([searchTool, emailTool]);
 * const vetoToolNode = createVetoToolNode(veto, toolNode);
 *
 * const graph = new StateGraph(MessagesAnnotation)
 *   .addNode('agent', callModel)
 *   .addNode('tools', vetoToolNode)
 *   .addEdge(START, 'agent')
 *   .addConditionalEdges('agent', toolsCondition, ['tools', END])
 *   .addEdge('tools', 'agent')
 *   .compile();
 * ```
 */
export function createVetoToolNode(
  veto: Veto,
  toolNode: { invoke: (state: any) => Promise<any>; tools?: ReadonlyArray<{ name?: string }> },
  options?: VetoToolNodeOptions,
): (state: any) => Promise<any> {
  const onAllow = options?.onAllow;
  const onDeny = options?.onDeny;

  return async (state: any) => {
    const { calls, withCalls } = findCalls(state);

    // Validate ALL tool calls before running any.
    let allowed: Array<{ call: NodeToolCall; callId: string; result: InterceptionResult }> = [];
    const denied: Array<{ callId: string; reason: string }> = [];
    const deny = async (call: NodeToolCall, callId: string, reason: string): Promise<void> => {
      denied.push({ callId, reason });
      if (onDeny) await onDeny(call.name, call.args ?? {}, reason);
    };

    for (const call of calls) {
      const callId = call.id ?? generateToolCallId();
      const args = call.args ?? {};
      const tool = toolNode.tools?.find(({ name }) => name === call.name);
      const result = await veto.validateToolCall({
        id: callId,
        name: call.name,
        arguments: args,
        readCall: getSchemaReader(tool),
      });

      if (!result.allowed) {
        await deny(call, callId, result.validationResult?.reason ?? 'Policy violation');
        continue;
      }

      if (onAllow) await onAllow(call.name, args);
      const isOwn = result.finalArguments === args;
      allowed.push({ call: isOwn ? call : { ...call, args: result.finalArguments }, callId, result });
    }

    // While one call waited for an approval, the arguments of another may have changed.
    let late = allowed.filter(({ result }) => hasChangedLate(result));
    while (late.length > 0) {
      const refused = new Set(late);
      allowed = allowed.filter((item) => !refused.has(item));
      for (const { call, callId } of late) await deny(call, callId, denyLateChange(call.name, callId).reason);
      late = allowed.filter(({ result }) => hasChangedLate(result));
    }

    // LangGraph runs the app's callbacks before a tool. They can't change these copies.
    const approved = allowed.map(({ call }) => ({ ...call, args: copyArguments(call.args) ?? call.args }));
    if (denied.length === 0) return toolNode.invoke(withCalls(approved));

    // Build denial messages
    let ToolMessage: any;
    try {
      const mod = await loadOptionalModule<{ ToolMessage: new (body: Record<string, unknown>) => any }>(
        '@langchain/core/messages',
      );
      ToolMessage = mod.ToolMessage;
    } catch {
      ToolMessage = null;
    }

    const denialMessages = denied.map(d =>
      ToolMessage
        ? new ToolMessage({ content: `Tool call denied by Veto: ${d.reason}`, tool_call_id: d.callId })
        : { content: `Tool call denied by Veto: ${d.reason}`, tool_call_id: d.callId },
    );

    // If ALL calls denied, return denials only
    if (approved.length === 0) {
      return Array.isArray(state) ? denialMessages : { messages: denialMessages };
    }

    return addDenials(state, denialMessages, await toolNode.invoke(withCalls(approved)));
  };
}
