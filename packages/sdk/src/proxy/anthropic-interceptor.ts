/**
 * SSE stream interceptor for Anthropic Messages API.
 *
 * Anthropic SSE differs from OpenAI: events carry an `event:` type line
 * followed by a `data:` JSON line. Tool calls arrive as content blocks
 * (content_block_start → content_block_delta → content_block_stop) and
 * the input JSON is streamed as partial fragments across deltas.
 *
 * @module proxy/anthropic-interceptor
 */

import { readToolArguments } from '../utils/tool-arguments.js';
import { readEventData } from './sse.js';

export interface AnthropicPendingToolUse {
  index: number;
  id: string;
  name: string;
  inputRaw: string;
  /** Some providers send the whole input at the start instead of in pieces */
  startInput?: unknown;
}

export interface AnthropicSSELineResult {
  line: string;
  eventType?: string;
  data?: Record<string, unknown> | null;
  hasToolUse?: boolean;
  toolUseStop?: boolean;
  messageStop?: boolean;
}

/**
 * Parse buffered SSE lines (an event: + data: pair) into a structured result.
 * Anthropic sends `event: <type>\ndata: <json>` pairs.
 */
export function parseAnthropicSSELines(lines: string[]): AnthropicSSELineResult {
  let eventType = lines.filter((line) => line.startsWith('event:')).at(-1)?.slice(6).trim();
  const dataStr = readEventData(lines);
  const raw = lines.join('\n');

  if (!dataStr) {
    return { line: raw, eventType };
  }

  let data: Record<string, unknown> | null = null;
  try {
    data = JSON.parse(dataStr) as Record<string, unknown>;
  } catch {
    return { line: raw, eventType };
  }

  // Clients go by the type in the data, and not every provider sends the event: line.
  if (typeof data['type'] === 'string') eventType = data['type'];

  let hasToolUse = false;
  let toolUseStop = false;
  const messageStop = eventType === 'message_stop';

  if (eventType === 'content_block_start') {
    const block = data['content_block'] as Record<string, unknown> | undefined;
    if (block && block['type'] === 'tool_use') {
      hasToolUse = true;
    }
  } else if (eventType === 'content_block_delta') {
    const delta = data['delta'] as Record<string, unknown> | undefined;
    if (delta && delta['type'] === 'input_json_delta') {
      hasToolUse = true;
    }
  } else if (eventType === 'content_block_stop') {
    toolUseStop = true;
  }

  return { line: raw, eventType, data, hasToolUse, toolUseStop, messageStop };
}

/**
 * Merge tool use data from Anthropic SSE events into the pending map.
 *
 * - content_block_start with type=tool_use: create a new pending entry
 * - content_block_delta with type=input_json_delta: append partial_json
 * - content_block_stop: no-op (signals block completion)
 */
export function mergeAnthropicToolUseDelta(
  pending: Map<number, AnthropicPendingToolUse>,
  data: Record<string, unknown>,
  eventType: string,
): void {
  const index = typeof data['index'] === 'number' ? data['index'] : 0;

  if (eventType === 'content_block_start') {
    const block = data['content_block'] as Record<string, unknown> | undefined;
    if (!block || block['type'] !== 'tool_use') return;
    // Not every provider numbers its blocks, so a call must not replace an earlier one.
    pending.set(pending.has(index) ? Math.max(...pending.keys()) + 1 : index, {
      index,
      id: typeof block['id'] === 'string' ? block['id'] : '',
      name: typeof block['name'] === 'string' ? block['name'] : '',
      inputRaw: '',
      ...(block['input'] ? { startInput: block['input'] } : {}),
    });
  } else if (eventType === 'content_block_delta') {
    const delta = data['delta'] as Record<string, unknown> | undefined;
    if (!delta || delta['type'] !== 'input_json_delta') return;
    const existing = [...pending.values()].filter((call) => call.index === index).at(-1);
    if (existing && typeof delta['partial_json'] === 'string') {
      existing.inputRaw += delta['partial_json'] as string;
    }
  }
  // content_block_stop: nothing to accumulate
}

/**
 * Parse the accumulated input JSON into an arguments object.
 * Text that can't be read comes back as it is, and `veto.guard()` refuses it.
 */
export function finalizeAnthropicToolUse(tc: AnthropicPendingToolUse): {
  name: string;
  id: string;
  arguments: Record<string, unknown>;
} {
  return {
    name: tc.name,
    id: tc.id,
    arguments: readToolArguments(tc.inputRaw || tc.startInput),
  };
}

/**
 * Synthesize Anthropic SSE events that replace a tool_use block with a
 * text block containing the block reason, followed by message_stop.
 *
 * @param index - Where the block goes, after the blocks the client already has
 */
export function synthAnthropicBlockedEvent(reason: string, index = 0): string {
  const blockStart = {
    type: 'content_block_start',
    index,
    content_block: { type: 'text', text: '' },
  };
  const blockDelta = {
    type: 'content_block_delta',
    index,
    delta: { type: 'text_delta', text: `[BLOCKED by veto] ${reason}` },
  };
  const blockStop = {
    type: 'content_block_stop',
    index,
  };
  const messageDelta = {
    type: 'message_delta',
    delta: { stop_reason: 'end_turn', stop_sequence: null },
    usage: { output_tokens: 0 },
  };

  return [
    `event: content_block_start\ndata: ${JSON.stringify(blockStart)}`,
    `event: content_block_delta\ndata: ${JSON.stringify(blockDelta)}`,
    `event: content_block_stop\ndata: ${JSON.stringify(blockStop)}`,
    `event: message_delta\ndata: ${JSON.stringify(messageDelta)}`,
    `event: message_stop\ndata: ${JSON.stringify({ type: 'message_stop' })}`,
  ]
    .map((s) => s + '\n\n')
    .join('');
}
