/**
 * Main Veto guardrail class.
 *
 * This is the primary entry point for using Veto. It automatically loads
 * configuration and rules from the veto/ directory and validates tool calls.
 *
 * @module core/veto
 */

import type {
  ToolDefinition,
  ToolCall,
} from '../types/tool.js';
import type {
  DecisionExportFormat,
  Validator,
  NamedValidator,
  ValidationContext,
  ValidationResult,
  LogLevel,
  StreamLogMode,
  ToolCallHistoryEntry,
} from '../types/config.js';
import {
  createLogger,
  isDecisionStreamLogger,
  type DecisionStreamEvent,
  type Logger,
} from '../utils/logger.js';
import { generateId, generateToolCallId } from '../utils/id.js';
import { serializeArguments } from '../utils/tool-arguments.js';
import { ValidationEngine } from './validator.js';
import { HistoryTracker, type HistoryStats } from './history.js';
import { countsForSequence, isOtherCall, SequenceMemory, type SequenceKind } from './sequence-memory.js';
import { BudgetTracker, BudgetExceededError, describeBudgetProblem, type BudgetStatus } from './budget.js';
import {
  denyLateChange,
  Interceptor,
  ToolCallDeniedError,
  type InterceptionResult,
  type DenialDetails,
} from './interceptor.js';
import type { EconomicContext, EconomicDenialDetails, EconomicPolicyConfig, BudgetScope, EconomicBudgetStatus } from '../economic/types.js';
import { EconomicEvaluator, type EconomicEvaluationResult } from '../economic/evaluator.js';
import { LocalBudgetEngine } from '../economic/budget-engine.js';
import type { MCPTool, MCPServerClient, MCPToolResult } from '../providers/types.js';
import type {
  Rule,
  RuleSeverity,
  OutputRule,
  RuleSequenceConstraint,
  FeedProvider,
  ToolCallContext,
  ToolCallHistorySummary,
  ValidationAPIResponse,
} from '../rules/types.js';
import { compile, evaluate } from '../compiler/index.js';
import type { ASTNode } from '../compiler/index.js';
import { evaluateConditionCollections } from '../rules/condition-evaluator.js';
import {
  describeLoadError,
  describeMatch,
  findLocalRuleProblems,
  keepUsableRules,
  readsArgumentNames,
  reportLoadError,
} from '../rules/rule-problems.js';
import { isEmptyApiKey } from './api-key.js';
import {
  describeCallProblem,
  ToolNames,
  wrapToolFunctions,
  type ApprovedCall,
  type NamedTool,
} from './tool-functions.js';
import { evaluateRateLimits } from '../rate-limiting/evaluator.js';
import type { KernelConfig, KernelToolCall } from '../kernel/types.js';
import type { KernelClient as KernelClientType } from '../kernel/client.js';
import type { CustomConfig, CustomToolCall, CustomResponse } from '../custom/types.js';
import type { CustomClient as CustomClientType } from '../custom/client.js';
import type {
  VetoCloudConfig,
  ApprovalData,
  ApprovalPollOptions,
  CloudPoliciesResponse,
  CloudToolRegistration,
} from '../cloud/types.js';
import { VetoCloudClient, ApprovalTimeoutError } from '../cloud/client.js';
import { PolicyCache } from '../cloud/policy-cache.js';
import { validateDeterministic } from '../deterministic/validator.js';
import type { LocalValidationResult } from '../deterministic/types.js';
import { createBlockedOutput, OutputValidator, type OutputValidationResult } from './output-validator.js';
import { SemanticOutputValidator } from './semantic-output-validator.js';
import { NvidiaGlinerPiiClient, NvidiaGlinerPiiError } from '../pii/nvidia-gliner-pii.js';
import type {
  VetoBrowserOptions as SharedVetoBrowserOptions,
  VetoFromCloudOptions as SharedVetoFromCloudOptions,
} from '../browser/types.js';
import {
  EventWebhookEmitter,
  resolveEventWebhookConfig,
  type VetoWebhookEvent,
  type VetoWebhookEventType,
} from './events.js';
import { tryLoadOtel, type VetoTracer } from '../observability/otel.js';
import {
  verifyAgentJWT,
  type AgentIdentity,
  type IdentityPolicyConfig,
  type TrustBundle,
} from '../identity/spiffe.js';
import type { ReceiptSummary } from 'veto-receipt-protocol';

/**
 * Veto operating mode.
 * - "strict": Block tool calls when validation fails
 * - "log": Only log validation failures, allow tool calls to proceed
 * - "shadow": Compute real decisions but never block execution
 */
export type VetoMode = 'strict' | 'log' | 'shadow';

/**
 * Validation mode - how tool calls are validated.
 * - "local": Evaluate YAML rules locally with deterministic checks (default)
 * - "api": Use external HTTP API for validation
 * - "kernel": Use local kernel model via Ollama
 * - "custom": Use custom LLM provider (OpenAI, Anthropic, Gemini, OpenRouter)
 * - "cloud": Use Veto Cloud API with approval workflow support
 */
export type ValidationMode = 'local' | 'api' | 'kernel' | 'custom' | 'cloud';

const VALIDATION_MODES: readonly ValidationMode[] = ['local', 'api', 'kernel', 'custom', 'cloud'];

type StartupMode = 'local' | 'cloud' | 'self-hosted' | 'api' | 'kernel' | 'custom';

/**
 * Wrapped handler function type.
 */
export type WrappedHandler = (args: Record<string, unknown>) => Promise<unknown>;

/**
 * Result of wrapping tools with Veto.
 */
export interface WrappedTools {
  /** Tool definitions (schemas) to pass to AI models */
  definitions: ToolDefinition[];
  /** Wrapped handler functions keyed by tool name */
  implementations: Record<string, WrappedHandler>;
}

/**
 * Optional per-call context for standalone guard checks.
 */
export interface GuardContext {
  sessionId?: string;
  agentId?: string;
  userId?: string;
  role?: string;
  custom?: Record<string, unknown>;
  market?: Record<string, unknown>;
  budget?: Record<string, unknown>;
  portfolio?: Record<string, unknown>;
  /** Economic context from a protocol connector (x402, MPP, AP2) */
  economic?: EconomicContext;
}

/**
 * Standalone validation result returned by `guard()`.
 */
export interface GuardResult {
  decision: 'allow' | 'deny' | 'require_approval';
  reason?: string;
  ruleId?: string;
  severity?: RuleSeverity;
  approvalId?: string;
  shadow?: boolean;
  shadowDecision?: string;
  /** Structured economic denial details (present when economic policy denies) */
  economicDenial?: EconomicDenialDetails;
  /** Compact canonical decision receipt summary returned by Veto Cloud. */
  receipt?: ReceiptSummary;
}

export interface VetoRuntimeInfo {
  configDir: string;
  mode: VetoMode;
  validationMode: ValidationMode;
  startupMode: StartupMode;
  cloudReady: boolean;
  /** Why the rules can't be used. Undefined when they loaded. */
  rulesLoadError?: string;
}

const RULE_VALIDATOR = 'veto-rule-validator';

const RESERVED_LOCAL_CONTEXT_KEYS = new Set(['market', 'budget', 'portfolio']);

/**
 * Parsed veto.config.yaml structure.
 */
export interface VetoPiiConfig {
  enabled?: boolean;
  provider?: 'nvidia-gliner-pii';
  apiKey?: string;
  baseUrl?: string;
  model?: string;
  threshold?: number;
  labels?: string[];
  timeout?: number;
  maxTextChars?: number;
  maxFields?: number;
}

interface VetoConfigFile {
  version?: string;
  mode?: VetoMode;
  validation?: {
    mode?: ValidationMode;
  };
  api?: {
    baseUrl?: string;
    endpoint?: string;
    timeout?: number;
    retries?: number;
    retryDelay?: number;
  };
  kernel?: {
    baseUrl?: string;
    model?: string;
    temperature?: number;
    maxTokens?: number;
    timeout?: number;
    tokenVaultEnvVars?: string[];
  };
  custom?: {
    provider?: 'gemini' | 'openrouter' | 'openai' | 'anthropic';
    model?: string;
    apiKey?: string;
    temperature?: number;
    maxTokens?: number;
    timeout?: number;
    baseUrl?: string;
    tokenVaultEnvVars?: string[];
  };
  pii?: VetoPiiConfig;
  cloud?: {
    apiKey?: string;
    baseUrl?: string;
    timeout?: number;
    retries?: number;
    retryDelay?: number;
  };
  approval?: {
    pollInterval?: number;
    timeout?: number;
    callbackUrl?: string;
    timeoutBehavior?: 'block' | 'allow';
    /** Forward custom context to the approval webhook. Defaults to false to avoid leaking sensitive data. */
    includeCustomContext?: boolean;
    responseSchema?: {
      decisionField?: string;
      reasonField?: string;
    };
  };
  logging?: {
    level?: LogLevel;
    streamMode?: StreamLogMode;
  };
  rules?: {
    directory?: string;
    recursive?: boolean;
  };
  budget?: {
    max?: number;
    currency?: string;
    window?: 'session';
  };
  costs?: Record<string, number | string>;
  events?: {
    webhook?: {
      url?: string;
      on?: VetoWebhookEventType[];
      min_severity?: RuleSeverity;
      format?: 'slack' | 'pagerduty' | 'generic' | 'cef';
    };
  };
  policy?: {
    identity?: IdentityPolicyConfig;
  };
  identity?: IdentityPolicyConfig;
  /** Economic authorization policy (x402, MPP, AP2 support) */
  economic?: EconomicPolicyConfig;
  /** Tamper-evident append-only audit log configuration */
  audit?: {
    /** Enable the audit log. Defaults to false. */
    enabled?: boolean;
    /** Path for the audit log file. Defaults to .veto/audit.log */
    path?: string;
  };
}

/**
 * Internal state for loaded rules.
 */
interface LoadedRulesState {
  allRules: Rule[];
  allOutputRules: OutputRule[];
  rulesByTool: Map<string, Rule[]>;
  outputRulesByTool: Map<string, OutputRule[]>;
  globalRules: Rule[];
  globalOutputRules: OutputRule[];
  /** One sentence for each rule, file or folder that can't be used. */
  problems: string[];
  /** The same for files that only hold rules for calls. No problem when Veto Cloud holds those. */
  inputProblems: string[];
  /** The same for rules that only Veto's own engine can't apply. */
  localProblems: string[];
  /** Says why there was no rule file to read. A problem unless a server holds the rules. */
  noRuleFiles?: string;
}

interface LoadedLocalRules {
  state: LoadedRulesState;
  sourceFiles: string[];
}

interface LocalRulesSource {
  dir: string;
  recursive: boolean;
  sourceFiles: string[];
  /** Settings in veto.config.yaml that look like rules but aren't read. */
  configProblems: string[];
}

interface LocalApprovalConfig {
  callbackUrl?: string;
  timeoutMs: number;
  timeoutBehavior: 'block' | 'allow';
  includeCustomContext: boolean;
  responseSchema: {
    decisionField: string;
    reasonField: string;
  };
}

type NodePathModule = Pick<typeof import('node:path'), 'join' | 'resolve'>;
type RuleFilesModule = Pick<
  typeof import('../rules/rule-files.js'),
  'findConfigProblems' | 'loadRuleFiles' | 'readConfigFile'
>;

class LocalApprovalTimeoutError extends Error {
  constructor(timeoutMs: number) {
    super(`Approval callback timed out after ${timeoutMs}ms`);
    this.name = 'LocalApprovalTimeoutError';
  }
}

/**
 * Options for creating a Veto instance.
 */
export interface VetoOptions {
  /**
   * Path to the veto directory containing config and rules.
   * Defaults to './veto' relative to current working directory.
   */
  configDir?: string;

  /**
   * Override the operating mode.
   * - "strict": Block tool calls when validation fails
   * - "log": Only log validation failures, allow tool calls to proceed
   */
  mode?: VetoMode;

  /**
   * Override log level.
   * Can also be set via VETO_LOG_LEVEL environment variable.
   */
  logLevel?: LogLevel;

  /**
   * Decision stream formatting mode when logLevel is set to "stream".
   * Can also be configured with VETO_LOG=stream:verbose.
   */
  streamMode?: StreamLogMode;

  /**
   * Session ID for tracking.
   * Can also be set via VETO_SESSION_ID environment variable.
   */
  sessionId?: string;

  /**
   * Agent ID for tracking.
   * Can also be set via VETO_AGENT_ID environment variable.
   */
  agentId?: string;

  /**
   * User ID for tracking.
   * Can also be set via VETO_USER_ID environment variable.
   */
  userId?: string;

  /**
   * Role for tracking.
   * Can also be set via VETO_ROLE environment variable.
   */
  role?: string;

  policy?: {
    identity?: IdentityPolicyConfig;
  };

  identity?: IdentityPolicyConfig;

  /**
   * Additional validators to run alongside rule-based validation.
   */
  validators?: (Validator | NamedValidator)[];

  /**
   * Custom context available to output validation lift clauses.
   */
  customContext?: Record<string, unknown>;

  /**
   * Pre-fetched feed snapshots for dynamic feed/pipeline-backed conditions.
   * The SDK never fetches these during validation; callers own refresh.
   */
  feedProvider?: FeedProvider;

  /**
   * API key for cloud mode.
   * When set, Veto auto-detects cloud mode.
   */
  apiKey?: string;

  /**
   * Cloud endpoint override.
   * When set, Veto auto-detects self-hosted cloud mode.
   */
  endpoint?: string;

  /**
   * Injected kernel client for testing or custom configurations.
   */
  kernelClient?: KernelClientType;

  /**
   * Injected cloud client for testing or custom configurations.
   */
  cloudClient?: VetoCloudClient;

  /**
   * Hook called when a tool call requires human approval.
   * Use this to display approval UI to the user.
   * The SDK blocks until the approval is resolved on the server.
   */
  onApprovalRequired?: (
    context: ValidationContext,
    approvalId: string
  ) => void | Promise<void>;

  /** Callback fired after every guard() invocation. Enables UI logging, audit trails, analytics. */
  onDecisionMade?: (result: GuardResult & { toolName: string }) => void;

  /**
   * OpenTelemetry integration options.
   * Requires @opentelemetry/api as an optional peer dependency.
   * When @opentelemetry/api is not installed, all spans are no-ops.
   */
  telemetry?: {
    /** Set to false to disable OTEL instrumentation entirely. Defaults to true (auto-detect). */
    enabled?: boolean;
    /** Service name reported to the tracer. Defaults to 'veto-sdk'. */
    serviceName?: string;
  };

  /**
   * Tamper-evident append-only audit log. Each decision is hashed and chained.
   * Verify with `veto audit verify`.
   */
  audit?: {
    /** Enable the audit log. Defaults to false. */
    enabled?: boolean;
    /** Path for the audit log file. Defaults to .veto/audit.log */
    path?: string;
  };

  pii?: VetoPiiConfig;

  /** @internal Pre-resolved tracer injected by init() after async OTEL load. */
  _otelTracer?: VetoTracer | null;
}

export type VetoBrowserOptions = SharedVetoBrowserOptions<VetoCloudClient> & {
  budget?: VetoConfigFile['budget'];
  costs?: VetoConfigFile['costs'];
  economic?: EconomicPolicyConfig;
  approval?: VetoConfigFile['approval'];
  events?: VetoConfigFile['events'];
  policy?: {
    identity?: IdentityPolicyConfig;
  };
  identity?: IdentityPolicyConfig;
};

export interface VetoLocalBundle {
  rules?: Rule[];
  outputRules?: OutputRule[];
  output_rules?: OutputRule[];
  economic?: EconomicPolicyConfig;
}

export type VetoLocalOptions = Omit<VetoBrowserOptions, 'rules' | 'outputRules'> & {
  bundle?: VetoLocalBundle;
  rules?: Rule[];
  outputRules?: OutputRule[];
};

export type VetoCloudInitOptions = SharedVetoFromCloudOptions;

/**
 * Veto - A guardrail system for AI agent tool calls.
 *
 * Veto automatically loads configuration from the veto/ directory and
 * validates tool calls against defined rules via an external API.
 *
 * @example
 * ```typescript
 * import { Veto } from 'veto-sdk';
 *
 * // Initialize Veto (loads config from ./veto automatically)
 * const veto = await Veto.init();
 *
 * // Wrap your tools
 * const wrappedTools = veto.wrapTools(myTools);
 *
 * // Pass to AI provider, then validate calls
 * const result = await veto.validateToolCall(toolCall);
 * ```
 */
export class Veto {
  private static readonly DEFAULT_CLOUD_BASE_URL = 'https://api.veto.so';

  private readonly logger: Logger;
  private readonly validationEngine: ValidationEngine;
  private readonly historyTracker: HistoryTracker;
  private readonly budgetTracker: BudgetTracker | null;
  private readonly budgetProblem?: string;
  private readonly economicEvaluator: EconomicEvaluator | null;
  private readonly economicBudgetEngine: LocalBudgetEngine | null;
  private readonly interceptor: Interceptor;
  private readonly outputValidator: OutputValidator;
  private readonly semanticOutputValidator: SemanticOutputValidator | null;
  private readonly eventWebhookEmitter: EventWebhookEmitter;

  // Configuration
  private readonly configDir: string;
  private readonly mode: VetoMode;
  private readonly resolvedLogLevel: LogLevel;
  private readonly validationMode: ValidationMode;
  private readonly startupMode: StartupMode;
  private readonly apiBaseUrl: string;
  private readonly apiEndpoint: string;
  private readonly apiTimeout: number;
  private readonly apiRetries: number;
  private readonly apiRetryDelay: number;
  private readonly sessionId?: string;
  private readonly agentId?: string;
  private readonly userId?: string;
  private readonly role?: string;
  private readonly customContext?: Record<string, unknown>;
  private readonly feedProvider?: FeedProvider;
  private readonly identityPolicy: IdentityPolicyConfig | null;
  private readonly identityTrustBundle: TrustBundle | null;

  // Kernel client (lazy initialized or injected)
  private kernelClient: KernelClientType | null = null;
  private readonly kernelConfig: KernelConfig | null;

  // Custom provider client (lazy initialized)
  private customClient: CustomClientType | null = null;
  private readonly customConfig: CustomConfig | null;
  private readonly customConfigError: string | null;

  // Cloud client (lazy initialized or injected)
  private cloudClient: VetoCloudClient | null = null;
  private readonly cloudConfig: VetoCloudConfig | null;
  private readonly approvalPollOptions: ApprovalPollOptions;
  private readonly localApprovalConfig: LocalApprovalConfig;
  private readonly onApprovalRequired?: (
    context: ValidationContext,
    approvalId: string
  ) => void | Promise<void>;
  private readonly onDecisionMade?: (result: GuardResult & { toolName: string }) => void;

  // Approval preference cache: tool name -> 'approve_all' | 'deny_all'
  private readonly approvalPreferences = new Map<string, 'approve_all' | 'deny_all'>();

  // Client-side deterministic validation cache
  private readonly policyCache: PolicyCache | null = null;
  private readonly remoteOutputRulesByTool = new Map<string, OutputRule[]>();
  private readonly remoteOutputProblemsByTool = new Map<string, string>();

  // Loaded rules
  private rulesState: LoadedRulesState;
  private localSourceFiles: string[] = [];
  private readonly localRulesDir?: string;
  private readonly localRulesRecursive: boolean;
  private readonly configProblems: string[];
  private readonly toolNames = new ToolNames();
  private readonly sequenceMemory = new SequenceMemory((constraint, entry) => (
    this.meetsConstraint(constraint, entry, 'blocked_by')
  ));
  private readonly browserMode: boolean;
  private readonly compiledExpressionCache = new Map<string, ASTNode>();
  private refreshIntervalId: ReturnType<typeof setInterval> | null = null;
  private otelTracer: VetoTracer | null = null;

  private constructor(
    options: VetoOptions,
    config: VetoConfigFile,
    rules: LoadedRulesState,
    logger: Logger,
    browserMode = false,
    localRulesSource?: LocalRulesSource
  ) {
    this.logger = logger;
    this.configDir = options.configDir ?? './veto';
    this.rulesState = rules;
    this.localSourceFiles = localRulesSource?.sourceFiles ?? [];
    this.localRulesDir = localRulesSource?.dir;
    this.localRulesRecursive = localRulesSource?.recursive ?? true;
    this.configProblems = localRulesSource?.configProblems ?? [];
    this.browserMode = browserMode;
    this.otelTracer = options._otelTracer ?? null;

    const envMode = this.browserMode
      ? undefined
      : Veto.parseEnvMode(process.env.VETO_MODE);
    this.mode = options.mode ?? config.mode ?? envMode ?? 'strict';
    const envLogSetting = this.browserMode
      ? undefined
      : Veto.parseEnvLogSetting(process.env.VETO_LOG);
    const envLogLevel = this.browserMode
      ? undefined
      : Veto.parseEnvLogLevel(process.env.VETO_LOG_LEVEL);
    const explicitLogLevel = Veto.resolveExplicitLogLevel(options);
    this.resolvedLogLevel = explicitLogLevel
      ?? envLogSetting?.level
      ?? envLogLevel
      ?? config.logging?.level
      ?? 'info';

    const explicitValidationMode = config.validation?.mode;
    const cloudApiKey = options.apiKey
      ?? config.cloud?.apiKey
      ?? (this.browserMode ? undefined : process.env.VETO_API_KEY);
    const cloudBaseUrl = options.endpoint ?? config.cloud?.baseUrl;

    if (!this.browserMode && options.endpoint && options.apiKey) {
      this.logger.warn(
        'Both endpoint and apiKey provided. Using self-hosted mode with endpoint and apiKey authentication.',
        { endpoint: options.endpoint }
      );
    }

    if (this.browserMode) {
      const browserValidationMode = explicitValidationMode ?? 'local';
      this.validationMode = browserValidationMode;
      if (browserValidationMode === 'cloud') {
        this.startupMode = Veto.isSelfHostedBaseUrl(cloudBaseUrl)
          ? 'self-hosted'
          : 'cloud';
      } else {
        this.startupMode = browserValidationMode;
      }
    } else {
      if (options.endpoint) {
        this.validationMode = 'cloud';
        this.startupMode = 'self-hosted';
      } else if (options.apiKey) {
        this.validationMode = 'cloud';
        this.startupMode = 'cloud';
      } else if (explicitValidationMode) {
        this.validationMode = explicitValidationMode;
        if (explicitValidationMode === 'cloud') {
          this.startupMode = Veto.isSelfHostedBaseUrl(cloudBaseUrl)
            ? 'self-hosted'
            : 'cloud';
        } else {
          this.startupMode = explicitValidationMode;
        }
      } else if (cloudApiKey) {
        this.validationMode = 'cloud';
        this.startupMode = 'cloud';
      } else if (cloudBaseUrl) {
        this.validationMode = 'cloud';
        this.startupMode = 'self-hosted';
      } else {
        this.validationMode = 'local';
        this.startupMode = 'local';
      }
    }

    // Resolve API configuration from config file
    this.apiBaseUrl = (config.api?.baseUrl ?? 'http://localhost:8080').replace(/\/$/, '');
    this.apiEndpoint = config.api?.endpoint ?? '/tool/call/check';
    this.apiTimeout = config.api?.timeout ?? 10000;
    this.apiRetries = config.api?.retries ?? 2;
    this.apiRetryDelay = config.api?.retryDelay ?? 1000;

    // Resolve kernel configuration
    if (this.validationMode === 'kernel' && config.kernel?.model) {
      this.kernelConfig = {
        baseUrl: config.kernel.baseUrl ?? 'http://localhost:11434/v1',
        model: config.kernel.model,
        temperature: config.kernel.temperature,
        maxTokens: config.kernel.maxTokens,
        timeout: config.kernel.timeout,
        tokenVaultEnvVars: config.kernel.tokenVaultEnvVars,
      };
    } else {
      this.kernelConfig = null;
    }

    // Use injected kernel client if provided
    if (options.kernelClient) {
      this.kernelClient = options.kernelClient;
    }

    // Resolve custom provider configuration
    this.customConfigError = null;
    if (this.validationMode === 'custom') {
      if (!config.custom?.provider) {
        this.customConfig = null;
        this.customConfigError = 'Missing custom.provider for custom validation. Set custom.provider in veto.config.yaml.';
      } else if (!config.custom.model) {
        this.customConfig = null;
        this.customConfigError = `Missing custom.model for custom provider ${config.custom.provider}. Set custom.model in veto.config.yaml.`;
      } else {
        this.customConfig = {
          provider: config.custom.provider,
          model: config.custom.model,
          apiKey: config.custom.apiKey,
          temperature: config.custom.temperature,
          maxTokens: config.custom.maxTokens,
          timeout: config.custom.timeout,
          baseUrl: config.custom.baseUrl,
          tokenVaultEnvVars: config.custom.tokenVaultEnvVars,
        };
      }
    } else {
      this.customConfig = null;
    }

    // Resolve cloud configuration
    if (cloudApiKey || cloudBaseUrl || this.validationMode === 'cloud') {
      this.cloudConfig = {
        apiKey: cloudApiKey,
        baseUrl: cloudBaseUrl,
        timeout: config.cloud?.timeout,
        retries: config.cloud?.retries,
        retryDelay: config.cloud?.retryDelay,
      };
    } else {
      this.cloudConfig = null;
    }

    // Use injected cloud client if provided
    if (options.cloudClient) {
      this.cloudClient = options.cloudClient;
    }

    // Initialize policy cache for client-side deterministic validation
    if (this.validationMode === 'cloud' && this.browserMode) {
      this.policyCache = new PolicyCache(this.getCloudClient());
    }

    // Approval polling options
    this.approvalPollOptions = {
      pollInterval: config.approval?.pollInterval,
      timeout: config.approval?.timeout,
    };

    this.localApprovalConfig = {
      callbackUrl: config.approval?.callbackUrl,
      timeoutMs: config.approval?.timeout ?? 30_000,
      timeoutBehavior: config.approval?.timeoutBehavior ?? 'block',
      includeCustomContext: config.approval?.includeCustomContext ?? false,
      responseSchema: {
        decisionField: config.approval?.responseSchema?.decisionField ?? 'decision',
        reasonField: config.approval?.responseSchema?.reasonField ?? 'reason',
      },
    };

    // Hooks
    this.onApprovalRequired = options.onApprovalRequired;
    this.onDecisionMade = options.onDecisionMade;

    this.eventWebhookEmitter = new EventWebhookEmitter(
      resolveEventWebhookConfig(config.events?.webhook, this.logger),
      this.logger
    );

    // Resolve tracking options
    const envSessionId = this.browserMode ? undefined : process.env.VETO_SESSION_ID;
    const envAgentId = this.browserMode ? undefined : process.env.VETO_AGENT_ID;
    const envUserId = this.browserMode ? undefined : process.env.VETO_USER_ID;
    const envRole = this.browserMode ? undefined : process.env.VETO_ROLE;

    this.sessionId = options.sessionId ?? envSessionId ?? generateId('session');
    this.agentId = options.agentId ?? envAgentId;
    this.userId = options.userId ?? envUserId;
    this.role = options.role ?? envRole;
    this.customContext = options.customContext;
    this.feedProvider = options.feedProvider;
    this.identityPolicy = Veto.resolveIdentityPolicy(options, config);
    this.identityTrustBundle = this.identityPolicy?.require_signed === true
      ? Veto.resolveIdentityTrustBundle(this.identityPolicy)
      : null;

    if (this.identityPolicy?.require_signed === true && !this.identityTrustBundle) {
      throw new Error('policy.identity.require_signed requires a configured JWKS trust bundle');
    }

    this.logger.info('Veto configuration loaded', {
      configDir: this.configDir,
      mode: this.mode,
      validationMode: this.validationMode,
      startupMode: this.startupMode,
      apiUrl: this.validationMode === 'api' ? `${this.apiBaseUrl}${this.apiEndpoint}` : undefined,
      kernelModel: this.kernelConfig?.model,
      customProvider: this.customConfig?.provider,
      customModel: this.customConfig?.model,
      cloudBaseUrl: this.cloudConfig?.baseUrl,
      rulesLoaded: rules.allRules.length,
      outputRulesLoaded: rules.allOutputRules.length,
    });

    this.logger.info(`Veto running in ${this.startupMode} mode`);

    // Initialize validation engine
    const defaultDecision = 'allow';
    this.validationEngine = new ValidationEngine({
      logger: this.logger,
      defaultDecision,
      ruleValidator: RULE_VALIDATOR,
      checksElsewhere: this.validationMode !== 'local',
      onlyRecords: this.onlyRecords,
      otelTracer: this.otelTracer,
    });

    this.validationEngine.addValidator({
      name: 'veto-can-check',
      description: "Refuses calls the rules can't be used for, before any other check can let one through",
      priority: Number.NEGATIVE_INFINITY,
      validate: (ctx) => (this.onlyRecords ? undefined : this.refuseUncheckable(ctx)) ?? { decision: 'allow' },
    });

    if (this.identityPolicy?.require_signed === true && this.identityTrustBundle) {
      this.validationEngine.addValidator({
        name: 'spiffe-agent-identity',
        description: 'Requires a verified SPIFFE JWT-SVID agent identity',
        priority: 10,
        validate: (ctx) => this.validateSignedAgentIdentity(ctx),
      });
    }

    // Add the rule validator based on validation mode
    this.validationEngine.addValidator({
      name: RULE_VALIDATOR,
      description: this.validationMode === 'kernel'
        ? 'Validates tool calls via local kernel model'
        : this.validationMode === 'custom'
          ? `Validates tool calls via ${this.customConfig?.provider ?? 'custom'} LLM`
          : this.validationMode === 'cloud'
            ? 'Validates tool calls via Veto Cloud API'
            : this.validationMode === 'local'
              ? 'Validates tool calls via local deterministic rules'
              : 'Validates tool calls via external API',
      priority: 50,
      validate: async (ctx) => {
        const refusal = this.refuseUncheckable(ctx);
        // In log and shadow mode guard() still gives the answer of the rules that did load.
        const goesOn = this.onlyRecords && this.isGuardEvaluation(ctx);
        if (refusal && !goesOn) return refusal;

        const result = await this.validateWithRules(ctx);
        return refusal && result.decision === 'allow' ? refusal : result;
      },
    });

    // Add any additional validators
    if (options.validators) {
      this.validationEngine.addValidators(options.validators);
    }

    // Initialize history tracker
    const auditCfg = options.audit ?? (config.audit?.enabled ? config.audit : undefined);
    this.historyTracker = new HistoryTracker({
      maxSize: 100,
      logger: this.logger,
      onAdd: (entry) => this.sequenceMemory.record(entry, this.rulesState.allRules),
      auditLog: auditCfg?.enabled
        ? { enabled: true, path: auditCfg.path }
        : undefined,
    });

    // Initialize budget tracker (if configured)
    if (config.budget?.max !== undefined && config.budget.max > 0) {
      this.budgetTracker = new BudgetTracker({
        config: {
          max: config.budget.max,
          currency: config.budget.currency,
          window: config.budget.window,
        },
        costs: config.costs ?? {},
        logger: this.logger,
        namesOf: (toolName) => this.toolNames.of(toolName),
        onlyRecords: this.onlyRecords,
      });
      this.logger.info('Budget tracking enabled', {
        max: config.budget.max,
        currency: config.budget.currency ?? 'USD',
      });
    } else {
      this.budgetTracker = null;
    }
    this.budgetProblem = describeBudgetProblem(config.budget);

    // Initialize economic evaluator (if configured)
    if (config.economic?.budgets?.length) {
      const localBudgetEngine = new LocalBudgetEngine({
        budgets: config.economic.budgets,
        logger: this.logger,
      });
      this.economicBudgetEngine = localBudgetEngine;
      this.economicEvaluator = new EconomicEvaluator({
        policy: config.economic,
        budgetEngine: localBudgetEngine,
        logger: this.logger,
      });
      this.logger.info('Economic authorization enabled', {
        budgets: config.economic.budgets.length,
        protocols: ['x402', 'mpp', 'ap2'],
        payer_required: config.economic.payer?.required ?? false,
      });
    } else {
      this.economicEvaluator = null;
      this.economicBudgetEngine = null;
    }

    // Initialize interceptor
    this.outputValidator = new OutputValidator({
      logger: this.logger,
      getRulesForTool: (toolName) => this.getOutputRulesForTool(toolName),
      feedProvider: this.feedProvider,
    });

    const piiDetector = this.resolvePiiDetector(options, config);
    this.semanticOutputValidator = piiDetector
      ? new SemanticOutputValidator({
          logger: this.logger,
          getRulesForTool: (toolName) => this.getOutputRulesForTool(toolName),
          piiClient: piiDetector.client,
          feedProvider: this.feedProvider,
          maxFields: piiDetector.maxFields,
          maxTextChars: piiDetector.maxTextChars,
        })
      : null;

    this.interceptor = new Interceptor({
      logger: this.logger,
      validationEngine: this.validationEngine,
      historyTracker: this.historyTracker,
      budgetTracker: this.budgetTracker ?? undefined,
      sessionId: this.sessionId,
      agentId: this.agentId,
      userId: this.userId,
      role: this.role,
      onAfterValidation: (context, result, durationMs) => {
        this.emitDecisionEvent(context, result);
        this.streamDecisionRow(context, result, durationMs);
      },
      outputValidator: {
        validate: (toolName, output) => this.validateOutputAsync(toolName, output),
      },
      onlyRecords: this.onlyRecords,
    });

    this.reportRules();
    this.logger.info('Veto initialized successfully');
  }

  /**
   * Why the rules can't be used, or undefined when they loaded.
   *
   * While this is set, strict mode refuses every tool call with this text as the
   * reason. Log and shadow modes run the tools and record the refusal.
   */
  get rulesLoadError(): string | undefined {
    return describeLoadError(this.getRuleProblems());
  }

  private validateWithRules(context: ValidationContext): Promise<ValidationResult> {
    switch (this.validationMode) {
      case 'local':
        return this.validateWithLocal(context);
      case 'kernel':
        return this.validateWithKernel(context);
      case 'custom':
        return this.validateWithCustom(context);
      case 'cloud':
        return this.validateWithCloud(context);
      case 'api':
      default:
        return this.validateWithAPI(context);
    }
  }

  /** Refuses a call the rules can't be used for. Log and shadow modes let it run and record the refusal. */
  private refuseUncheckable(context: ValidationContext): ValidationResult | undefined {
    const loadError = this.rulesLoadError;
    const reason = loadError ?? describeCallProblem(context.toolName, context.arguments);
    if (reason === undefined) return undefined;

    const metadata = { source: 'local', ...(loadError === undefined ? {} : { rules_load_error: true }) };
    if (!this.onlyRecords) return { decision: 'deny', reason, metadata };

    const cause = loadError === undefined ? "it can't be checked" : 'the rules failed to load';
    const recorded = this.recordRefusal(
      context,
      reason,
      metadata,
      `Tool call would be blocked because ${cause} (log mode)`
    );
    // Whoever calls guard() acts on its decision, and this call may run.
    return this.isGuardEvaluation(context) ? { ...recorded, decision: 'allow' } : recorded;
  }

  private getRuleProblems(): string[] {
    const { inputProblems, localProblems, noRuleFiles } = this.rulesState;
    const problems = [...(this.budgetProblem ? [this.budgetProblem] : []), ...this.rulesState.problems];
    if (this.validationMode === 'cloud') return problems;
    return [
      ...this.configProblems,
      ...problems,
      ...inputProblems,
      ...(this.validationMode === 'local' ? localProblems : []),
      ...(noRuleFiles ? [noRuleFiles] : []),
    ];
  }

  /** Says at startup and after a reload what the state of the rules means for tool calls. */
  private reportRules(): void {
    const { allRules, allOutputRules } = this.rulesState;
    const problems = this.getRuleProblems();

    if (problems.length > 0) {
      reportLoadError(problems, this.mode, this.logger);
    } else if (this.validationMode === 'cloud') {
      const unused = [...this.configProblems, ...this.rulesState.inputProblems];
      if (unused.length > 0) {
        this.logger.warn(
          `Some rules on this machine can't be used. Veto Cloud decides which calls run, so that stops nothing, but fix or delete them: ${unused.join(' ')}`
        );
      }
    } else if (allRules.length + allOutputRules.length === 0) {
      this.logger.warn('Veto has no active rules, so no rule will stop a tool call.');
    }
  }

  /**
   * Initialize Veto by loading configuration and rules.
   *
   * @param options - Initialization options
   * @returns Initialized Veto instance
   *
   * @example
   * ```typescript
   * // Use defaults (loads from ./veto)
   * const veto = await Veto.init();
   *
   * // Custom config directory
   * const veto = await Veto.init({ configDir: './my-veto-config' });
   *
   * // Cloud mode
   * const cloudVeto = await Veto.init({ apiKey: 'veto_...' });
   *
   * // Self-hosted mode
   * const selfHostedVeto = await Veto.init({ endpoint: 'https://veto.my-company.com' });
   * ```
   */
  static async init(options: VetoOptions = {}): Promise<Veto> {
    const pathModule = await Veto.loadNodePathModule();
    const { findConfigProblems, loadRuleFiles, readConfigFile } = await Veto.loadRuleFilesModule();
    const configDir = pathModule.resolve(options.configDir ?? './veto');

    const configPath = pathModule.join(configDir, 'veto.config.yaml');
    const configFile = await readConfigFile(configPath) as VetoConfigFile | undefined;
    const config = configFile ?? {};

    const envLogSetting = Veto.parseEnvLogSetting(process.env.VETO_LOG);
    const logLevel = Veto.resolveExplicitLogLevel(options)
      ?? envLogSetting?.level
      ?? Veto.parseEnvLogLevel(process.env.VETO_LOG_LEVEL)
      ?? config.logging?.level
      ?? 'info';
    const streamMode = options.streamMode
      ?? envLogSetting?.streamMode
      ?? config.logging?.streamMode
      ?? 'compact';
    const logger = createLogger(logLevel, streamMode);

    if (!configFile) {
      logger.warn('Veto config not found. Run "npx --package veto-cli@latest veto init" to create one.', {
        expected: configPath,
      });
    }

    const validationMode = config.validation?.mode;
    if (validationMode !== undefined && !VALIDATION_MODES.includes(validationMode)) {
      throw new Error(
        `Veto can't start. validation.mode in ${configPath} is "${String(validationMode)}". `
        + `Use ${VALIDATION_MODES.slice(0, -1).join(', ')} or cloud.`
      );
    }

    const rulesDir = pathModule.resolve(configDir, config.rules?.directory ?? './rules');
    const recursive = config.rules?.recursive ?? true;
    const rules = await Veto.loadRules(rulesDir, recursive, logger, loadRuleFiles);
    const emptyApiKey = isEmptyApiKey(options);
    if (emptyApiKey && rules.state.noRuleFiles) {
      rules.state.noRuleFiles = `apiKey was passed, but it's empty, so Veto looked for rule files instead. ${rules.state.noRuleFiles}`;
    }

    // Load OTEL tracer before constructing so the validation engine receives it.
    let otelTracer: VetoTracer | null = null;
    if (options.telemetry?.enabled !== false) {
      otelTracer = await tryLoadOtel(options.telemetry?.serviceName);
    }

    const veto = new Veto(
      { ...options, apiKey: emptyApiKey ? undefined : options.apiKey, configDir, _otelTracer: otelTracer },
      config,
      rules.state,
      logger,
      false,
      {
        dir: rulesDir,
        recursive,
        sourceFiles: rules.sourceFiles,
        configProblems: configFile ? findConfigProblems(configFile as Record<string, unknown>, configPath) : [],
      }
    );
    if (emptyApiKey && veto.validationMode !== 'cloud' && !rules.state.noRuleFiles) {
      logger.warn("apiKey was passed, but it's empty, so Veto checks calls with the rules on this machine and not with Veto Cloud.");
    }
    return veto;
  }

  static fromRules(options: VetoBrowserOptions): Veto {
    return Veto.withRules(options, Veto.checkAndIndexRules(options.rules, options.outputRules));
  }

  /** @internal An instance without usable rules, for a caller that already knows why there are none. */
  static withoutRules(options: Omit<VetoBrowserOptions, 'rules' | 'outputRules'>, problem: string): Veto {
    return Veto.withRules(options, { ...Veto.createEmptyRulesState(), problems: [problem] });
  }

  private static withRules(
    options: Omit<VetoBrowserOptions, 'rules' | 'outputRules'>,
    rules: LoadedRulesState
  ): Veto {
    const envLogSetting = Veto.parseEnvLogSetting(
      typeof process === 'undefined' ? undefined : process.env.VETO_LOG
    );
    const logLevel = Veto.resolveExplicitLogLevel(options)
      ?? envLogSetting?.level
      ?? Veto.parseEnvLogLevel(
        typeof process === 'undefined' ? undefined : process.env.VETO_LOG_LEVEL
      )
      ?? 'warn';
    const streamMode = options.streamMode ?? envLogSetting?.streamMode ?? 'compact';
    const logger = createLogger(logLevel, streamMode);
    const envMode = Veto.parseEnvMode(
      typeof process === 'undefined' ? undefined : process.env.VETO_MODE
    );
    const resolvedMode = options.mode ?? envMode;

    const cloudClient = options.cloudClient ?? (
      options.apiKey
        ? new VetoCloudClient({
            config: {
              apiKey: options.apiKey,
              baseUrl: options.endpoint,
            },
            logger,
          })
        : undefined
    );

    const config: VetoConfigFile = {
      mode: resolvedMode,
      validation: { mode: 'local' },
      cloud: options.apiKey || options.endpoint
        ? {
            apiKey: options.apiKey,
            baseUrl: options.endpoint,
          }
        : undefined,
      logging: { level: logLevel, streamMode },
      budget: options.budget,
      costs: options.costs,
      economic: options.economic,
      approval: options.approval,
      events: options.events,
      policy: options.policy,
      identity: options.identity,
    };

    const vetoOptions: VetoOptions = {
      mode: resolvedMode,
      logLevel,
      streamMode,
      sessionId: options.sessionId,
      agentId: options.agentId,
      userId: options.userId,
      role: options.role,
      policy: options.policy,
      identity: options.identity,
      validators: options.validators,
      customContext: options.customContext,
      feedProvider: options.feedProvider,
      apiKey: undefined,
      endpoint: undefined,
      cloudClient,
      onApprovalRequired: options.onApprovalRequired,
      onDecisionMade: options.onDecisionMade,
    };

    return new Veto(vetoOptions, config, rules, logger, true);
  }

  static local(options: VetoLocalOptions = {}): Veto {
    if (options.bundle && (options.rules || options.outputRules || options.economic)) {
      throw new Error(
        'Veto.local() accepts either bundle or explicit rules/outputRules/economic options, not both'
      );
    }

    const bundle = options.bundle;
    const rules = options.rules ?? bundle?.rules ?? [];
    const outputRules = options.outputRules
      ?? bundle?.outputRules
      ?? bundle?.output_rules
      ?? [];
    const economic = options.economic ?? bundle?.economic;

    return Veto.fromRules({
      ...options,
      rules,
      outputRules,
      economic,
    });
  }

  static async fromCloud(options: VetoCloudInitOptions): Promise<Veto> {
    const envLogSetting = Veto.parseEnvLogSetting(
      typeof process === 'undefined' ? undefined : process.env.VETO_LOG
    );
    const logLevel = envLogSetting?.level
      ?? Veto.parseEnvLogLevel(
        typeof process === 'undefined' ? undefined : process.env.VETO_LOG_LEVEL
      )
      ?? 'warn';
    const streamMode = envLogSetting?.streamMode ?? 'compact';
    const logger = createLogger(logLevel, streamMode);
    const cloudClient = new VetoCloudClient({
      config: {
        apiKey: options.apiKey,
        baseUrl: options.endpoint,
      },
      logger,
    });
    const veto = Veto.withRules({
      apiKey: options.apiKey,
      endpoint: options.endpoint,
      cloudClient,
      customContext: options.customContext,
      feedProvider: options.feedProvider,
    }, Veto.checkAndIndexCloudRules(await cloudClient.fetchPolicies()));

    veto.setRefreshInterval(options.refreshIntervalMs);

    return veto;
  }

  private resolvePiiDetector(
    options: VetoOptions,
    config: VetoConfigFile
  ): { client: NvidiaGlinerPiiClient; maxFields?: number; maxTextChars?: number } | null {
    const piiConfig = options.pii ?? config.pii;
    const envEnabled = this.browserMode
      ? undefined
      : Veto.parseEnvBoolean(process.env.VETO_PII_ENABLED);
    const enabled = piiConfig?.enabled ?? envEnabled ?? false;
    if (!enabled) {
      return null;
    }

    if (this.browserMode) {
      this.logger.warn('NVIDIA GLiNER PII output detector disabled in browser mode');
      return null;
    }

    const envProvider = process.env.VETO_PII_PROVIDER;
    const provider = piiConfig?.provider ?? envProvider ?? 'nvidia-gliner-pii';
    if (provider !== 'nvidia-gliner-pii' && provider !== 'nvidia/gliner-pii') {
      this.logger.warn('Unsupported PII detector provider configured', { provider });
      return null;
    }

    const apiKey = piiConfig?.apiKey
      ?? process.env.VETO_NVIDIA_API_KEY
      ?? process.env.NVIDIA_API_KEY;
    if (!apiKey || apiKey.trim().length === 0) {
      this.logger.warn('NVIDIA GLiNER PII output detector enabled without an API key', {
        provider: 'nvidia-gliner-pii',
      });
      return null;
    }

    try {
      const client = new NvidiaGlinerPiiClient({
        provider: 'nvidia-gliner-pii',
        apiKey,
        baseUrl: piiConfig?.baseUrl ?? process.env.NVIDIA_GLINER_PII_BASE_URL,
        model: piiConfig?.model ?? process.env.NVIDIA_GLINER_PII_MODEL,
        threshold: piiConfig?.threshold ?? Veto.parseEnvNumber(process.env.NVIDIA_GLINER_PII_THRESHOLD),
        labels: piiConfig?.labels,
        timeoutMs: piiConfig?.timeout,
      });

      this.logger.info('NVIDIA GLiNER PII output detector enabled', {
        provider: client.provider,
        model: client.model,
      });

      return {
        client,
        maxFields: piiConfig?.maxFields,
        maxTextChars: piiConfig?.maxTextChars,
      };
    } catch (error) {
      const metadata: Record<string, unknown> = { provider: 'nvidia-gliner-pii' };
      if (error instanceof NvidiaGlinerPiiError) {
        metadata.errorCode = error.code;
        metadata.status = error.status;
      } else if (error instanceof Error) {
        metadata.errorName = error.name;
      }
      this.logger.warn('NVIDIA GLiNER PII output detector disabled after configuration error', metadata);
      return null;
    }
  }

  private static parseEnvMode(mode: string | undefined): VetoMode | undefined {
    if (mode === 'strict' || mode === 'log' || mode === 'shadow') {
      return mode;
    }
    return undefined;
  }

  private static parseEnvBoolean(value: string | undefined): boolean | undefined {
    if (!value) return undefined;
    const normalized = value.trim().toLowerCase();
    if (['1', 'true', 'yes', 'on'].includes(normalized)) return true;
    if (['0', 'false', 'no', 'off'].includes(normalized)) return false;
    return undefined;
  }

  private static parseEnvNumber(value: string | undefined): number | undefined {
    if (!value) return undefined;
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : undefined;
  }

  private static resolveIdentityPolicy(
    options: VetoOptions,
    config: VetoConfigFile
  ): IdentityPolicyConfig | null {
    return options.policy?.identity
      ?? options.identity
      ?? config.policy?.identity
      ?? config.identity
      ?? null;
  }

  private static resolveIdentityTrustBundle(policy: IdentityPolicyConfig): TrustBundle | null {
    const configuredBundle = policy.trustBundle ?? policy.trust_bundle;
    const jwks = configuredBundle?.jwks ?? policy.jwks;

    if (!jwks || !Array.isArray(jwks.keys) || jwks.keys.length === 0) {
      return null;
    }

    return {
      ...configuredBundle,
      jwks,
      issuer: policy.issuer ?? configuredBundle?.issuer,
      audience: policy.audience ?? configuredBundle?.audience,
      trustDomain: policy.trustDomain ?? policy.trust_domain ?? configuredBundle?.trustDomain,
      trust_domain: policy.trust_domain ?? configuredBundle?.trust_domain,
      allowedSpiffeIds: policy.allowedSpiffeIds
        ?? policy.allowed_spiffe_ids
        ?? configuredBundle?.allowedSpiffeIds,
      allowed_spiffe_ids: policy.allowed_spiffe_ids ?? configuredBundle?.allowed_spiffe_ids,
      clockSkewSeconds: policy.clockSkewSeconds ?? configuredBundle?.clockSkewSeconds,
    };
  }

  private static parseEnvLogSetting(value: string | undefined): {
    level: LogLevel;
    streamMode: StreamLogMode;
  } | undefined {
    if (!value) {
      return undefined;
    }

    const normalized = value.trim().toLowerCase();
    if (normalized === 'stream') {
      return { level: 'stream', streamMode: 'compact' };
    }

    if (normalized === 'stream:verbose') {
      return { level: 'stream', streamMode: 'verbose' };
    }

    return undefined;
  }

  private static resolveExplicitLogLevel(options: {
    logLevel?: LogLevel;
    stream?: boolean;
  }): LogLevel | undefined {
    if (options.stream) {
      return 'stream';
    }

    return options.logLevel;
  }

  private static parseEnvLogLevel(level: string | undefined): LogLevel | undefined {
    if (
      level === 'debug'
      || level === 'info'
      || level === 'stream'
      || level === 'warn'
      || level === 'error'
      || level === 'silent'
    ) {
      return level;
    }
    return undefined;
  }

  private static isSelfHostedBaseUrl(baseUrl?: string): boolean {
    if (!baseUrl) return false;
    return baseUrl.replace(/\/$/, '') !== Veto.DEFAULT_CLOUD_BASE_URL;
  }

  private static createEmptyRulesState(): LoadedRulesState {
    return {
      allRules: [],
      allOutputRules: [],
      rulesByTool: new Map(),
      outputRulesByTool: new Map(),
      globalRules: [],
      globalOutputRules: [],
      problems: [],
      inputProblems: [],
      localProblems: [],
    };
  }

  /** Indexes rules that came from code or a server, and records why the others can't be used. */
  private static checkAndIndexRules(rules: Rule[], outputRules: OutputRule[] = []): LoadedRulesState {
    const usable = keepUsableRules(rules, outputRules);
    return {
      ...Veto.indexRules(usable.rules, usable.outputRules),
      problems: findLocalRuleProblems(rules, outputRules),
    };
  }

  private static checkAndIndexCloudRules({ policies, outputRules }: CloudPoliciesResponse): LoadedRulesState {
    const state = Veto.checkAndIndexRules(policies, outputRules);
    if (state.problems.length > 0) {
      state.problems.unshift(
        "Veto.fromCloud() can't use the rules the server sent. Use Veto.init({ apiKey }) instead, which asks the server about each call."
      );
    }
    return state;
  }

  private static indexRules(
    rules: Rule[],
    outputRules: OutputRule[]
  ): LoadedRulesState {
    const state = Veto.createEmptyRulesState();

    for (const rule of rules) {
      if (rule.enabled === false) continue;
      state.allRules.push(rule);

      if (!rule.tools || rule.tools.length === 0) {
        state.globalRules.push(rule);
      } else {
        for (const toolName of rule.tools) {
          const existing = state.rulesByTool.get(toolName) ?? [];
          existing.push(rule);
          state.rulesByTool.set(toolName, existing);
        }
      }
    }

    for (const outputRule of outputRules) {
      if (outputRule.enabled === false) continue;
      state.allOutputRules.push(outputRule);

      if (!outputRule.tools || outputRule.tools.length === 0) {
        state.globalOutputRules.push(outputRule);
      } else {
        for (const toolName of outputRule.tools) {
          const existing = state.outputRulesByTool.get(toolName) ?? [];
          existing.push(outputRule);
          state.outputRulesByTool.set(toolName, existing);
        }
      }
    }

    return state;
  }

  private static async loadNodePathModule(): Promise<NodePathModule> {
    return await import('node:path') as NodePathModule;
  }

  private static async loadRuleFilesModule(): Promise<RuleFilesModule> {
    return await import('../rules/rule-files.js');
  }

  /**
   * Load rules from YAML files.
   */
  private static async loadRules(
    rulesDir: string,
    recursive: boolean,
    logger: Logger,
    loadRuleFiles: RuleFilesModule['loadRuleFiles']
  ): Promise<LoadedLocalRules> {
    const loaded = await loadRuleFiles(rulesDir, recursive, logger);
    const state: LoadedRulesState = {
      ...Veto.indexRules(loaded.rules, loaded.outputRules),
      problems: loaded.problems,
      inputProblems: loaded.inputProblems,
      localProblems: loaded.localProblems,
      noRuleFiles: loaded.noRuleFiles,
    };

    logger.info('Rules loaded', {
      total: state.allRules.length,
      global: state.globalRules.length,
      toolSpecific: state.rulesByTool.size,
      outputTotal: state.allOutputRules.length,
      outputGlobal: state.globalOutputRules.length,
      outputToolSpecific: state.outputRulesByTool.size,
    });

    return { state, sourceFiles: loaded.sourceFiles };
  }

  /**
   * Get rules applicable to a tool.
   */
  private getRulesForTool(toolName: string): Rule[] {
    const toolSpecific = this.toolNames.of(toolName).flatMap((name) => this.rulesState.rulesByTool.get(name) ?? []);
    return [...new Set([...this.rulesState.globalRules, ...toolSpecific])];
  }

  private getOutputRulesForTool(toolName: string): OutputRule[] {
    const toolSpecific = this.toolNames.of(toolName)
      .flatMap((name) => this.rulesState.outputRulesByTool.get(name) ?? []);
    const remote = this.remoteOutputRulesByTool.get(toolName) ?? [];
    return [...new Set([...this.rulesState.globalOutputRules, ...toolSpecific, ...remote])]
      .filter((rule) => rule.enabled !== false);
  }

  private cacheRemoteOutputRules(toolName: string, outputRules: OutputRule[] | undefined): void {
    this.remoteOutputRulesByTool.delete(toolName);
    this.remoteOutputProblemsByTool.delete(toolName);
    if (!outputRules || outputRules.length === 0) return;

    const [problem] = findLocalRuleProblems([], outputRules);
    if (problem) {
      this.remoteOutputProblemsByTool.set(toolName, `Veto can't use an output rule the server sent. ${problem}`);
      this.logger.error("Veto can't use an output rule the server sent", { tool: toolName, problem });
    }
    this.remoteOutputRulesByTool.set(toolName, keepUsableRules([], outputRules).outputRules);
  }

  private isGuardEvaluation(context: ValidationContext): boolean {
    return context.source === 'guard';
  }

  /** Log and shadow modes run the tools and only record what strict mode would refuse. */
  private get onlyRecords(): boolean {
    return this.mode === 'log' || this.mode === 'shadow';
  }

  private shouldApplyLogModeOverride(context: ValidationContext): boolean {
    return this.onlyRecords && !this.isGuardEvaluation(context);
  }

  private shouldEmitShadowStderr(): boolean {
    return this.mode === 'shadow'
      && this.resolvedLogLevel !== 'silent'
      && typeof process !== 'undefined'
      && typeof process.stderr?.write === 'function';
  }

  private formatShadowArguments(args: Record<string, unknown>): string {
    try {
      return JSON.stringify(args).slice(0, 80);
    } catch {
      return '[unserializable-arguments]';
    }
  }

  private emitShadowStderr(
    context: ValidationContext,
    decision: 'deny' | 'require_approval',
    ruleId?: string
  ): void {
    if (!this.shouldEmitShadowStderr()) return;

    const timestamp = new Date().toLocaleTimeString('en-US', { hour12: false });
    const tag = decision === 'deny'
      ? 'WOULD BE DENIED'
      : 'WOULD REQUIRE APPROVAL';
    const ruleInfo = ruleId ? ` by ${ruleId}` : '';
    const truncatedArgs = this.formatShadowArguments(context.arguments);

    process.stderr.write(
      `[shadow] ${timestamp} ${context.toolName}(${truncatedArgs}) - ${tag}${ruleInfo}\n`
    );
  }

  private applyShadowModeOverride(
    context: ValidationContext,
    originalDecision: 'deny' | 'require_approval',
    originalReason: string | undefined,
    metadata: Record<string, unknown> | undefined,
    ruleId?: string
  ): ValidationResult {
    this.logger.warn(
      originalDecision === 'deny'
        ? '[shadow] Tool call would be denied'
        : '[shadow] Tool call would require approval',
      {
        tool: context.toolName,
        decision: originalDecision,
        reason: originalReason,
        ruleId,
        shadow: true,
      }
    );
    this.emitShadowStderr(context, originalDecision, ruleId);

    return {
      decision: originalDecision,
      reason: originalReason,
      metadata: {
        ...(metadata ?? {}),
        shadow: true,
        shadow_decision: originalDecision,
        shadow_reason: originalReason,
        shadow_rule_id: ruleId,
      },
    };
  }

  private resolveSessionId(context: ValidationContext): string | undefined {
    return context.sessionId ?? this.sessionId;
  }

  private resolveAgentId(context: ValidationContext): string | undefined {
    return context.agentId ?? this.agentId;
  }

  private resolveUserId(context: ValidationContext): string | undefined {
    return context.userId ?? this.userId;
  }

  private resolveRole(context: ValidationContext): string | undefined {
    return context.role ?? this.role;
  }

  private validateSignedAgentIdentity(context: ValidationContext): ValidationResult {
    const trustBundle = this.identityTrustBundle;
    if (!trustBundle) {
      return this.applyIdentityDeny(context, 'missing_identity_trust_bundle', { source: 'identity' });
    }

    const token = Veto.extractAgentSvid(context);
    if (!token) {
      return this.applyIdentityDeny(context, 'missing_signed_identity', {
        source: 'identity',
        header: 'x-agent-svid',
      });
    }

    try {
      const identity = verifyAgentJWT(token, trustBundle);
      context.agentId = identity.spiffeId;
      context.signedIdentity = identity;
      context.custom = {
        ...(context.custom ?? {}),
        agent_identity: Veto.toAgentIdentityMetadata(identity),
      };

      return {
        decision: 'allow',
        metadata: {
          source: 'identity',
          spiffeId: identity.spiffeId,
        },
      };
    } catch (error) {
      return this.applyIdentityDeny(context, 'invalid_signed_identity', {
        source: 'identity',
        header: 'x-agent-svid',
        error: error instanceof Error ? error.message : String(error),
      });
    }
  }

  private applyIdentityDeny(
    context: ValidationContext,
    reason: string,
    metadata: Record<string, unknown>
  ): ValidationResult {
    return this.denyOrRecord(
      context,
      reason,
      metadata,
      'Tool call missing verified signed identity (log mode)'
    );
  }

  /** Refuses the call, or in log and shadow modes lets it run and records what strict mode would do. */
  private denyOrRecord(
    context: ValidationContext,
    reason: string,
    metadata: Record<string, unknown>,
    logModeMessage: string
  ): ValidationResult {
    return this.shouldApplyLogModeOverride(context)
      ? this.recordRefusal(context, reason, metadata, logModeMessage)
      : { decision: 'deny', reason, metadata };
  }

  private recordRefusal(
    context: ValidationContext,
    reason: string,
    metadata: Record<string, unknown>,
    logModeMessage: string
  ): ValidationResult {
    if (this.mode === 'shadow') {
      return this.applyShadowModeOverride(context, 'deny', reason, metadata);
    }

    this.logger.warn(logModeMessage, {
      tool: context.toolName,
      reason,
    });

    return {
      decision: 'allow',
      reason: `[LOG MODE] Would block: ${reason}`,
      metadata: {
        ...metadata,
        blocked_in_strict_mode: true,
      },
    };
  }

  private static toAgentIdentityMetadata(identity: AgentIdentity): Record<string, unknown> {
    return {
      spiffe_id: identity.spiffeId,
      trust_domain: identity.trustDomain,
      path: identity.path,
      subject: identity.subject,
      issuer: identity.issuer,
      audience: identity.audience,
      issued_at: identity.issuedAt?.toISOString(),
      expires_at: identity.expiresAt.toISOString(),
    };
  }

  private static extractAgentSvid(context: ValidationContext): string | undefined {
    const candidates: unknown[] = [
      context.custom?.headers,
      context.custom?.requestHeaders,
      Veto.readNestedValue(context.custom, ['request', 'headers']),
      context.arguments.headers,
      context.arguments.requestHeaders,
      Veto.readNestedValue(context.arguments, ['request', 'headers']),
      context.arguments['x-agent-svid'],
      context.custom?.['x-agent-svid'],
    ];

    for (const candidate of candidates) {
      const token = Veto.readAgentSvidCandidate(candidate);
      if (token) {
        return token;
      }
    }

    return undefined;
  }

  private static readNestedValue(value: unknown, path: readonly string[]): unknown {
    let current = value;
    for (const segment of path) {
      if (current === null || typeof current !== 'object') {
        return undefined;
      }
      current = (current as Record<string, unknown>)[segment];
    }
    return current;
  }

  private static readAgentSvidCandidate(candidate: unknown): string | undefined {
    if (typeof candidate === 'string') {
      return Veto.normalizeSvidHeader(candidate);
    }

    if (Array.isArray(candidate)) {
      for (const value of candidate) {
        const token = Veto.readAgentSvidCandidate(value);
        if (token) {
          return token;
        }
      }
      return undefined;
    }

    if (candidate === null || typeof candidate !== 'object') {
      return undefined;
    }

    const getHeader = (candidate as { get?: unknown }).get;
    if (typeof getHeader === 'function') {
      const headerValue = getHeader.call(candidate, 'x-agent-svid');
      const token = Veto.readAgentSvidCandidate(headerValue);
      if (token) {
        return token;
      }
    }

    for (const [key, value] of Object.entries(candidate as Record<string, unknown>)) {
      if (key.toLowerCase() === 'x-agent-svid') {
        const token = Veto.readAgentSvidCandidate(value);
        if (token) {
          return token;
        }
      }
    }

    return undefined;
  }

  private static normalizeSvidHeader(value: string): string | undefined {
    const trimmed = value.trim();
    if (trimmed.length === 0) {
      return undefined;
    }

    return trimmed.replace(/^Bearer\s+/i, '').trim() || undefined;
  }

  private toLocalRuleMetadata(rule: Rule): Record<string, unknown> {
    return {
      source: 'local',
      ruleId: rule.id,
      ruleName: rule.name,
      severity: rule.severity,
      policyVersion: '1.0',
    };
  }

  private fromMcpTool(tool: MCPTool): ToolDefinition {
    return {
      name: tool.name,
      description: tool.description,
      inputSchema: {
        type: 'object',
        properties: tool.inputSchema.properties as ToolDefinition['inputSchema']['properties'],
        required: tool.inputSchema.required,
      },
    };
  }

  /**
   * Validate a tool call with the external API.
   */
  private async validateWithAPI(context: ValidationContext): Promise<ValidationResult> {
    const rules = this.getRulesForTool(context.toolName);

    // If no rules, allow by default
    if (rules.length === 0) {
      this.logger.debug('No rules for tool, allowing', { tool: context.toolName });
      return { decision: 'allow' };
    }

    // Build API request
    const apiContext: ToolCallContext = {
      call_id: context.callId,
      tool_name: context.toolName,
      arguments: context.arguments,
      timestamp: context.timestamp.toISOString(),
      session_id: this.resolveSessionId(context),
      agent_id: this.resolveAgentId(context),
      user_id: this.resolveUserId(context),
      role: this.resolveRole(context),
      call_history: this.buildHistorySummary(context.callHistory),
      custom: context.custom,
    };

    const url = `${this.apiBaseUrl}${this.apiEndpoint}`;

    // Make API call with retries
    let lastError: Error | undefined;

    for (let attempt = 0; attempt <= this.apiRetries; attempt++) {
      try {
        const response = await this.makeAPIRequest(url, apiContext, rules);
        return this.handleAPIResponse(response, context);
      } catch (error) {
        lastError = error instanceof Error ? error : new Error(String(error));

        if (attempt < this.apiRetries) {
          this.logger.warn('API request failed, retrying', {
            attempt: attempt + 1,
            error: lastError.message,
          });
          await this.delay(this.apiRetryDelay);
        }
      }
    }

    // All retries failed - use fail mode
    return this.handleAPIFailure(lastError?.message ?? 'API unavailable', context);
  }

  /**
   * Make the API request.
   */
  private async makeAPIRequest(
    url: string,
    context: ToolCallContext,
    rules: Rule[]
  ): Promise<ValidationAPIResponse> {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), this.apiTimeout);

    try {
      const headers: Record<string, string> = {
        'Content-Type': 'application/json',
      };

      const response = await fetch(url, {
        method: 'POST',
        headers,
        body: JSON.stringify({ context, rules }),
        signal: controller.signal,
      });

      clearTimeout(timeoutId);

      if (!response.ok) {
        throw new Error(`API returned status ${response.status}`);
      }

      const data = await response.json() as ValidationAPIResponse;

      // Validate response
      if (data.decision !== 'pass' && data.decision !== 'block') {
        throw new Error('Invalid API response: missing decision');
      }

      return data;
    } catch (error) {
      clearTimeout(timeoutId);
      throw error;
    }
  }

  /**
   * Handle successful API response.
   */
  private handleAPIResponse(
    response: ValidationAPIResponse,
    context: ValidationContext
  ): ValidationResult {
    const metadata = {
      should_pass_weight: response.should_pass_weight,
      should_block_weight: response.should_block_weight,
      matched_rules: response.matched_rules,
    };
    const matchedRuleId = Array.isArray(response.matched_rules) && response.matched_rules.length > 0
      ? String(response.matched_rules[0])
      : undefined;

    if (response.decision === 'pass') {
      this.logger.debug('API allowed tool call', {
        tool: context.toolName,
        passWeight: response.should_pass_weight,
      });

      return {
        decision: 'allow',
        reason: response.reasoning,
        metadata,
      };
    } else {
      // API returned block decision
      if (this.shouldApplyLogModeOverride(context)) {
        if (this.mode === 'shadow') {
          return this.applyShadowModeOverride(
            context,
            'deny',
            response.reasoning,
            metadata,
            matchedRuleId
          );
        }

        // Log mode: log the block but allow the call
        this.logger.warn('Tool call would be blocked (log mode)', {
          tool: context.toolName,
          blockWeight: response.should_block_weight,
          reason: response.reasoning,
        });

        return {
          decision: 'allow',
          reason: `[LOG MODE] Would block: ${response.reasoning}`,
          metadata: { ...metadata, blocked_in_strict_mode: true },
        };
      } else {
        // Strict mode: actually block the call
        this.logger.warn('Tool call blocked', {
          tool: context.toolName,
          blockWeight: response.should_block_weight,
          reason: response.reasoning,
        });

        return {
          decision: 'deny',
          reason: response.reasoning,
          metadata,
        };
      }
    }
  }

  /**
   * Handle API failure. In log mode, always allow. In strict mode, block.
   */
  private handleAPIFailure(reason: string, context: ValidationContext): ValidationResult {
    if (this.shouldApplyLogModeOverride(context)) {
      this.logger.warn(
        this.mode === 'shadow'
          ? 'API unavailable (shadow mode, allowing)'
          : 'API unavailable (log mode, allowing)',
        { reason }
      );
      return {
        decision: 'allow',
        reason: `API unavailable: ${reason}`,
        metadata: { api_error: true },
      };
    } else {
      this.logger.error('API unavailable (strict mode, blocking)', { reason });
      return {
        decision: 'deny',
        reason: `API unavailable: ${reason}`,
        metadata: { api_error: true },
      };
    }
  }

  /**
   * Validate a tool call locally against YAML rules without network calls.
   */
  private async validateWithLocal(context: ValidationContext): Promise<ValidationResult> {
    const rules = this.getRulesForTool(context.toolName);

    if (rules.length === 0) {
      this.logger.debug('No rules for tool, allowing', { tool: context.toolName });
      return { decision: 'allow' };
    }

    const localContext = this.buildLocalEvaluationContext(context);
    let firstAllowRule: Rule | null = null;
    let firstApprovalRule: Rule | null = null;
    let firstBlockRule: Rule | null = null;
    let firstNonBlockingRule: Rule | null = null;

    for (const rule of rules) {
      try {
        if (!this.matchesLocalRule(rule, context, localContext)) continue;
      } catch (error) {
        const reason = `Rule "${rule.name}" can't be checked: ${error instanceof Error ? error.message : String(error)}.`;
        return { decision: 'deny', reason, metadata: this.toLocalRuleMetadata(rule) };
      }

      if (rule.rate_limits && rule.rate_limits.length > 0) {
        const rateLimitDenial = await this.countCall(rule, rule.rate_limits, context);
        if (rateLimitDenial === null) {
          // Rate limit not exceeded — rule doesn't fire yet.
          continue;
        }
        if (this.isAlreadyApproved(rule, context)) continue;
        // Rate limit exceeded — apply the rule's declared action.
        const rateLimitedRule = { ...rule, description: rateLimitDenial };
        if (rateLimitedRule.action === 'block' && !firstBlockRule) {
          firstBlockRule = rateLimitedRule;
        } else if (rateLimitedRule.action === 'require_approval' && !firstApprovalRule) {
          firstApprovalRule = rateLimitedRule;
        } else if (rateLimitedRule.action === 'allow' && !firstAllowRule) {
          firstAllowRule = rateLimitedRule;
        } else if ((rateLimitedRule.action === 'warn' || rateLimitedRule.action === 'log') && !firstNonBlockingRule) {
          firstNonBlockingRule = rateLimitedRule;
        }
        continue;
      }

      if (rule.action === 'require_payment') {
        const paymentCfg = rule.payment;
        if (!paymentCfg) {
          this.logger.warn('[veto] require_payment rule has no payment config — treating as block', {
            ruleId: rule.id,
          });
          if (!firstBlockRule) firstBlockRule = { ...rule, action: 'block' };
          continue;
        }
        if (paymentCfg.protocol === 'ap2') {
          this.logger.warn(
            '[veto] AP2 mandate signature verification not yet implemented. ' +
            'Use x402 or MPP for production payment gates.',
          );
        }
        if (!this.economicEvaluator) {
          this.logger.warn('[veto] require_payment rule matched but no economic evaluator configured — failing closed', {
            ruleId: rule.id,
          });
          if (!firstBlockRule) firstBlockRule = { ...rule, action: 'block', description: 'Payment required but no payment provider configured' };
          continue;
        }
        const econCtx = {
          cost: paymentCfg.amount,
          currency: paymentCfg.currency,
          protocol: paymentCfg.protocol as import('../economic/types.js').EconomicProtocol,
          protocol_metadata: paymentCfg.chain_id !== undefined ? { chain_id: paymentCfg.chain_id } : undefined,
        };
        const payResult = this.economicEvaluator.evaluate(econCtx);
        if (payResult.decision !== 'allow') {
          if (!firstBlockRule) {
            firstBlockRule = {
              ...rule,
              action: 'block',
              description: payResult.denial?.reason ?? 'Payment required',
            };
          }
          continue;
        }
        // Payment passed — treat as allow
        if (!firstAllowRule) firstAllowRule = rule;
        continue;
      }

      if (rule.action === 'block' && !firstBlockRule) {
        firstBlockRule = rule;
        continue;
      }

      if (rule.action === 'require_approval' && !firstApprovalRule) {
        if (this.isAlreadyApproved(rule, context)) continue;
        firstApprovalRule = rule;
        continue;
      }

      if (rule.action === 'allow' && !firstAllowRule) {
        firstAllowRule = rule;
        continue;
      }

      if ((rule.action === 'warn' || rule.action === 'log') && !firstNonBlockingRule) {
        firstNonBlockingRule = rule;
      }
    }

    const decisiveRule = firstBlockRule ?? firstApprovalRule ?? firstAllowRule;

    if (!decisiveRule) {
      if (firstNonBlockingRule) {
        this.logger.warn('Local rule matched with non-blocking action', {
          tool: context.toolName,
          action: firstNonBlockingRule.action,
          ruleId: firstNonBlockingRule.id,
        });
      }

      return { decision: 'allow' };
    }

    const reason = describeMatch(decisiveRule, localContext);
    const metadata = this.toLocalRuleMetadata(decisiveRule);

    if (decisiveRule.action === 'require_approval') {
      if (this.shouldApplyLogModeOverride(context)) {
        if (this.mode === 'shadow') {
          return this.applyShadowModeOverride(
            context,
            'require_approval',
            reason,
            metadata,
            decisiveRule.id
          );
        }

        this.logger.warn('Tool call would require approval locally (log mode)', {
          tool: context.toolName,
          ruleId: decisiveRule.id,
          reason,
        });

        return {
          decision: 'allow',
          reason: `[LOG MODE] Would require approval: ${reason}`,
          metadata: {
            blocked_in_strict_mode: true,
            ...metadata,
          },
        };
      }

      if (this.isGuardEvaluation(context)) {
        return {
          decision: 'require_approval',
          reason,
          metadata,
        };
      }

      const asked = serializeArguments(context.passedArguments ?? context.arguments);
      return this.keepIfUnchanged(context, asked, await this.handleLocalApprovalFlow(context, decisiveRule, reason));
    }

    if (decisiveRule.action === 'block') {
      if (this.shouldApplyLogModeOverride(context)) {
        if (this.mode === 'shadow') {
          return this.applyShadowModeOverride(
            context,
            'deny',
            reason,
            metadata,
            decisiveRule.id
          );
        }

        this.logger.warn('Tool call would be blocked locally (log mode)', {
          tool: context.toolName,
          ruleId: decisiveRule.id,
          reason,
        });
        return {
          decision: 'allow',
          reason: `[LOG MODE] Would block: ${reason}`,
          metadata: {
            blocked_in_strict_mode: true,
            ...metadata,
          },
        };
      }

      // The validator always emits this warn; the StreamLogger filters it
      // locally so it doesn't duplicate the deny row. Other loggers
      // (Console, Memory, custom) see it normally.
      this.logger.warn('Tool call blocked by local rule', {
        tool: context.toolName,
        ruleId: decisiveRule.id,
        reason,
      });
      return {
        decision: 'deny',
        reason,
        metadata,
      };
    }

    if (decisiveRule.action === 'allow') {
      return {
        decision: 'allow',
        reason: decisiveRule.description ?? `Allowed by rule: ${decisiveRule.name}`,
        metadata,
      };
    }

    return { decision: 'allow' };
  }

  private buildLocalEvaluationContext(context: ValidationContext): Record<string, unknown> {
    const customContext = context.custom ?? {};
    const localArguments = Object.fromEntries(
      Object.entries(context.arguments).filter(([key]) => !RESERVED_LOCAL_CONTEXT_KEYS.has(key))
    );
    const marketContext = customContext.market && typeof customContext.market === 'object' && !Array.isArray(customContext.market)
      ? customContext.market as Record<string, unknown>
      : undefined;
    const budgetContext = customContext.budget && typeof customContext.budget === 'object' && !Array.isArray(customContext.budget)
      ? customContext.budget as Record<string, unknown>
      : undefined;
    const portfolioContext = customContext.portfolio && typeof customContext.portfolio === 'object' && !Array.isArray(customContext.portfolio)
      ? customContext.portfolio as Record<string, unknown>
      : undefined;

    return {
      ...localArguments,
      tool_name: context.toolName,
      arguments: context.arguments,
      session_id: this.resolveSessionId(context),
      agent_id: this.resolveAgentId(context),
      user_id: this.resolveUserId(context),
      role: this.resolveRole(context),
      ...(marketContext ? { market: marketContext } : {}),
      ...(budgetContext ? { budget: budgetContext } : {}),
      ...(portfolioContext ? { portfolio: portfolioContext } : {}),
      custom: customContext,
    };
  }

  private matchesLocalRule(
    rule: Rule,
    validationContext: ValidationContext,
    localContext: Record<string, unknown>
  ): boolean {
    if (!this.matchesLocalRuleAgents(rule, this.resolveAgentId(validationContext))) {
      return false;
    }

    const conditionsMatch = evaluateConditionCollections(
      rule.conditions,
      rule.condition_groups,
      localContext,
      {
        now: validationContext.timestamp,
        feedProvider: this.feedProvider,
        unreadableNumberMatches: rule.action !== 'allow',
        evaluateExpression: (expression, evalContext) =>
          this.evaluateLocalExpression(expression, evalContext),
      }
    );

    if (!conditionsMatch) {
      return false;
    }

    return this.matchesLocalSequenceConstraints(rule, validationContext);
  }

  /** Counts the call for the rule's rate limits, once. Returns why it goes over one, or null. */
  private async countCall(
    rule: Rule,
    rateLimits: NonNullable<Rule['rate_limits']>,
    context: ValidationContext
  ): Promise<string | null> {
    const counted = context.progress?.rateLimits;
    if (counted?.has(rule.id)) return counted.get(rule.id) ?? null;

    const wasCounted = context.previousArguments !== undefined && this.matchesPreviousArguments(rule, context);
    if (wasCounted) return counted?.get(rule.id) ?? null;

    const denial = await evaluateRateLimits(rateLimits, context, context.toolName, this.logger, rule.id);
    counted?.set(rule.id, denial);
    return denial;
  }

  /** Whether someone approved these values for this call, before one function of the tool handed them on to another. */
  private isAlreadyApproved(rule: Rule, context: ValidationContext): boolean {
    return rule.action === 'require_approval'
      && context.previousArguments !== undefined
      && context.hasOnlyKnownValues === true
      && this.matchesPreviousArguments(rule, context);
  }

  private matchesPreviousArguments(rule: Rule, context: ValidationContext): boolean {
    const previous = { ...context, arguments: context.previousArguments! };
    return this.matchesLocalRule(rule, previous, this.buildLocalEvaluationContext(previous));
  }

  private matchesLocalRuleAgents(rule: Rule, agentId?: string): boolean {
    if (!rule.agents) {
      return true;
    }

    if (Array.isArray(rule.agents)) {
      const allowedAgents = this.normalizeAgentScope(rule.agents);
      return agentId !== undefined && allowedAgents.includes(agentId);
    }

    const excludedAgents = this.normalizeAgentScope(rule.agents.not);
    return agentId === undefined || !excludedAgents.includes(agentId);
  }

  private normalizeAgentScope(scope: readonly unknown[]): string[] {
    return scope.filter((value): value is string => typeof value === 'string');
  }

  private matchesLocalSequenceConstraints(
    rule: Rule,
    { callHistory: history, timestamp: now, progress }: ValidationContext
  ): boolean {
    const blockedBy = rule.blocked_by ?? [];
    const requires = rule.requires ?? [];

    if (blockedBy.length === 0 && requires.length === 0) {
      return true;
    }

    const isMet = (constraint: RuleSequenceConstraint, kind: SequenceKind): boolean => {
      const oldest = typeof constraint.within === 'number'
        ? now.getTime() - Math.max(0, constraint.within) * 1000
        : Number.NEGATIVE_INFINITY;
      const isInTime = (time: number | undefined): boolean =>
        time !== undefined && time >= oldest && (oldest === Number.NEGATIVE_INFINITY || time <= now.getTime());

      return (kind === 'blocked_by' && isInTime(this.sequenceMemory.lastMet(constraint, progress?.wrappedCallId)))
        || history.some((entry, index) => (
          isInTime(entry.timestamp.getTime())
          && this.meetsConstraint(constraint, entry, kind)
          // When a later check refused the call, it didn't do what this rule requires.
          && (kind === 'blocked_by' || history.slice(index + 1).every((later) => isOtherCall(later, entry.wrappedCallId)))
        ));
    };

    return blockedBy.some((constraint) => isMet(constraint, 'blocked_by'))
      || requires.some((constraint) => !isMet(constraint, 'requires'));
  }

  private meetsConstraint(
    constraint: RuleSequenceConstraint,
    entry: ToolCallHistoryEntry,
    kind: SequenceKind
  ): boolean {
    return this.toolNames.of(entry.toolName).includes(constraint.tool)
      && countsForSequence(entry.validationResult.decision, kind)
      && evaluateConditionCollections(
        constraint.conditions,
        constraint.condition_groups,
        this.buildHistoricalEvaluationContext(entry),
        {
          now: entry.timestamp,
          feedProvider: this.feedProvider,
          feedRefMissing: kind === 'requires' ? 'noMatch' : 'useFallback',
          unreadableNumberMatches: kind === 'blocked_by',
          evaluateExpression: (expression, evalContext) =>
            this.evaluateLocalExpression(expression, evalContext),
        }
      );
  }

  private buildHistoricalEvaluationContext(
    historyEntry: ToolCallHistoryEntry
  ): Record<string, unknown> {
    return {
      ...historyEntry.arguments,
      tool_name: historyEntry.toolName,
      arguments: historyEntry.arguments,
      decision: historyEntry.validationResult.decision,
      timestamp: historyEntry.timestamp.toISOString(),
    };
  }

  private evaluateLocalExpression(
    expression: string,
    context: Record<string, unknown>
  ): boolean {
    let ast = this.compiledExpressionCache.get(expression);

    if (!ast) {
      try {
        ast = compile(expression);
        if (this.compiledExpressionCache.size >= 10_000) {
          const firstKey = this.compiledExpressionCache.keys().next().value;
          if (firstKey !== undefined) this.compiledExpressionCache.delete(firstKey);
        }
        this.compiledExpressionCache.set(expression, ast);
      } catch (error) {
        // Earlier this returned `false` and let the validator chain proceed —
        // i.e. a `block` rule with a parse error silently never matched and
        // the call was permitted. That's a fail-open. Surface as an error
        // and propagate; the validation engine treats validator errors as
        // a deny (see `validator.ts` — fail-closed on validator exceptions).
        this.logger.error('Failed to compile local rule expression', {
          expression,
          error: error instanceof Error ? error.message : String(error),
        });
        throw error;
      }
    }

    try {
      return Boolean(evaluate(ast, context));
    } catch (error) {
      // Same fail-open class as the compile path above — propagate so the
      // engine fails closed instead of silently dropping the rule.
      this.logger.error('Failed to evaluate local rule expression', {
        expression,
        error: error instanceof Error ? error.message : String(error),
      });
      throw error;
    }
  }

  /**
   * Get or create the kernel client.
   */
  private async getKernelClient(): Promise<KernelClientType> {
    if (this.kernelClient) {
      return this.kernelClient;
    }

    if (!this.kernelConfig) {
      throw new Error('Kernel configuration not available');
    }

    const kernelClientSpecifier = ['..', 'kernel', 'client.js'].join('/');
    const kernelModule = await import(kernelClientSpecifier) as {
      KernelClient: new (options: {
        config: KernelConfig;
        logger: Logger;
      }) => KernelClientType;
    };

    this.kernelClient = new kernelModule.KernelClient({
      config: this.kernelConfig,
      logger: this.logger,
    });

    return this.kernelClient;
  }

  /**
   * Validate a tool call with the local kernel model.
   */
  private async validateWithKernel(context: ValidationContext): Promise<ValidationResult> {
    const rules = this.getRulesForTool(context.toolName);

    // If no rules, allow by default
    if (rules.length === 0) {
      this.logger.debug('No rules for tool, allowing', { tool: context.toolName });
      return { decision: 'allow' };
    }

    const toolCall: KernelToolCall = {
      tool: context.toolName,
      arguments: context.arguments,
    };

    try {
      const kernelClient = await this.getKernelClient();
      const response = await kernelClient.evaluate(toolCall, rules);

      return this.handleKernelResponse(response, context);
    } catch (error) {
      const reason = error instanceof Error ? error.message : String(error);
      return this.handleKernelFailure(reason, context);
    }
  }

  /**
   * Handle successful kernel response.
   */
  private handleKernelResponse(
    response: import('../kernel/types.js').KernelResponse,
    context: ValidationContext
  ): ValidationResult {
    const metadata = {
      pass_weight: response.pass_weight,
      block_weight: response.block_weight,
      matched_rules: response.matched_rules,
    };
    const matchedRuleId = Array.isArray(response.matched_rules) && response.matched_rules.length > 0
      ? String(response.matched_rules[0])
      : undefined;

    if (response.decision === 'pass') {
      this.logger.debug('Kernel allowed tool call', {
        tool: context.toolName,
        passWeight: response.pass_weight,
      });

      return {
        decision: 'allow',
        reason: response.reasoning,
        metadata,
      };
    } else {
      // Kernel returned block decision
      if (this.shouldApplyLogModeOverride(context)) {
        if (this.mode === 'shadow') {
          return this.applyShadowModeOverride(
            context,
            'deny',
            response.reasoning,
            metadata,
            matchedRuleId
          );
        }

        // Log mode: log the block but allow the call
        this.logger.warn('Tool call would be blocked (log mode)', {
          tool: context.toolName,
          blockWeight: response.block_weight,
          reason: response.reasoning,
        });

        return {
          decision: 'allow',
          reason: `[LOG MODE] Would block: ${response.reasoning}`,
          metadata: { ...metadata, blocked_in_strict_mode: true },
        };
      } else {
        // Strict mode: actually block the call
        this.logger.warn('Tool call blocked by kernel', {
          tool: context.toolName,
          blockWeight: response.block_weight,
          reason: response.reasoning,
        });

        return {
          decision: 'deny',
          reason: response.reasoning,
          metadata,
        };
      }
    }
  }

  /**
   * Handle kernel failure. In log mode, always allow. In strict mode, block.
   */
  private handleKernelFailure(
    reason: string,
    context: ValidationContext
  ): ValidationResult {
    if (this.shouldApplyLogModeOverride(context)) {
      this.logger.warn(
        this.mode === 'shadow'
          ? 'Kernel unavailable (shadow mode, allowing)'
          : 'Kernel unavailable (log mode, allowing)',
        { reason }
      );
      return {
        decision: 'allow',
        reason: `Kernel unavailable: ${reason}`,
        metadata: { kernel_error: true },
      };
    } else {
      this.logger.error('Kernel unavailable (strict mode, blocking)', { reason });
      return {
        decision: 'deny',
        reason: `Kernel unavailable: ${reason}`,
        metadata: { kernel_error: true },
      };
    }
  }

  /**
   * Get or create the custom provider client.
   */
  private async getCustomClient(): Promise<CustomClientType> {
    if (this.customClient) {
      return this.customClient;
    }

    if (!this.customConfig) {
      throw new Error(
        this.customConfigError
          ?? 'Custom validation is not configured. Set validation.mode="custom" and provide custom.provider and custom.model in veto.config.yaml'
      );
    }

    const customClientSpecifier = ['..', 'custom', 'client.js'].join('/');
    const customModule = await import(customClientSpecifier) as {
      CustomClient: new (options: {
        config: CustomConfig;
        logger: Logger;
      }) => CustomClientType;
    };

    this.customClient = new customModule.CustomClient({
      config: this.customConfig,
      logger: this.logger,
    });

    return this.customClient;
  }

  /**
   * Validate a tool call with custom LLM provider.
   */
  private async validateWithCustom(context: ValidationContext): Promise<ValidationResult> {
    const rules = this.getRulesForTool(context.toolName);

    // If no rules, allow by default
    if (rules.length === 0) {
      this.logger.debug('No rules for tool, allowing', { tool: context.toolName });
      return { decision: 'allow' };
    }

    const toolCall: CustomToolCall = {
      tool: context.toolName,
      arguments: context.arguments,
    };

    try {
      const customClient = await this.getCustomClient();
      const response = await customClient.evaluate(toolCall, rules);

      return this.handleCustomResponse(response, context);
    } catch (error) {
      const reason = error instanceof Error ? error.message : String(error);
      return this.handleCustomFailure(reason, context);
    }
  }

  /**
   * Handle successful custom provider response.
   */
  private handleCustomResponse(
    response: CustomResponse,
    context: ValidationContext
  ): ValidationResult {
    const metadata = {
      pass_weight: response.pass_weight,
      block_weight: response.block_weight,
      matched_rules: response.matched_rules,
    };
    const matchedRuleId = Array.isArray(response.matched_rules) && response.matched_rules.length > 0
      ? String(response.matched_rules[0])
      : undefined;

    if (response.decision === 'pass') {
      this.logger.debug('Custom provider allowed tool call', {
        tool: context.toolName,
        passWeight: response.pass_weight,
      });

      return {
        decision: 'allow',
        reason: response.reasoning,
        metadata,
      };
    } else {
      // Custom provider returned block decision
      if (this.shouldApplyLogModeOverride(context)) {
        if (this.mode === 'shadow') {
          return this.applyShadowModeOverride(
            context,
            'deny',
            response.reasoning,
            metadata,
            matchedRuleId
          );
        }

        // Log mode: log the block but allow the call
        this.logger.warn('Tool call would be blocked (log mode)', {
          tool: context.toolName,
          blockWeight: response.block_weight,
          reason: response.reasoning,
        });

        return {
          decision: 'allow',
          reason: `[LOG MODE] Would block: ${response.reasoning}`,
          metadata: { ...metadata, blocked_in_strict_mode: true },
        };
      } else {
        // Strict mode: actually block the call
        this.logger.warn('Tool call blocked by custom provider', {
          tool: context.toolName,
          blockWeight: response.block_weight,
          reason: response.reasoning,
        });

        return {
          decision: 'deny',
          reason: response.reasoning,
          metadata,
        };
      }
    }
  }

  /**
   * Handle custom provider failure. In log mode, always allow. In strict mode, block.
   */
  private handleCustomFailure(
    reason: string,
    context: ValidationContext
  ): ValidationResult {
    if (this.shouldApplyLogModeOverride(context)) {
      this.logger.warn(
        this.mode === 'shadow'
          ? 'Custom provider unavailable (shadow mode, allowing)'
          : 'Custom provider unavailable (log mode, allowing)',
        { reason }
      );
      return {
        decision: 'allow',
        reason: `Custom provider unavailable: ${reason}`,
        metadata: { custom_provider_failed: true },
      };
    } else {
      this.logger.error('Custom provider unavailable (strict mode, blocking)', { reason });
      return {
        decision: 'deny',
        reason: `Custom provider unavailable: ${reason}`,
        metadata: { custom_provider_failed: true },
      };
    }
  }

  /**
   * Get or create the cloud client.
   */
  private getCloudClient(): VetoCloudClient {
    if (this.cloudClient) {
      return this.cloudClient;
    }

    this.cloudClient = new VetoCloudClient({
      config: this.cloudConfig ?? undefined,
      logger: this.logger,
    });

    return this.cloudClient;
  }

  /**
   * Try client-side deterministic validation for a tool call.
   * Returns null if the policy is not eligible for local validation.
   */
  private tryLocalDeterministic(
    context: ValidationContext
  ): LocalValidationResult | null {
    if (!this.browserMode) return null;
    if (!this.policyCache) return null;

    const policy = this.policyCache.get(context.toolName);
    if (!policy) return null;

    if (policy.mode !== 'deterministic') return null;
    if (policy.hasSessionConstraints || policy.hasRateLimits) return null;

    const result = validateDeterministic(
      context.toolName,
      context.arguments,
      policy.constraints
    );
    const shadowContext = this.mode === 'shadow'
      ? {
          shadow: true,
          shadow_decision: result.decision,
        }
      : {};

    this.getCloudClient().logDecision({
      tool_name: context.toolName,
      arguments: context.arguments,
      decision: result.decision,
      reason: result.reason,
      mode: 'deterministic',
      latency_ms: result.latencyMs,
      source: 'client',
      context: {
        session_id: this.resolveSessionId(context),
        agent_id: this.resolveAgentId(context),
        user_id: this.resolveUserId(context),
        role: this.resolveRole(context),
        ...shadowContext,
      },
    });

    return result;
  }

  /**
   * Validate a tool call with the Veto Cloud API.
   * Handles require_approval decisions by polling until resolved.
   */
  private async validateWithCloud(
    context: ValidationContext
  ): Promise<ValidationResult> {
    // Fast path: try client-side deterministic validation
    const localResult = this.tryLocalDeterministic(context);
    if (localResult) {
      if (localResult.decision === 'allow') {
        this.logger.debug('Local deterministic validation allowed', {
          tool: context.toolName,
          latencyMs: localResult.latencyMs,
        });
        return { decision: 'allow', reason: localResult.reason };
      }

      if (this.shouldApplyLogModeOverride(context)) {
        if (this.mode === 'shadow') {
          return this.applyShadowModeOverride(
            context,
            'deny',
            localResult.reason,
            { source: 'client' }
          );
        }

        this.logger.warn('Tool call would be blocked locally (log mode)', {
          tool: context.toolName,
          reason: localResult.reason,
        });
        return {
          decision: 'allow',
          reason: `[LOG MODE] Would block: ${localResult.reason}`,
          metadata: { blocked_in_strict_mode: true, source: 'client' },
        };
      }

      this.logger.warn('Tool call blocked by local deterministic validation', {
        tool: context.toolName,
        reason: localResult.reason,
      });
      return {
        decision: 'deny',
        reason: localResult.reason,
        metadata: { source: 'client' },
      };
    }

    const client = this.getCloudClient();

    const apiContext: Record<string, unknown> = {
      call_id: context.callId,
      timestamp: context.timestamp.toISOString(),
      session_id: this.resolveSessionId(context),
      agent_id: this.resolveAgentId(context),
      user_id: this.resolveUserId(context),
      role: this.resolveRole(context),
    };
    if (context.custom) {
      apiContext.custom = context.custom;
    }

    const asked = serializeArguments(context.passedArguments ?? context.arguments);
    try {
      const response = await client.validate(
        context.toolName,
        context.arguments,
        apiContext
      );
      this.cacheRemoteOutputRules(context.toolName, response.outputRules);

      const metadata: Record<string, unknown> = {};
      if (response.failed_constraints) {
        metadata.failed_constraints = response.failed_constraints;
      }
      if (response.metadata) {
        Object.assign(metadata, response.metadata);
      }
      if (response.receipt) {
        metadata.receipt = response.receipt;
      }

      // Handle require_approval decision
      if (response.decision === 'require_approval') {
        const approvalReason = response.reason ?? 'Approval required';
        if (response.denial) {
          metadata.denial = response.denial;
        }
        const metadataWithApproval = response.approval_id
          ? { ...metadata, approvalId: response.approval_id }
          : metadata;
        const ruleId = this.extractMetadataString(metadataWithApproval, ['ruleId', 'rule_id']);

        if (this.shouldApplyLogModeOverride(context)) {
          if (this.mode === 'shadow') {
            return this.applyShadowModeOverride(
              context,
              'require_approval',
              approvalReason,
              Object.keys(metadataWithApproval).length > 0
                ? metadataWithApproval
                : undefined,
              ruleId
            );
          }

          this.logger.warn('Tool call would require approval (log mode)', {
            tool: context.toolName,
            reason: approvalReason,
            approvalId: response.approval_id,
            ruleId,
          });
          return {
            decision: 'allow',
            reason: `[LOG MODE] Would require approval: ${approvalReason}`,
            metadata: {
              ...metadataWithApproval,
              blocked_in_strict_mode: true,
            },
          };
        }

        if (this.isGuardEvaluation(context)) {
          return {
            decision: 'require_approval',
            reason: approvalReason,
            metadata: Object.keys(metadataWithApproval).length > 0
              ? metadataWithApproval
              : undefined,
          };
        }

        if (response.approval_id) {
          const result = await this.handleApprovalFlow(
            context,
            response.approval_id,
            approvalReason,
            Object.keys(metadataWithApproval).length > 0
              ? metadataWithApproval
              : undefined
          );
          return this.keepIfUnchanged(context, asked, result);
        }
      }

      if (response.decision === 'allow') {
        this.logger.debug('Cloud allowed tool call', {
          tool: context.toolName,
        });
        return {
          decision: 'allow',
          reason: response.reason,
          metadata: Object.keys(metadata).length > 0 ? metadata : undefined,
        };
      }

      // Cloud returned deny
      if (this.shouldApplyLogModeOverride(context)) {
        const ruleId = this.extractMetadataString(metadata, ['ruleId', 'rule_id']);
        if (this.mode === 'shadow') {
          return this.applyShadowModeOverride(
            context,
            'deny',
            response.reason,
            Object.keys(metadata).length > 0 ? metadata : undefined,
            ruleId
          );
        }

        this.logger.warn('Tool call would be blocked (log mode)', {
          tool: context.toolName,
          reason: response.reason,
        });
        return {
          decision: 'allow',
          reason: `[LOG MODE] Would block: ${response.reason}`,
          metadata: { ...metadata, blocked_in_strict_mode: true },
        };
      }

      this.logger.warn('Tool call blocked by cloud', {
        tool: context.toolName,
        reason: response.reason,
      });
      if (response.denial) {
        metadata.denial = response.denial;
      }
      return {
        decision: 'deny',
        reason: response.reason,
        metadata: Object.keys(metadata).length > 0 ? metadata : undefined,
      };
    } catch (error) {
      const reason = error instanceof Error ? error.message : String(error);

      if (this.shouldApplyLogModeOverride(context)) {
        this.logger.warn(this.mode === 'shadow'
          ? 'Cloud unavailable (shadow mode, allowing)'
          : 'Cloud unavailable (log mode, allowing)', {
          reason,
        });
        return {
          decision: 'allow',
          reason: `Cloud unavailable: ${reason}`,
          metadata: { cloud_error: true },
        };
      }

      this.logger.error('Cloud unavailable (strict mode, blocking)', {
        reason,
      });
      return {
        decision: 'deny',
        reason: `Cloud unavailable: ${reason}`,
        metadata: { cloud_error: true },
      };
    }
  }

  /**
   * Handle the approval flow: fire hook, poll until resolved, return decision.
   */
  private async handleApprovalFlow(
    context: ValidationContext,
    approvalId: string,
    reason: string | undefined,
    metadata: Record<string, unknown> | undefined
  ): Promise<ValidationResult> {
    // Check approval preference cache first
    const cachedPref = this.approvalPreferences.get(context.toolName);
    if (cachedPref === 'approve_all') {
      this.logger.info('Auto-approved via cached preference', {
        tool: context.toolName,
      });
      return {
        decision: 'allow',
        reason: 'Auto-approved (approve all preference)',
        metadata,
      };
    } else if (cachedPref === 'deny_all') {
      this.logger.info('Auto-denied via cached preference', {
        tool: context.toolName,
      });
      return {
        decision: 'deny',
        reason: 'Auto-denied (deny all preference)',
        metadata,
      };
    }

    this.logger.info('Awaiting human approval', {
      tool: context.toolName,
      approval_id: approvalId,
    });

    // Fire the approval hook so integrating products can show UI
    if (this.onApprovalRequired) {
      try {
        await this.onApprovalRequired(context, approvalId);
      } catch (error) {
        this.logger.warn('onApprovalRequired hook threw an error', {
          approval_id: approvalId,
          error: error instanceof Error ? error.message : String(error),
        });
      }
    }

    try {
      const client = this.getCloudClient();
      const approvalData = await client.pollApproval(
        approvalId,
        this.approvalPollOptions
      );

      const status = approvalData.status;

      if (status === 'approved') {
        this.logger.info('Approval granted', {
          tool: context.toolName,
          approval_id: approvalId,
          resolved_by: approvalData.resolvedBy,
        });
        return {
          decision: 'allow',
          reason: `Approved by human: ${approvalData.resolvedBy ?? 'unknown'}`,
          metadata,
        };
      }

      this.logger.warn('Approval denied or expired', {
        tool: context.toolName,
        approval_id: approvalId,
        status,
      });
      return {
        decision: 'deny',
        reason: `Approval ${status}: ${reason ?? 'no reason provided'}`,
        metadata,
      };
    } catch (error) {
      if (error instanceof ApprovalTimeoutError) {
        this.logger.warn('Approval timed out', {
          tool: context.toolName,
          approval_id: approvalId,
        });
        return {
          decision: 'deny',
          reason: 'Approval timed out waiting for human review',
          metadata,
        };
      }
      throw error;
    }
  }

  /** The program can change the arguments while someone decides. What they approved is then not what would run. */
  private keepIfUnchanged(
    context: ValidationContext,
    asked: string | undefined,
    result: ValidationResult
  ): ValidationResult {
    const now = serializeArguments(context.passedArguments ?? context.arguments);
    if (result.decision !== 'allow' || now === asked) return result;

    const reason = `The arguments of ${context.toolName} changed while the call waited for approval, `
      + 'so nobody approved what would run. Make the call again.';
    this.logger.warn('Tool call denied because its arguments changed while it waited for approval', {
      tool: context.toolName,
      callId: context.callId,
    });
    return { ...result, decision: 'deny', reason };
  }

  private async handleLocalApprovalFlow(
    context: ValidationContext,
    rule: Rule,
    reason: string
  ): Promise<ValidationResult> {
    const metadataBase = this.toLocalRuleMetadata(rule);

    const callbackUrl = this.localApprovalConfig.callbackUrl;
    if (!callbackUrl) {
      this.logger.warn('Local require_approval rule matched without callback URL', {
        tool: context.toolName,
        ruleId: rule.id,
      });

      return {
        decision: 'deny',
        reason: 'Approval callback URL is not configured (approval.callbackUrl)',
        metadata: {
          ...metadataBase,
          approval_error: 'missing_callback_url',
        },
      };
    }

    const approvalContext: Record<string, unknown> = {
      call_id: context.callId,
      timestamp: context.timestamp.toISOString(),
      session_id: this.resolveSessionId(context),
      agent_id: this.resolveAgentId(context),
    };
    if (this.localApprovalConfig.includeCustomContext && context.custom) {
      approvalContext.custom = context.custom;
    }

    const payload: Record<string, unknown> = {
      tool_name: context.toolName,
      arguments: context.arguments,
      reason,
      rule: {
        id: rule.id,
        name: rule.name,
        description: rule.description,
      },
      context: approvalContext,
    };

    try {
      const approvalResponse = await this.sendLocalApprovalRequest(payload);
      const decision = this.normalizeApprovalDecision(
        approvalResponse[this.localApprovalConfig.responseSchema.decisionField]
      );
      const responseReason = this.extractLocalApprovalReason(approvalResponse);

      if (decision === 'allow') {
        return {
          decision: 'allow',
          reason: responseReason ?? `Approved by local approver for rule: ${rule.name}`,
          metadata: {
            ...metadataBase,
            approval_source: callbackUrl,
          },
        };
      }

      if (decision === 'deny') {
        return {
          decision: 'deny',
          reason: responseReason ?? `Denied by local approver for rule: ${rule.name}`,
          metadata: {
            ...metadataBase,
            approval_source: callbackUrl,
          },
        };
      }

      this.logger.warn('Approval callback returned invalid decision payload', {
        tool: context.toolName,
        ruleId: rule.id,
        decisionField: this.localApprovalConfig.responseSchema.decisionField,
      });

      return {
        decision: 'deny',
        reason: `Approval callback response missing valid "${this.localApprovalConfig.responseSchema.decisionField}" decision`,
        metadata: {
          ...metadataBase,
          approval_source: callbackUrl,
          approval_error: 'invalid_response',
        },
      };
    } catch (error) {
      if (error instanceof LocalApprovalTimeoutError) {
        if (this.localApprovalConfig.timeoutBehavior === 'allow') {
          this.logger.warn('Approval callback timed out, allowing by configuration', {
            tool: context.toolName,
            ruleId: rule.id,
            timeoutMs: this.localApprovalConfig.timeoutMs,
          });

          return {
            decision: 'allow',
            reason: 'Approval callback timed out; allowed by timeoutBehavior=allow',
            metadata: {
              ...metadataBase,
              approval_source: callbackUrl,
              approval_timeout: true,
            },
          };
        }

        this.logger.warn('Approval callback timed out, blocking by configuration', {
          tool: context.toolName,
          ruleId: rule.id,
          timeoutMs: this.localApprovalConfig.timeoutMs,
        });

        return {
          decision: 'deny',
          reason: 'Approval callback timed out waiting for human review',
          metadata: {
            ...metadataBase,
            approval_source: callbackUrl,
            approval_timeout: true,
          },
        };
      }

      const message = error instanceof Error ? error.message : String(error);
      this.logger.warn('Approval callback request failed', {
        tool: context.toolName,
        ruleId: rule.id,
        error: message,
      });

      return {
        decision: 'deny',
        reason: `Approval callback failed: ${message}`,
        metadata: {
          ...metadataBase,
          approval_source: callbackUrl,
          approval_error: 'request_failed',
        },
      };
    }
  }

  private async sendLocalApprovalRequest(
    payload: Record<string, unknown>
  ): Promise<Record<string, unknown>> {
    const callbackUrl = this.localApprovalConfig.callbackUrl;
    if (!callbackUrl) {
      throw new Error('Approval callback URL is not configured');
    }

    const controller = new AbortController();
    const fetchPromise = fetch(callbackUrl, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(payload),
      signal: controller.signal,
    });

    const response = await this.withTimeout(
      fetchPromise,
      this.localApprovalConfig.timeoutMs,
      () => controller.abort()
    );

    if (!response.ok) {
      throw new Error(`Approval callback returned status ${response.status}`);
    }

    let body: unknown;
    const text = await response.text();

    if (!text.trim()) {
      body = {};
    } else {
      try {
        body = JSON.parse(text) as unknown;
      } catch {
        throw new Error('Approval callback must return a JSON object');
      }
    }

    if (!body || typeof body !== 'object' || Array.isArray(body)) {
      throw new Error('Approval callback must return a JSON object');
    }

    return body as Record<string, unknown>;
  }

  private async withTimeout<T>(
    promise: Promise<T>,
    timeoutMs: number,
    onTimeout: () => void
  ): Promise<T> {
    let timeoutId: ReturnType<typeof setTimeout> | undefined;

    try {
      return await Promise.race([
        promise,
        new Promise<T>((_, reject) => {
          timeoutId = setTimeout(() => {
            onTimeout();
            reject(new LocalApprovalTimeoutError(timeoutMs));
          }, timeoutMs);
        }),
      ]);
    } finally {
      if (timeoutId) {
        clearTimeout(timeoutId);
      }
    }
  }

  private extractLocalApprovalReason(response: Record<string, unknown>): string | undefined {
    const reason = response[this.localApprovalConfig.responseSchema.reasonField];
    if (typeof reason === 'string' && reason.trim().length > 0) {
      return reason;
    }
    return undefined;
  }

  private normalizeApprovalDecision(value: unknown): 'allow' | 'deny' | null {
    if (typeof value === 'boolean') {
      return value ? 'allow' : 'deny';
    }

    if (typeof value === 'number') {
      if (value === 1) return 'allow';
      if (value === 0) return 'deny';
      return null;
    }

    if (typeof value !== 'string') {
      return null;
    }

    const normalized = value.trim().toLowerCase();
    if (
      normalized === 'allow'
      || normalized === 'allowed'
      || normalized === 'approve'
      || normalized === 'approved'
      || normalized === 'yes'
      || normalized === 'true'
      || normalized === 'ok'
    ) {
      return 'allow';
    }

    if (
      normalized === 'deny'
      || normalized === 'denied'
      || normalized === 'block'
      || normalized === 'blocked'
      || normalized === 'reject'
      || normalized === 'rejected'
      || normalized === 'no'
      || normalized === 'false'
    ) {
      return 'deny';
    }

    return null;
  }

  private logClientDecision(
    context: ValidationContext,
    result: ValidationResult,
    latencyMs: number
  ): void {
    if (!this.browserMode || !this.cloudClient) return;

    const decision = result.decision === 'allow' ? 'allow' : 'deny';
    const shadowContext = this.mode === 'shadow'
      ? {
          shadow: true,
          shadow_decision: this.extractMetadataString(result.metadata, ['shadow_decision'])
            ?? result.decision,
        }
      : {};

    this.cloudClient.logDecision({
      tool_name: context.toolName,
      arguments: context.arguments,
      decision,
      reason: result.reason,
      mode: 'deterministic',
      latency_ms: latencyMs,
      source: 'client',
      context: {
        call_id: context.callId,
        timestamp: context.timestamp.toISOString(),
        session_id: this.resolveSessionId(context),
        agent_id: this.resolveAgentId(context),
        user_id: this.resolveUserId(context),
        role: this.resolveRole(context),
        ...shadowContext,
      },
    });
  }

  private isBudgetExceededResult(result: ValidationResult): boolean {
    const metadata = result.metadata;
    if (!metadata) return false;

    const rawFlag = metadata.budgetExceeded ?? metadata.budget_exceeded;
    if (typeof rawFlag === 'boolean') {
      return rawFlag;
    }

    if (typeof rawFlag === 'string') {
      const normalizedFlag = rawFlag.trim().toLowerCase();
      if (
        normalizedFlag === 'true'
        || normalizedFlag === '1'
        || normalizedFlag === 'budget_exceeded'
      ) {
        return true;
      }
    }

    const rawEventType = metadata.eventType ?? metadata.event_type;
    return (
      typeof rawEventType === 'string'
      && rawEventType.trim().toLowerCase() === 'budget_exceeded'
    );
  }

  private resolveDecisionEventType(result: ValidationResult): VetoWebhookEventType | null {
    if (this.isBudgetExceededResult(result)) {
      return 'budget_exceeded';
    }

    if (result.decision === 'deny') {
      return 'deny';
    }

    if (result.decision === 'require_approval') {
      return 'require_approval';
    }

    return null;
  }

  private emitDecisionEvent(
    context: ValidationContext,
    result: ValidationResult
  ): void {
    const eventType = this.resolveDecisionEventType(result);
    if (!eventType) return;

    const severityFromMetadata = this.extractMetadataSeverity(result.metadata);
    const event: VetoWebhookEvent = {
      eventType,
      toolName: context.toolName,
      arguments: context.arguments,
      decision: result.decision,
      reason: result.reason,
      ruleId: this.extractMetadataString(result.metadata, ['ruleId', 'rule_id']),
      severity: eventType === 'budget_exceeded'
        ? severityFromMetadata ?? 'high'
        : severityFromMetadata,
      timestamp: context.timestamp.toISOString(),
      shadow: this.mode === 'shadow' ? true : undefined,
    };

    this.eventWebhookEmitter.emit(event);
  }

  /**
   * Emit a one-line decision row to the active stream logger (when configured
   * via `logLevel: 'stream'` or `VETO_LOG=stream`). Fires for every decision —
   * allow, deny, and require_approval — so developers see the full audit trail
   * inline in their terminal.
   */
  private streamDecisionRow(
    context: ValidationContext,
    result: ValidationResult,
    durationMs: number,
  ): void {
    if (!isDecisionStreamLogger(this.logger)) return;

    const decision: DecisionStreamEvent['decision'] =
      result.decision === 'require_approval'
        ? 'await'
        : result.decision === 'deny'
          ? 'deny'
          : 'allow';

    const ruleId = this.extractMetadataString(result.metadata, ['ruleId', 'rule_id']);
    const approvalId = this.extractMetadataString(result.metadata, ['approvalId', 'approval_id']);
    const approver =
      decision === 'allow'
        ? this.extractMetadataString(result.metadata, ['approver', 'approverEmail', 'approver_email'])
        : undefined;

    const event: DecisionStreamEvent = {
      decision,
      toolName: context.toolName,
      arguments: context.arguments,
      reason: result.reason,
      ruleId,
      latencyMs: decision === 'await' ? undefined : durationMs,
      approvalId,
      approver,
      timestamp: context.timestamp,
    };

    try {
      this.logger.streamDecision(event);
    } catch {
      // Stream logging must never break the guard flow.
    }
  }

  private notifyDecisionMade(result: GuardResult, toolName: string): void {
    try {
      const maybePromise = this.onDecisionMade?.({ ...result, toolName });
      if (maybePromise && typeof (maybePromise as any).catch === 'function') {
        (maybePromise as any).catch(() => {});
      }
    } catch {
      // swallow — callback errors must not break guard flow
    }
  }

  /**
   * Emit a webhook event for economic authorization outcomes.
   *
   * Maps economic evaluation results to the appropriate webhook event type:
   * - budget_exceeded → 'budget_exceeded'
   * - approval_required → 'approval_triggered'
   * - budget_warning (>80% utilization on allow) → 'budget_warning'
   * - spend_committed (successful reservation) → 'spend_committed'
   */
  private emitEconomicEvent(
    toolName: string,
    args: Record<string, unknown>,
    econResult: EconomicEvaluationResult,
    economicContext: EconomicContext,
    forceType?: VetoWebhookEventType
  ): void {
    let eventType: VetoWebhookEventType;
    if (forceType) {
      eventType = forceType;
    } else if (econResult.denial?.reason === 'budget_exceeded') {
      eventType = 'budget_exceeded';
    } else if (econResult.denial?.reason === 'approval_required') {
      eventType = 'approval_triggered';
    } else {
      eventType = 'deny';
    }

    const event: VetoWebhookEvent = {
      eventType,
      toolName,
      arguments: args,
      decision: econResult.decision,
      reason: econResult.denial?.reason,
      severity: eventType === 'budget_exceeded' ? 'high' : 'medium',
      timestamp: new Date().toISOString(),
      shadow: this.mode === 'shadow' ? true : undefined,
      economic: {
        cost: economicContext.cost,
        currency: economicContext.currency,
        protocol: economicContext.protocol,
        payer: economicContext.payer,
        budget_spent: econResult.denial?.budget_spent,
        budget_limit: econResult.denial?.budget_limit,
        budget_remaining: econResult.denial?.budget_remaining,
      },
    };

    this.eventWebhookEmitter.emit(event);
  }

  private toGuardResult(result: ValidationResult): GuardResult {
    const metadata = result.metadata;
    const ruleId = this.extractMetadataString(metadata, ['ruleId', 'rule_id']);
    const approvalId = this.extractMetadataString(metadata, ['approvalId', 'approval_id']);
    const severity = this.extractMetadataSeverity(metadata);
    const receipt = this.extractReceiptSummary(metadata?.receipt);

    const decision: GuardResult['decision'] =
      result.decision === 'deny' || result.decision === 'require_approval'
        ? result.decision
        : 'allow';
    const shadowDecision = this.extractMetadataString(metadata, ['shadow_decision']) ?? decision;

    return {
      decision,
      reason: result.reason,
      ruleId,
      severity,
      approvalId,
      shadow: this.mode === 'shadow' ? true : undefined,
      shadowDecision: this.mode === 'shadow' && shadowDecision !== 'allow'
        ? shadowDecision
        : undefined,
      receipt,
    };
  }

  private extractReceiptSummary(value: unknown): ReceiptSummary | undefined {
    if (!value || typeof value !== 'object' || Array.isArray(value)) {
      return undefined;
    }
    const receipt = value as Record<string, unknown>;
    if (
      typeof receipt.receipt_id === 'string' &&
      typeof receipt.receipt_hash === 'string' &&
      typeof receipt.previous_receipt_hash === 'string' &&
      typeof receipt.merkle_root === 'string'
    ) {
      return {
        receipt_id: receipt.receipt_id,
        receipt_hash: receipt.receipt_hash,
        previous_receipt_hash: receipt.previous_receipt_hash,
        merkle_root: receipt.merkle_root,
      };
    }
    return undefined;
  }

  private extractMetadataString(
    metadata: Record<string, unknown> | undefined,
    keys: string[]
  ): string | undefined {
    if (!metadata) return undefined;

    for (const key of keys) {
      const value = metadata[key];

      if (typeof value === 'string' && value.trim().length > 0) {
        return value;
      }

      if (typeof value === 'number' || typeof value === 'boolean') {
        return String(value);
      }
    }

    return undefined;
  }

  private extractMetadataSeverity(
    metadata: Record<string, unknown> | undefined
  ): RuleSeverity | undefined {
    if (!metadata) return undefined;

    const raw =
      metadata.severity
      ?? metadata.ruleSeverity
      ?? metadata.rule_severity;

    if (typeof raw !== 'string') return undefined;

    const normalized = raw.trim().toLowerCase();
    if (
      normalized === 'critical'
      || normalized === 'high'
      || normalized === 'medium'
      || normalized === 'low'
      || normalized === 'info'
    ) {
      return normalized;
    }

    return undefined;
  }

  /**
   * Build history summary for API.
   */
  private buildHistorySummary(
    history: readonly import('../types/config.js').ToolCallHistoryEntry[]
  ): ToolCallHistorySummary[] {
    return history.slice(-10).map((entry) => ({
      tool_name: entry.toolName,
      allowed: entry.validationResult.decision !== 'deny',
      timestamp: entry.timestamp.toISOString(),
    }));
  }

  /**
   * Delay helper.
   */
  private delay(ms: number): Promise<void> {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  private logOutputValidation(
    toolName: string,
    args: Record<string, unknown>,
    outputResult: OutputValidationResult,
    latencyMs: number
  ): void {
    if (!this.cloudClient) {
      return;
    }

    if (
      outputResult.decision !== 'block'
      && outputResult.trace.length === 0
      && outputResult.liftTrace.length === 0
    ) {
      return;
    }

    this.getCloudClient().logDecision({
      tool_name: toolName,
      arguments: args,
      decision: outputResult.decision === 'block' ? 'deny' : 'allow',
      reason: outputResult.reason,
      mode: 'deterministic',
      latency_ms: latencyMs,
      source: 'client',
      context: {
        output_validation: true,
        lifted_output_rules: outputResult.liftTrace,
      },
      redactions: outputResult.trace,
      liftTrace: outputResult.liftTrace,
    });
  }

  private async validateOutputOrThrow(
    toolName: string,
    args: Record<string, unknown>,
    output: unknown
  ): Promise<unknown> {
    const startedAt = Date.now();
    const outputResult = await this.validateOutputAsync(toolName, output, {
      arguments: args,
      custom: this.customContext,
    });
    const latencyMs = Date.now() - startedAt;
    this.logOutputValidation(toolName, args, outputResult, latencyMs);
    if (outputResult.decision === 'block') {
      if (this.mode === 'log' || this.mode === 'shadow') {
        this.logger.warn(
          this.mode === 'shadow'
            ? '[shadow] Tool output would be blocked'
            : 'Tool output would be blocked (log mode)',
          {
            tool: toolName,
            reason: outputResult.reason,
          }
        );
        return output;
      }

      throw new Error(outputResult.reason ?? `Tool output blocked for ${toolName}`);
    }
    return outputResult.output;
  }


  /**
   * Wrap tools with Veto validation (provider-agnostic).
   *
   * This method accepts tools of any type and returns them with the same type,
   * but with Veto validation injected into the execution function.
   * Works with LangChain tools, custom tools, or any tool that has a callable function.
   *
   * @param tools - Array of tools to wrap (LangChain, custom, etc.)
   * @returns The same tools with Veto validation injected
   *
   * @example
   * ```typescript
   * import { createAgent, tool } from 'langchain';
   * import { Veto } from 'veto-sdk';
   *
   * const tools = [
   *   tool(({ query }) => `Results for: ${query}`, {
   *     name: 'search',
   *     schema: z.object({ query: z.string() }),
   *   }),
   * ];
   *
   * const veto = await Veto.init();
   * const wrappedTools = veto.wrap(tools);
   *
   * const agent = createAgent({
   *   model: 'openai:gpt-5.4',
   *   tools: wrappedTools, // Same type as input!
   * });
   * ```
   */
  wrap<T extends NamedTool>(tools: T[]): T[] {
    return tools.map((tool) => this.wrapTool(tool));
  }

  private static extractInvocationHeaders(...values: unknown[]): unknown {
    for (const value of values) {
      const headers = Veto.readNestedValue(value, ['headers']);
      if (headers !== undefined) {
        return headers;
      }
    }
    return undefined;
  }

  /**
   * Wrap a single tool with Veto validation (provider-agnostic).
   *
   * @param tool - The tool to wrap
   * @returns The same tool with Veto validation injected
   */
  wrapTool<T extends NamedTool>(tool: T): T {
    return wrapToolFunctions(tool, {
      onlyRecords: this.onlyRecords,
      logger: this.logger,
      // A server takes plain values under "args", but no list in place of the arguments.
      needsNames: (toolName, values) => (
        this.validationMode === 'local' ? readsArgumentNames(this.getRulesForTool(toolName)) : Array.isArray(values)
      ),
      check: async ({ toolName, arguments: input, passed, progress, inner, readCall }) => {
        // The server has just answered about the same values with their names.
        const callId = generateToolCallId();
        if (inner?.hasLostNames && inner.hasOnlyKnownValues && this.validationMode !== 'local') {
          return {
            callId,
            arguments: input,
            isCurrent: () => true,
            checkOutput: (output) => this.validateOutputOrThrow(toolName, input, output),
          };
        }
        return await this.approveCall({
          id: callId,
          name: toolName,
          arguments: input,
          headers: Veto.extractInvocationHeaders(...passed),
          readCall,
          inner,
          progress,
        });
      },
    });
  }

  /** Checks a call that Veto runs itself. Throws when it's denied. */
  private async approveCall(call: ToolCall): Promise<ApprovedCall> {
    const result = await this.validateToolCall(call);
    if (!result.allowed) {
      throw new ToolCallDeniedError(
        call.name,
        result.originalCall.id || '',
        result.validationResult,
        result.validationResult.metadata?.denial as DenialDetails | undefined
      );
    }

    const finalArgs = result.finalArguments ?? call.arguments;
    return {
      callId: result.originalCall.id,
      arguments: finalArgs,
      isCurrent: result.aggregatedResult.isCurrent,
      checkOutput: (output) => this.validateOutputOrThrow(call.name, result.aggregatedResult.filledArguments, output),
    };
  }

  /** @internal Lets rules use a tool's key in a tool set next to its own name. */
  addToolKey(toolName: string, key: string): void {
    this.toolNames.add(toolName, key);
  }

  /**
   * Wrap MCP tools with Veto validation.
   *
   * Returns a wrapped `callTool` function that validates arguments before
   * forwarding to the real MCP server. The original MCP tool definitions
   * are returned unmodified (pass them to the AI model as-is).
   *
   * @param tools - Array of MCP tool definitions from the server
   * @param serverClient - MCP server client with `callTool` method
   * @returns Object with `tools` (original definitions) and `callTool` (validated caller)
   *
   * @example
   * ```typescript
   * import { Veto } from 'veto-sdk';
   *
   * const veto = await Veto.init();
   * const mcpTools = await mcpServer.listTools();
   *
   * const { tools, callTool } = veto.wrapMCPTools(mcpTools, mcpServer);
   *
   * // Pass `tools` to the AI model
   * // Use `callTool` instead of `mcpServer.callTool`
   * const result = await callTool({ name: 'read_file', arguments: { path: '/etc/passwd' } });
   * ```
   */
  wrapMCPTools(
    tools: MCPTool[],
    serverClient: MCPServerClient
  ): {
    tools: MCPTool[];
    callTool: (args: { name: string; arguments?: Record<string, unknown>; headers?: unknown }) => Promise<MCPToolResult>;
  } {
    const toolDefs = tools.map((tool) => this.fromMcpTool(tool));

    // Register tool definitions for cloud mode
    if (this.validationMode === 'cloud') {
      this.registerTools(
        toolDefs.map((t) => ({
          name: t.name,
          description: t.description,
          parameters: Object.entries(t.inputSchema.properties ?? {}).map(
            ([name, prop]) => ({
              name,
              type: (prop as Record<string, unknown>).type as string ?? 'string',
              description: (prop as Record<string, unknown>).description as string | undefined,
              required: t.inputSchema.required?.includes(name) ?? false,
            })
          ),
        }))
      ).catch(() => {});
    }

    // eslint-disable-next-line @typescript-eslint/no-this-alias
    const veto = this;

    const callTool = async (args: {
      name: string;
      arguments?: Record<string, unknown>;
      headers?: unknown;
    }): Promise<MCPToolResult> => {
      const { name } = args;
      const callArgs = args.arguments ?? {};

      const approved = await veto.approveCall({
        id: generateToolCallId(),
        name,
        arguments: callArgs,
        headers: args.headers ?? Veto.extractInvocationHeaders(callArgs),
      });
      if (!approved.isCurrent()) throw denyLateChange(name, approved.callId);

      const executionResult = await serverClient.callTool({ name, arguments: approved.arguments });
      return await approved.checkOutput(executionResult) as MCPToolResult;
    };

    this.logger.debug('MCP tools wrapped', { count: tools.length });
    return { tools, callTool };
  }

  /**
   * Validate a tool call through the interceptor pipeline.
   *
   * Used internally by `wrap()` and by framework integrations
   * (Vercel AI SDK, LangChain) to validate tool calls against
   * configured rules and policies.
   */
  async validateToolCall(call: ToolCall): Promise<InterceptionResult> {
    const normalizedCall: ToolCall = {
      ...call,
      id: call.id || generateToolCallId(),
    };

    try {
      return await this.interceptor.intercept(normalizedCall);
    } catch (error) {
      if (error instanceof BudgetExceededError) {
        this.eventWebhookEmitter.emit({
          eventType: 'budget_exceeded',
          toolName: normalizedCall.name,
          arguments: normalizedCall.arguments,
          decision: 'deny',
          reason: error.message,
          severity: 'high',
          timestamp: new Date().toISOString(),
        });
      }
      throw error;
    }
  }

  /**
   * Validate and transform tool output against configured output rules.
   */
  validateOutput(
    toolName: string,
    output: unknown,
    context: {
      arguments?: Record<string, unknown>;
      custom?: Record<string, unknown>;
      now?: Date;
      nowMs?: number;
    } = {}
  ): OutputValidationResult {
    const reason = this.rulesLoadError ?? this.remoteOutputProblemsByTool.get(toolName);
    if (reason && !this.onlyRecords) {
      return createBlockedOutput(reason);
    }

    return this.outputValidator.validate(toolName, output, {
      arguments: context.arguments,
      custom: context.custom ?? this.customContext,
      now: context.now,
      nowMs: context.nowMs,
    });
  }

  async validateOutputAsync(
    toolName: string,
    output: unknown,
    context: {
      arguments?: Record<string, unknown>;
      custom?: Record<string, unknown>;
      now?: Date;
      nowMs?: number;
    } = {}
  ): Promise<OutputValidationResult> {
    const outputContext = {
      arguments: context.arguments,
      custom: context.custom ?? this.customContext,
      now: context.now,
      nowMs: context.nowMs,
    };
    const syncResult = this.validateOutput(toolName, output, outputContext);
    if (syncResult.decision === 'block' || !this.semanticOutputValidator) {
      return syncResult;
    }

    return await this.semanticOutputValidator.validate(toolName, syncResult, outputContext);
  }

  isCloudReady(): boolean {
    return typeof this.cloudConfig?.apiKey === 'string' && this.cloudConfig.apiKey.trim().length > 0;
  }

  getRuntimeInfo(): VetoRuntimeInfo {
    return {
      configDir: this.configDir,
      mode: this.mode,
      validationMode: this.validationMode,
      startupMode: this.startupMode,
      cloudReady: this.isCloudReady(),
      rulesLoadError: this.rulesLoadError,
    };
  }

  async waitForApproval(
    approvalId: string,
    options?: ApprovalPollOptions
  ): Promise<ApprovalData> {
    return await this.getCloudClient().pollApproval(approvalId, options ?? this.approvalPollOptions);
  }

  logToolExecution(
    toolName: string,
    args: Record<string, unknown>,
    result: unknown,
    context?: {
      toolCallId?: string;
      sessionId?: string;
      agentId?: string;
      error?: unknown;
    }
  ): void {
    const metadata: Record<string, unknown> = {
      source: 'tool_execution',
    };

    if (context?.toolCallId) metadata.toolCallId = context.toolCallId;
    if (context?.sessionId) metadata.sessionId = context.sessionId;
    if (context?.agentId) metadata.agentId = context.agentId;
    if (result !== undefined) metadata.executionResult = result;
    if (context?.error !== undefined) {
      metadata.executionError = context.error instanceof Error
        ? { name: context.error.name, message: context.error.message }
        : String(context.error);
    }

    this.historyTracker.record(toolName, args, {
      decision: 'allow',
      reason: context?.error === undefined ? 'Tool execution completed' : 'Tool execution failed',
      metadata,
    });
  }

  /**
   * Run a standalone guard check without wrapping or executing a tool.
   *
   * Unlike interceptor execution, this returns raw validation outcomes in log/shadow mode.
   */
  async validate(
    toolName: string,
    args: Record<string, unknown>,
    context: GuardContext = {}
  ): Promise<GuardResult> {
    return this.guard(toolName, args, context);
  }

  async enforce(
    toolName: string,
    args: Record<string, unknown>,
    context: GuardContext = {}
  ): Promise<GuardResult> {
    return this.guard(toolName, args, context);
  }

  async guard(
    toolName: string,
    args: Record<string, unknown>,
    context: GuardContext = {}
  ): Promise<GuardResult> {
    // Economic pre-checks: payer validation and cost validation run BEFORE
    // behavioral rules. Budget reservation happens AFTER behavioral rules
    // to avoid the TOCTOU double-spend (check then reserve race).
    if (this.economicEvaluator && context.economic) {
      const econResult = this.economicEvaluator.evaluate(context.economic);
      if (econResult.decision !== 'allow') {
        this.logger.warn('Economic authorization denied', {
          toolName,
          decision: econResult.decision,
          reason: econResult.denial?.reason,
          cost: context.economic.cost,
          protocol: context.economic.protocol,
        });
        this.emitEconomicEvent(toolName, args, econResult, context.economic);
        const result: GuardResult = {
          decision: this.mode === 'shadow' ? 'allow' : econResult.decision,
          reason: econResult.denial
            ? `Economic: ${econResult.denial.reason}`
            : 'Economic authorization denied',
          economicDenial: econResult.denial,
          shadow: this.mode === 'shadow' ? true : undefined,
          shadowDecision: this.mode === 'shadow' ? econResult.decision : undefined,
        };
        this.notifyDecisionMade(result, toolName);
        return result;
      }
    }

    // If economic evaluator is configured and can resolve cost from args
    // (no explicit EconomicContext provided, but cost_extraction is configured)
    let implicitEconomicContext: EconomicContext | undefined;
    if (this.economicEvaluator && !context.economic) {
      const unreadableCost = this.onlyRecords ? undefined : this.economicEvaluator.describeUnreadableCost(toolName, args);
      const resolvedCost = unreadableCost ? NaN : this.economicEvaluator.resolveCost(toolName, args);
      if (resolvedCost !== undefined && resolvedCost !== 0) {
        implicitEconomicContext = {
          cost: resolvedCost,
          currency: 'USD', // Default currency for implicit extraction
          protocol: 'custom',
        };
        const econResult = this.economicEvaluator.evaluate(implicitEconomicContext);
        if (econResult.decision !== 'allow') {
          this.logger.warn('Economic authorization denied (implicit cost)', {
            toolName,
            decision: econResult.decision,
            reason: econResult.denial?.reason,
            cost: resolvedCost,
          });
          this.emitEconomicEvent(toolName, args, econResult, implicitEconomicContext);
          const result: GuardResult = {
            decision: this.mode === 'shadow' ? 'allow' : econResult.decision,
            reason: econResult.denial
              ? `Economic: ${econResult.denial.reason}${unreadableCost ? ` (${unreadableCost})` : ''}`
              : 'Economic authorization denied',
            economicDenial: econResult.denial,
            shadow: this.mode === 'shadow' ? true : undefined,
            shadowDecision: this.mode === 'shadow' ? econResult.decision : undefined,
          };
          this.notifyDecisionMade(result, toolName);
          return result;
        }
      }
    }

    const customContext: Record<string, unknown> = {
      ...(context.custom ?? {}),
    };

    if (context.market) {
      if (customContext.market !== undefined) {
        this.logger.debug('Guard context override applied', { key: 'market' });
      }
      customContext.market = context.market;
    }
    if (context.budget) {
      if (customContext.budget !== undefined) {
        this.logger.debug('Guard context override applied', { key: 'budget' });
      }
      customContext.budget = context.budget;
    }
    if (context.portfolio) {
      if (customContext.portfolio !== undefined) {
        this.logger.debug('Guard context override applied', { key: 'portfolio' });
      }
      customContext.portfolio = context.portfolio;
    }

    const validationContext: ValidationContext = {
      toolName,
      arguments: args,
      callId: generateToolCallId(),
      timestamp: new Date(),
      callHistory: this.historyTracker.getAll(),
      sessionId: context.sessionId ?? this.sessionId,
      agentId: context.agentId ?? this.agentId,
      userId: context.userId ?? this.userId,
      role: context.role ?? this.role,
      custom: Object.keys(customContext).length > 0 ? customContext : undefined,
      source: 'guard',
    };

    const aggregatedResult = await this.validationEngine.validate(validationContext);
    const validationResult = aggregatedResult.finalResult;

    this.emitDecisionEvent(validationContext, validationResult);
    this.streamDecisionRow(
      validationContext,
      validationResult,
      aggregatedResult.totalDurationMs,
    );
    this.logClientDecision(
      validationContext,
      validationResult,
      aggregatedResult.totalDurationMs
    );

    // If behavioral rules allow and economic context exists, reserve budget.
    // Skip reservation in shadow mode — shadow should never deduct real budget.
    const behavioralResult = this.toGuardResult(validationResult);
    const effectiveEconomic = context.economic ?? implicitEconomicContext;
    if (
      behavioralResult.decision === 'allow'
      && this.economicEvaluator
      && effectiveEconomic
      && effectiveEconomic.cost > 0
      && this.mode !== 'shadow'
    ) {
      const reserveResult = this.economicEvaluator.reserveBudget(
        effectiveEconomic.cost,
        effectiveEconomic.currency,
      );
      if (reserveResult.decision !== 'allow') {
        this.emitEconomicEvent(toolName, args, reserveResult, effectiveEconomic);
        const econDenialResult: ValidationResult = {
          ...validationResult,
          decision: reserveResult.decision === 'deny' ? 'deny' : validationResult.decision,
          reason: reserveResult.denial
            ? `Economic: ${reserveResult.denial.reason}`
            : 'Budget reservation failed',
        };
        // Record the FINAL decision (economic denial), not the behavioral allow
        this.historyTracker.record(toolName, args, econDenialResult, aggregatedResult.totalDurationMs);
        const result: GuardResult = {
          ...behavioralResult,
          decision: reserveResult.decision,
          reason: econDenialResult.reason,
          economicDenial: reserveResult.denial,
        };
        this.notifyDecisionMade(result, toolName);
        return result;
      }
      // Emit spend_committed event on successful reservation
      this.emitEconomicEvent(toolName, args, reserveResult, effectiveEconomic, 'spend_committed');
    }

    // Record history AFTER economic check so audit log reflects the actual outcome
    this.historyTracker.record(
      toolName,
      args,
      validationResult,
      aggregatedResult.totalDurationMs
    );

    this.notifyDecisionMade(behavioralResult, toolName);
    return behavioralResult;
  }



  /**
   * Cache an approval preference for a tool.
   *
   * When set, subsequent require_approval decisions for this tool
   * are auto-resolved from the cache without polling the server.
   *
   * @param toolName - The tool to set the preference for
   * @param preference - 'approve_all' or 'deny_all'
   */
  setApprovalPreference(
    toolName: string,
    preference: 'approve_all' | 'deny_all'
  ): void {
    this.approvalPreferences.set(toolName, preference);
    this.logger.info('Approval preference set', {
      tool: toolName,
      preference,
    });
  }

  /**
   * Clear cached approval preferences.
   *
   * @param toolName - If provided, clear only for this tool. Otherwise clear all.
   */
  clearApprovalPreferences(toolName?: string): void {
    if (toolName) {
      this.approvalPreferences.delete(toolName);
    } else {
      this.approvalPreferences.clear();
    }
  }

  /**
   * Get the cached approval preference for a tool, if any.
   */
  getApprovalPreference(
    toolName: string
  ): 'approve_all' | 'deny_all' | undefined {
    return this.approvalPreferences.get(toolName);
  }

  /**
   * Register tool schemas with Veto Cloud for dashboard policy configuration.
   * No-op if not in cloud mode or if registrations array is empty.
   */
  async registerTools(registrations: CloudToolRegistration[]): Promise<void> {
    if (this.validationMode !== 'cloud' || registrations.length === 0) return;
    try {
      await this.getCloudClient().registerTools(registrations);
    } catch {
      this.logger.debug('Cloud tool registration failed (best-effort)');
    }
  }

  async refreshRules(): Promise<void> {
    if (!this.cloudClient) {
      throw new Error('No cloud client configured');
    }

    const previousError = this.rulesLoadError;
    this.rulesState = Veto.checkAndIndexCloudRules(await this.cloudClient.fetchPolicies());
    this.compiledExpressionCache.clear();
    if (this.rulesLoadError !== previousError) this.reportRules();

    this.logger.info('Cloud rules refreshed', {
      rulesLoaded: this.rulesState.allRules.length,
      outputRulesLoaded: this.rulesState.allOutputRules.length,
    });
  }

  async reloadLocalRules(): Promise<void> {
    if (this.validationMode !== 'local' || !this.localRulesDir) {
      throw new Error('No local rules configured');
    }

    const { loadRuleFiles } = await Veto.loadRuleFilesModule();
    const rules = await Veto.loadRules(
      this.localRulesDir,
      this.localRulesRecursive,
      this.logger,
      loadRuleFiles
    );

    this.rulesState = rules.state;
    this.localSourceFiles = rules.sourceFiles;
    this.compiledExpressionCache.clear();
    this.reportRules();

    this.logger.info('Local rules reloaded', {
      rulesLoaded: this.rulesState.allRules.length,
      outputRulesLoaded: this.rulesState.allOutputRules.length,
      sourceFiles: this.localSourceFiles.length,
    });
  }

  private setRefreshInterval(refreshIntervalMs?: number): void {
    if (this.refreshIntervalId) {
      clearInterval(this.refreshIntervalId);
      this.refreshIntervalId = null;
    }

    if (!refreshIntervalMs || refreshIntervalMs <= 0) {
      return;
    }

    this.refreshIntervalId = setInterval(() => {
      void this.refreshRules().catch((error) => {
        this.logger.warn('Failed to refresh cloud policies', {
          error: error instanceof Error ? error.message : String(error),
        });
      });
    }, refreshIntervalMs);
    if (typeof this.refreshIntervalId === 'object' && this.refreshIntervalId !== null && 'unref' in this.refreshIntervalId) {
      (this.refreshIntervalId as NodeJS.Timeout).unref();
    }
  }

  /**
   * Get history statistics.
   */
  getHistoryStats(): HistoryStats {
    return this.historyTracker.getStats();
  }

  /**
   * Export decision history as JSON or CSV.
   */
  exportDecisions(format: DecisionExportFormat = 'json'): string {
    return this.historyTracker.exportDecisions(format);
  }

  /**
   * Clear call history.
   */
  clearHistory(): void {
    this.historyTracker.clear();
    this.sequenceMemory.clear();
  }

  getBudgetStatus(): BudgetStatus | null {
    return this.budgetTracker?.getStatus() ?? null;
  }

  resetBudget(): void {
    this.budgetTracker?.reset();
  }

  /**
   * Get current economic budget status for a scope.
   * Returns null if no economic policy is configured.
   */
  getEconomicBudgetStatus(scope: BudgetScope = 'session'): EconomicBudgetStatus | null {
    return this.economicBudgetEngine?.getStatus(scope) ?? null;
  }

  /**
   * Reset economic budget for a scope.
   */
  resetEconomicBudget(scope: BudgetScope = 'session'): void {
    this.economicBudgetEngine?.reset(scope);
  }

  dispose(): void {
    if (this.refreshIntervalId) {
      clearInterval(this.refreshIntervalId);
      this.refreshIntervalId = null;
    }
  }

  /** Await pending async audit log writes. Call before reading the log in tests or on shutdown. */
  async flushAuditLog(): Promise<void> {
    await this.historyTracker.flushAuditLog();
  }
}

// Re-export error classes
export { ToolCallDeniedError };
export { BudgetExceededError };
