/**
 * SSE stream interceptor for OpenAI chat completions.
 *
 * Buffers streaming chunks, assembles tool call arguments, validates
 * the assembled tool call against Veto policies, then either flushes
 * the buffer or sends a synthetic error event.
 *
 * @module proxy/interceptor
 */

import { readToolArguments } from '../utils/tool-arguments.js';

/**
 * A partially assembled tool call from SSE deltas.
 */
export interface PendingToolCall {
  index: number;
  id: string;
  name: string;
  argumentsRaw: string;
  /** Custom tools take plain text instead of JSON */
  isCustom?: boolean;
}

/** The parts of a message, or of a streamed delta, that can hold tool calls. */
export interface OpenAIMessage {
  tool_calls?: unknown;
  function_call?: unknown;
}

/** A tool call in a message, or the piece of one in a streamed delta. */
interface OpenAIToolCall {
  index: number;
  id: unknown;
  name: unknown;
  input: unknown;
  isCustom: boolean;
}

/**
 * Result of processing one SSE line.
 */
export interface SSELineResult {
  /** Raw line to forward (for passthrough mode) */
  line: string;
  /** Parsed JSON data if this is a data line */
  data?: Record<string, unknown> | null;
  /** True if this line is `data: [DONE]` */
  done?: boolean;
  /** True if this line contains a tool_calls delta */
  hasToolCalls?: boolean;
  /** True if finish_reason === "tool_calls" */
  finishReasonToolCalls?: boolean;
}

/** Lists a message's tool calls, including custom tools and the older `function_call` format. */
export function listToolCalls(message: OpenAIMessage | null | undefined): OpenAIToolCall[] {
  const calls = Array.isArray(message?.tool_calls) ? message.tool_calls : [];
  const olderCall = message?.function_call ? [{ index: -1, function: message.function_call }] : [];

  return [...calls, ...olderCall].map((call: Record<string, unknown> | null) => {
    const custom = call?.['custom'] as Record<string, unknown> | undefined;
    const fn = call?.['function'] as Record<string, unknown> | undefined;
    return {
      index: typeof call?.['index'] === 'number' ? call['index'] : 0,
      id: call?.['id'],
      name: (custom ?? fn)?.['name'],
      input: custom ? custom['input'] : fn?.['arguments'],
      isCustom: custom !== undefined,
    };
  });
}

/** Parse a single SSE line. Returns only the line for comments and anything that isn't JSON. */
export function parseSSELine(line: string): SSELineResult {
  if (!line.startsWith('data:')) return { line };

  const jsonStr = line.slice(5).trim();
  if (jsonStr === '[DONE]') return { line, done: true };

  let data: Record<string, unknown>;
  try {
    data = JSON.parse(jsonStr) as Record<string, unknown>;
  } catch {
    return { line };
  }

  const choices = Array.isArray(data['choices']) ? data['choices'] : [];
  let hasToolCalls = false;
  let finishReasonToolCalls = false;

  for (const choice of choices) {
    if (typeof choice !== 'object' || choice === null) continue;
    const c = choice as Record<string, unknown>;
    if (c['finish_reason'] === 'tool_calls') finishReasonToolCalls = true;
    if (listToolCalls(c['delta'] as OpenAIMessage | undefined).length > 0) hasToolCalls = true;
  }

  return { line, data, hasToolCalls, finishReasonToolCalls };
}

/**
 * Merge tool call deltas from one SSE chunk into the pending map.
 * OpenAI streams arguments across multiple chunks.
 */
export function mergeToolCallDeltas(
  pending: Map<number, PendingToolCall>,
  data: Record<string, unknown>,
): void {
  const choices = Array.isArray(data['choices']) ? data['choices'] : [];
  for (const choice of choices) {
    if (typeof choice !== 'object' || choice === null) continue;
    const { delta } = choice as { delta?: OpenAIMessage };

    for (const { index, id, name, input, isCustom } of listToolCalls(delta)) {
      const call = pending.get(index) ?? { index, id: '', name: '', argumentsRaw: '', isCustom };
      pending.set(index, call);
      if (typeof id === 'string' && !call.id) call.id = id;
      if (typeof name === 'string' && !call.name) call.name = name;
      if (typeof input === 'string') {
        call.argumentsRaw += input;
      } else if (input) {
        call.argumentsRaw += JSON.stringify(input);
      }
    }
  }
}

/**
 * Parse assembled argument strings into objects.
 * Text that can't be read comes back as it is, and `veto.guard()` refuses it.
 */
export function finalizeToolCall(tc: PendingToolCall): {
  name: string;
  id: string;
  arguments: Record<string, unknown>;
} {
  return {
    name: tc.name,
    id: tc.id,
    arguments: tc.isCustom ? { input: tc.argumentsRaw } : readToolArguments(tc.argumentsRaw),
  };
}

/**
 * Synthesize a blocked response as a valid SSE event.
 * Sends a finish_reason: "stop" chunk with an error message in the content.
 */
export function synthBlockedEvent(reason: string, requestId?: string): string {
  const chunk = {
    id: requestId ?? 'veto-blocked',
    object: 'chat.completion.chunk',
    choices: [
      {
        index: 0,
        delta: { role: 'assistant', content: `[BLOCKED by veto] ${reason}` },
        finish_reason: 'stop',
      },
    ],
  };
  return `data: ${JSON.stringify(chunk)}\n\ndata: [DONE]\n\n`;
}
