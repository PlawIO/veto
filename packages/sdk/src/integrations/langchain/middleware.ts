import { denyLateChange, hasChangedLate } from '../../core/interceptor.js';
import { copyTool, readArguments } from '../../core/tool-functions.js';
import { getSchemaReader } from '../../core/tool-schema.js';
import { ToolCallDeniedError, type Veto } from '../../core/veto.js';
import type { CallProgress } from '../../types/config.js';
import type { ToolCall } from '../../types/tool.js';
import { generateToolCallId } from '../../utils/id.js';
import { copyArguments, serializeArguments } from '../../utils/tool-arguments.js';

/**
 * Shape of a tool call as passed through LangChain's middleware system.
 * Matches the `ToolCallRequest.toolCall` object from `langchain`.
 */
interface LangChainToolCall {
  name: string;
  args: Record<string, unknown>;
  id?: string;
  type?: string;
}

type LangChainTool = Record<string, unknown> & { invoke: (...passed: unknown[]) => unknown };

/** The arguments to run the tool with, or the answer to a call that was denied. */
type CheckedCall = { args: Record<string, unknown> } | { denial: unknown };

export interface VetoLangChainMiddlewareOptions {
  /** Called when a tool call is allowed. */
  onAllow?: (toolName: string, args: Record<string, unknown>) => void | Promise<void>;
  /** Called when a tool call is denied. */
  onDeny?: (toolName: string, args: Record<string, unknown>, reason: string) => void | Promise<void>;
  /**
   * When true, denied tool calls throw `ToolCallDeniedError` instead of
   * returning a ToolMessage. Defaults to false (returns ToolMessage).
   */
  throwOnDeny?: boolean;
}

async function loadOptionalModule<T>(moduleName: string): Promise<T> {
  return await import(moduleName) as T;
}

function isLangChainTool(tool: unknown): tool is LangChainTool {
  const { lc_runnable: isRunnable, invoke } = (tool ?? {}) as Partial<LangChainTool>;
  return isRunnable === true && typeof invoke === 'function';
}

/**
 * Returns a copy of the tool that checks a call again when it isn't the one that Veto approved last.
 * Once the tool has run, a call with other arguments is a new one, and `check` gets no previous arguments.
 */
function checkEdits(
  tool: LangChainTool,
  approved: Record<string, unknown>,
  check: (args: Record<string, unknown>, previousArguments?: Record<string, unknown>) => Promise<CheckedCall>,
): LangChainTool {
  let previousArguments = copyArguments(approved) ?? approved;
  let text = serializeArguments(approved);
  let hasRun = false;
  return Object.assign(copyTool(tool), {
    invoke: async (...passed: unknown[]) => {
      const call = readArguments(tool, 'invoke', passed);
      let handedOn = passed;
      if (text === undefined || text !== serializeArguments(call.arguments)) {
        const checked = await check(call.arguments, hasRun ? undefined : previousArguments);
        if ('denial' in checked) return checked.denial;
        previousArguments = copyArguments(checked.args) ?? checked.args;
        text = serializeArguments(checked.args);
        handedOn = call.pass(checked.args);
      }
      hasRun = true;
      return tool.invoke(...handedOn);
    },
  });
}

/**
 * Create a LangChain v1 middleware `wrapToolCall` function that validates
 * every tool call through Veto before execution. When middleware after it
 * changes a call, such as a reviewer's edit in `humanInTheLoopMiddleware`,
 * Veto checks the call again.
 *
 * Compatible with `createAgent` from `langchain` (JS/TS). The returned
 * function matches the `wrapToolCall` middleware signature: it receives
 * a request and handler, validates the tool call, and either passes
 * through to the handler or returns a denied ToolMessage.
 *
 * @example
 * ```ts
 * import { createAgent } from 'langchain';
 * import { Veto } from 'veto-sdk';
 * import { createVetoLangChainMiddleware } from 'veto-sdk/integrations/langchain';
 *
 * const veto = await Veto.init();
 *
 * const agent = createAgent({
 *   model: 'openai:gpt-5.4',
 *   tools: [searchTool, emailTool],
 *   middleware: [createVetoLangChainMiddleware(veto)],
 * });
 * ```
 */
export function createVetoLangChainMiddleware(
  veto: Veto,
  options?: VetoLangChainMiddlewareOptions,
): { name: string; wrapToolCall: (request: any, handler: any) => Promise<any> } {
  const onAllow = options?.onAllow;
  const onDeny = options?.onDeny;
  const throwOnDeny = options?.throwOnDeny ?? false;

  const checkCall = async (call: ToolCall): Promise<CheckedCall> => {
    const { id: callId, name: toolName, arguments: args } = call;
    const result = await veto.validateToolCall(call);

    if (result.allowed && onAllow) await onAllow(toolName, args);
    const lateChange = result.allowed && hasChangedLate(result) ? denyLateChange(toolName, callId) : undefined;

    if (!result.allowed || lateChange) {
      const reason = lateChange?.reason ?? result.validationResult?.reason ?? 'Policy violation';

      if (onDeny) await onDeny(toolName, args, reason);

      if (throwOnDeny) {
        throw lateChange ?? new ToolCallDeniedError(
          toolName,
          callId,
          result.validationResult,
        );
      }

      // Return a ToolMessage-compatible object.
      // LangChain middleware expects this shape from wrapToolCall.
      let ToolMessage: any;
      try {
        const mod = await loadOptionalModule<{ ToolMessage: new (body: Record<string, unknown>) => any }>(
          '@langchain/core/messages',
        );
        ToolMessage = mod.ToolMessage;
      } catch {
        // If @langchain/core isn't available, return a plain object
        return { denial: { content: `Tool call denied by Veto: ${reason}`, tool_call_id: callId } };
      }

      return {
        denial: new ToolMessage({
          content: `Tool call denied by Veto: ${reason}`,
          tool_call_id: callId,
        }),
      };
    }

    // LangChain runs the app's callbacks before the tool. They can't change this copy.
    const checked = result.finalArguments ?? args;
    return { args: copyArguments(checked) ?? checked };
  };

  return {
    name: 'VetoGuardrail',

    wrapToolCall: async (
      request: { toolCall: LangChainToolCall; tool?: unknown },
      handler: (req: any) => Promise<any>
    ) => {
      const { toolCall, tool } = request;
      const id = toolCall.id ?? generateToolCallId();
      const readCall = getSchemaReader(tool);
      let progress: CallProgress | undefined;
      const check = (args: Record<string, unknown>, previousArguments?: Record<string, unknown>) => {
        const inner = previousArguments && { previousArguments, hasOnlyKnownValues: false, hasLostNames: false };
        if (!inner || !progress) progress = { wrappedCallId: generateToolCallId(), rateLimits: new Map() };
        return checkCall({ id, name: toolCall.name, arguments: args, readCall, inner, progress });
      };

      const checked = await check(toolCall.args ?? {});
      if ('denial' in checked) return checked.denial;
      return handler({
        ...request,
        toolCall: { ...toolCall, args: checked.args },
        ...(isLangChainTool(tool) ? { tool: checkEdits(tool, checked.args, check) } : {}),
      });
    },
  };
}
