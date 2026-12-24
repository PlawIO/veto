import { denyLateChange, hasChangedLate } from '../../core/interceptor.js';
import { ToolCallDeniedError, type Veto } from '../../core/veto.js';
import { generateToolCallId } from '../../utils/id.js';
import { copyArguments } from '../../utils/tool-arguments.js';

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

/**
 * Create a LangChain v1 middleware `wrapToolCall` function that validates
 * every tool call through Veto before execution.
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

  return {
    name: 'VetoGuardrail',

    wrapToolCall: async (request: { toolCall: LangChainToolCall }, handler: (req: any) => Promise<any>) => {
      const tc = request.toolCall;
      const toolName = tc.name;
      const args = tc.args ?? {};
      const callId = tc.id ?? generateToolCallId();

      const result = await veto.validateToolCall({
        id: callId,
        name: toolName,
        arguments: args,
      });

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
          return { content: `Tool call denied by Veto: ${reason}`, tool_call_id: callId };
        }

        return new ToolMessage({
          content: `Tool call denied by Veto: ${reason}`,
          tool_call_id: callId,
        });
      }

      // LangChain runs the app's callbacks before the tool. They can't change this copy.
      const checked = result.finalArguments ?? args;
      return handler({ ...request, toolCall: { ...tc, args: copyArguments(checked) ?? checked } });
    },
  };
}
