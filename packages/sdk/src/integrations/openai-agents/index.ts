import type { Veto } from '../../core/veto.js';
import { readToolArguments } from '../../utils/tool-arguments.js';
import {
  guardRuntimeToolCall,
  type RuntimeGuardDecision,
  type RuntimeGuardOptions,
} from '../shared.js';

export interface GuardrailFunctionOutput {
  tripwireTriggered: boolean;
  outputInfo?: {
    reason?: string;
    matched_rules?: string[];
  };
}

export interface InputGuardrail<TContext = unknown, TAgent = unknown, TResponseInputItem = unknown> {
  name: string;
  guardrailFunction: (
    ctx: TContext,
    agent: TAgent,
    input: string | TResponseInputItem[],
  ) => Promise<GuardrailFunctionOutput>;
  execute: (args: {
    context: TContext;
    agent: TAgent;
    input: string | TResponseInputItem[];
  }) => Promise<GuardrailFunctionOutput>;
}

export interface OutputGuardrail<TContext = unknown, TAgent = unknown, TOutput = unknown> {
  name: string;
  guardrailFunction: (
    ctx: TContext,
    agent: TAgent,
    output: TOutput,
  ) => Promise<GuardrailFunctionOutput>;
  execute: (args: {
    context: TContext;
    agent: TAgent;
    /** What the OpenAI Agents SDK for JavaScript calls the output. */
    agentOutput?: TOutput;
    output?: TOutput;
  }) => Promise<GuardrailFunctionOutput>;
}

export interface ToolGuardrailContext {
  tool_name?: string;
  toolName?: string;
  tool_arguments?: string;
  toolArguments?: string;
}

export interface ToolInputGuardrailData {
  context: ToolGuardrailContext;
}

export interface ToolOutputGuardrailData extends ToolInputGuardrailData {
  output: unknown;
}

export type ToolGuardrailBehavior =
  | { type: 'allow' }
  | { type: 'reject_content'; message: string };

export interface ToolGuardrailFunctionOutput {
  behavior: ToolGuardrailBehavior;
}

/** What the OpenAI Agents SDK for JavaScript passes to a tool guardrail. */
export interface OpenAIAgentsToolCallData {
  toolCall: { name: string; arguments: string };
}

export interface OpenAIAgentsToolOutputData extends OpenAIAgentsToolCallData {
  output: unknown;
}

/** What the OpenAI Agents SDK for JavaScript expects back. */
export interface OpenAIAgentsToolGuardrailOutput {
  behavior: { type: 'allow' } | { type: 'rejectContent'; message: string };
}

export interface ToolInputGuardrail {
  type: 'tool_input';
  name: string;
  /** The function the OpenAI Agents SDK for JavaScript calls. */
  run: (data: OpenAIAgentsToolCallData) => Promise<OpenAIAgentsToolGuardrailOutput>;
  guardrailFunction: (data: ToolInputGuardrailData) => Promise<ToolGuardrailFunctionOutput>;
  execute: (data: ToolInputGuardrailData) => Promise<ToolGuardrailFunctionOutput>;
}

export interface ToolOutputGuardrail {
  type: 'tool_output';
  name: string;
  /** The function the OpenAI Agents SDK for JavaScript calls. */
  run: (data: OpenAIAgentsToolOutputData) => Promise<OpenAIAgentsToolGuardrailOutput>;
  guardrailFunction: (data: ToolOutputGuardrailData) => Promise<ToolGuardrailFunctionOutput>;
  execute: (data: ToolOutputGuardrailData) => Promise<ToolGuardrailFunctionOutput>;
}

function allowToolGuardrail(): ToolGuardrailFunctionOutput {
  return {
    behavior: { type: 'allow' },
  };
}

function rejectToolGuardrail(reason: string): ToolGuardrailFunctionOutput {
  return {
    behavior: { type: 'reject_content', message: reason },
  };
}

function toOpenAIAgentsOutput({ behavior }: ToolGuardrailFunctionOutput): OpenAIAgentsToolGuardrailOutput {
  return {
    behavior: behavior.type === 'allow' ? behavior : { type: 'rejectContent', message: behavior.message },
  };
}

interface OpenAIAgentsToolCall {
  toolName: string;
  args: Record<string, unknown>;
}

function readToolCall(input: OpenAIAgentsToolGuardInput): OpenAIAgentsToolCall {
  const { toolCall } = input as Partial<OpenAIAgentsToolCallData>;
  const context = 'context' in input ? input.context : input as ToolGuardrailContext;
  const toolName = toolCall?.name ?? context?.tool_name ?? context?.toolName;
  if (typeof toolName !== 'string' || toolName.length === 0) {
    throw new Error(
      'Veto can\'t tell which tool this call is for, so it can\'t check it. '
      + 'Pass what the OpenAI Agents SDK gives your guardrail, or { toolName, toolArguments }.'
    );
  }

  return {
    toolName,
    args: readToolArguments(toolCall?.arguments ?? context?.tool_arguments ?? context?.toolArguments),
  };
}

/**
 * Create an OpenAI Agents-compatible input guardrail backed by `veto.guard()`.
 *
 * The returned object is intentionally plain (`name` + `guardrailFunction`) with
 * an `execute` alias, so it can be adapted to TypeScript ports of the
 * OpenAI Agents protocol.
 */
export function createVetoInputGuardrail<
  TContext = unknown,
  TAgent = unknown,
  TResponseInputItem = unknown,
>(
  veto: Veto,
  name?: string,
): InputGuardrail<TContext, TAgent, TResponseInputItem> {
  const guardrailFunction: InputGuardrail<TContext, TAgent, TResponseInputItem>['guardrailFunction'] =
    async (_ctx, _agent, input) => {
      const result = await veto.guard('agent_input', { input });
      if (result.decision !== 'allow' && result.shadow !== true) {
        return {
          tripwireTriggered: true,
          outputInfo: {
            reason: result.reason,
          },
        };
      }

      return {
        tripwireTriggered: false,
      };
    };

  return {
    name: name ?? 'VetoInputGuardrail',
    guardrailFunction,
    execute: async ({ context, agent, input }) => guardrailFunction(context, agent, input),
  };
}

/**
 * Create an OpenAI Agents-compatible output guardrail backed by `veto.validateOutput()`.
 *
 * An output guardrail can stop an answer but can't change it, so an answer that a
 * rule would redact is stopped too.
 */
export function createVetoOutputGuardrail<
  TContext = unknown,
  TAgent = unknown,
  TOutput = unknown,
>(
  veto: Veto,
  name?: string,
): OutputGuardrail<TContext, TAgent, TOutput> {
  const guardrailFunction: OutputGuardrail<TContext, TAgent, TOutput>['guardrailFunction'] =
    async (_ctx, _agent, output) => {
      const result = veto.validateOutput('agent_output', output);
      if (result.decision === 'block' || result.redactions > 0) {
        return {
          tripwireTriggered: true,
          outputInfo: {
            reason: result.reason ?? 'The answer contains text that a rule redacts.',
            matched_rules: result.matchedRuleIds,
          },
        };
      }

      return {
        tripwireTriggered: false,
      };
    };

  return {
    name: name ?? 'VetoOutputGuardrail',
    guardrailFunction,
    execute: async ({ context, agent, agentOutput, output }) => (
      guardrailFunction(context, agent, (agentOutput ?? output) as TOutput)
    ),
  };
}

/**
 * Create OpenAI Agents-compatible tool input/output guardrails backed by Veto.
 *
 * @example
 * ```ts
 * const [inputGuardrail, outputGuardrail] = createVetoToolGuardrails(veto);
 *
 * const transfer = tool({
 *   name: 'transfer_funds',
 *   description: 'Send money',
 *   parameters: z.object({ amount: z.number() }),
 *   execute: sendMoney,
 *   inputGuardrails: [inputGuardrail],
 *   outputGuardrails: [outputGuardrail],
 * });
 * ```
 */
export function createVetoToolGuardrails(
  veto: Veto,
  name?: string,
): [ToolInputGuardrail, ToolOutputGuardrail] {
  const inputName = name ? `${name}Input` : 'VetoToolInputGuardrail';
  const outputName = name ? `${name}Output` : 'VetoToolOutputGuardrail';

  const checkInput = async (data: OpenAIAgentsToolGuardInput): Promise<ToolGuardrailFunctionOutput> => {
    const { toolName, args } = readToolCall(data);
    const result = await veto.guard(toolName, args);

    if (result.decision !== 'allow' && result.shadow !== true) {
      return rejectToolGuardrail(result.reason ?? 'Policy violation');
    }

    return allowToolGuardrail();
  };

  const checkOutput = async (
    data: ToolOutputGuardrailData | OpenAIAgentsToolOutputData,
  ): Promise<ToolGuardrailFunctionOutput> => {
    const { toolName } = readToolCall(data);
    const result = veto.validateOutput(toolName, data.output);

    if (result.decision === 'block') {
      return rejectToolGuardrail(result.reason ?? 'Policy violation');
    }

    // A guardrail can't edit an output, but the message of a rejection replaces it.
    if (result.redactions > 0) {
      return rejectToolGuardrail(
        typeof result.output === 'string' ? result.output : JSON.stringify(result.output)
      );
    }

    return allowToolGuardrail();
  };

  return [
    {
      type: 'tool_input',
      name: inputName,
      run: async (data) => toOpenAIAgentsOutput(await checkInput(data)),
      guardrailFunction: checkInput,
      execute: checkInput,
    },
    {
      type: 'tool_output',
      name: outputName,
      run: async (data) => toOpenAIAgentsOutput(await checkOutput(data)),
      guardrailFunction: checkOutput,
      execute: checkOutput,
    },
  ];
}

export type OpenAIAgentsToolGuardInput =
  | ToolGuardrailContext
  | ToolInputGuardrailData
  | OpenAIAgentsToolCallData;
export type { RuntimeGuardDecision, RuntimeGuardOptions } from '../shared.js';

export async function guardOpenAIAgentsToolCall(
  veto: Veto,
  input: OpenAIAgentsToolGuardInput,
  options?: RuntimeGuardOptions,
): Promise<RuntimeGuardDecision> {
  const { toolName, args } = readToolCall(input);
  return await guardRuntimeToolCall(veto, {
    name: toolName,
    arguments: args,
  }, options);
}
