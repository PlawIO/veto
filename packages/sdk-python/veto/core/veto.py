"""
Main Veto guardrail class.

This is the primary entry point for using Veto. It wraps tools with validation
that is handled by the Veto Cloud API.
"""

from typing import (
    Any,
    Mapping,
    Callable,
    Literal,
    Optional,
    Sequence,
    TypeVar,
    Union,
    Awaitable,
    Protocol,
    cast,
    overload,
    runtime_checkable,
)
from dataclasses import dataclass, field, replace
import difflib
import os
import inspect
import math
import sys
from datetime import datetime
from pathlib import Path

from veto.types.tool import ToolDefinition, ToolCall
from veto.types.config import (
    DecisionExportFormat,
    LogLevel,
    StreamLogMode,
    ToolCallHistoryEntry,
    Validator,
    NamedValidator,
    ValidationContext,
    ValidationResult,
)
from veto.utils.logger import (
    DecisionStreamDecision,
    DecisionStreamEvent,
    Logger,
    create_logger,
    is_decision_stream_logger,
    parse_env_log_setting,
)
from veto.utils.id import generate_tool_call_id
from veto.core.passed_arguments import PassedArguments, WatchedArguments
from veto.core.validator import ApprovedResult, ValidationEngine, ValidationEngineOptions
from veto.core.history import HistoryTracker, HistoryTrackerOptions, HistoryStats
from veto.core.sequence_memory import SequenceMemory
from veto.core.tool_functions import (
    ApprovedCall,
    UncheckableToolError,
    describe_call_problem,
    get_name_in_dict,
    get_tool_name,
    is_tool_set,
    list_tools,
    wrap_tool_functions,
)
from veto.core.interceptor import (
    Interceptor,
    InterceptorOptions,
    InterceptionResult,
    ToolCallDeniedError,
    DenialDetails,
    deny_late_change,
)
from veto.core.output_validator import (
    OutputValidationResult,
    OutputValidator,
    OutputValidatorOptions,
)
from veto.core.events import (
    EventWebhookConfig,
    EventWebhookEmitter,
    WebhookEvent,
    WebhookEventType,
    parse_event_webhook_config,
)
from veto.cloud.client import (
    DEFAULT_BASE_URL,
    VetoCloudClient,
    VetoCloudConfig,
    ApprovalTimeoutError,
)
from veto.cloud.types import ToolRegistration, ToolParameter, ApprovalPollOptions
from veto.cloud.policy_cache import PolicyCache
from veto.receipts import (
    DecisionOutcome,
    ReceiptSummary,
    append_receipt,
    build_decision_receipt,
    hash_canonical,
    load_last_receipt,
    receipt_summary,
)
from veto.deterministic.validator import needs_server, validate_deterministic
from veto.deterministic.types import LocalValidationResult
from veto.custom import CustomClient
from veto.economic import (
    BudgetScope,
    EconomicBudgetStatus,
    EconomicContext,
    EconomicDenialDetails,
    EconomicEvaluator,
    EconomicProtocol,
    LocalBudgetEngine,
    parse_economic_budget_configs,
)
from veto.kernel import KernelClient
from veto.kernel.types import KernelResponse
from veto.providers.adapters import from_mcp
from veto.providers.types import MCPTool, MCPToolCallArgs
from veto.rules.condition_evaluator import (
    evaluate_condition_collections,
    evaluate_sequence_constraints,
    rule_applies_to_agent,
)
from veto.rules.feed_provider import FeedProvider
from veto.rules.rule_files import (
    LoadedRuleFiles,
    UnusableConfigError,
    describe_unapplied_budget,
    display_path,
    find_config_problems,
    load_rule_files,
    locate_rules,
    read_config_file,
)
from veto.rules.rule_problems import (
    describe_load_error,
    describe_match,
    find_rule_problems,
    keep_usable_rules,
    report_load_error,
)
from veto.utils.plain import to_plain


# Veto operating mode
VetoMode = Literal["strict", "log", "shadow"]
ValidationMode = Literal["cloud", "local", "kernel", "custom", "api"]

# The modes where a server holds the rules, so this machine needs none.
_SERVER_MODES = ("cloud", "api")

_RULE_VALIDATOR = "veto-rule-validator"

EMPTY_API_KEY_PROBLEM = (
    "api_key was passed, but it's empty. Check the variable it comes from, "
    "or leave api_key out if you don't use Veto Cloud."
)

_BUNDLE_KEYS = ("rules", "output_rules", "economic", "version", "name", "description")


def suggest_name(name: str, known: Sequence[str]) -> str:
    """Ends a message about a name Veto doesn't know with the one that was probably meant."""
    closest = difflib.get_close_matches(name, known, n=1)
    return f'Did you mean "{closest[0]}"?' if closest else f"Use {', '.join(known[:-1])} or {known[-1]}."


# Wrapped handler function type
WrappedHandler = Callable[[dict[str, Any]], Awaitable[Any]]

GuardSeverity = Literal["critical", "high", "medium", "low", "info"]


@dataclass
class WrappedTools:
    """Result of wrapping tools with Veto."""

    definitions: list[ToolDefinition]
    implementations: dict[str, WrappedHandler]


@dataclass
class WrappedMCPTools:
    """Result of wrapping MCP server tools with Veto validation."""

    tools: list[MCPTool]
    call_tool: Callable[[MCPToolCallArgs | dict[str, Any]], Awaitable[Any]]


def _takes_name_and_arguments(call_tool: Callable[..., Any]) -> bool:
    """Whether this is how the ``mcp`` package calls a tool. Other clients get one object."""
    try:
        return "arguments" in inspect.signature(call_tool).parameters
    except (TypeError, ValueError):
        return False


@dataclass
class GuardResult:
    """Standalone validation result returned by ``guard()``."""

    decision: Literal["allow", "deny", "require_approval"]
    reason: Optional[str] = None
    rule_id: Optional[str] = None
    severity: Optional[GuardSeverity] = None
    approval_id: Optional[str] = None
    shadow: Optional[bool] = None
    shadow_decision: Optional[str] = None
    economic_denial: Optional[EconomicDenialDetails] = None
    receipt: Optional[ReceiptSummary] = None

    @property
    def economicDenial(self) -> Optional[EconomicDenialDetails]:
        """TypeScript-style alias for parity with JS examples."""
        return self.economic_denial


@dataclass
class LoadedOutputRulesState:
    all_output_rules: list[dict[str, Any]]
    output_rules_by_tool: dict[str, list[dict[str, Any]]]
    global_output_rules: list[dict[str, Any]]


@dataclass
class LoadedRulesState:
    all_rules: list[dict[str, Any]]
    rules_by_tool: dict[str, list[dict[str, Any]]]
    global_rules: list[dict[str, Any]]
    economic_policy: Optional[dict[str, Any]] = None
    # One sentence for each rule, file or folder that can't be used.
    problems: list[str] = field(default_factory=list)
    # The same for veto.config.yaml and for files without output rules.
    # Veto Cloud holds the rules for calls, so there they don't matter.
    input_problems: list[str] = field(default_factory=list)
    # The same for rules that only Veto's own engine can't apply.
    local_problems: list[str] = field(default_factory=list)
    # Says why there was no rule file to read. Fine only when a server holds the rules.
    no_rule_files: Optional[str] = None


@dataclass
class VetoOptions:
    """Options for creating a Veto instance."""

    # API key for Veto Cloud (can also use VETO_API_KEY env var)
    api_key: Optional[str] = None
    # Base URL for Veto Cloud API
    base_url: Optional[str] = None
    # Operating mode: "strict" blocks denied calls, "log" only logs
    mode: Optional[VetoMode] = None
    # Log level for Veto operations
    log_level: Optional[LogLevel] = None
    # Decision stream formatting mode when log_level is set to "stream"
    stream_mode: Optional[StreamLogMode] = None
    # Optional session ID for tracking
    session_id: Optional[str] = None
    # Optional agent ID for tracking
    agent_id: Optional[str] = None
    # Optional user ID for tracking
    user_id: Optional[str] = None
    # Optional role for tracking
    role: Optional[str] = None
    # Path to veto directory (contains veto.config.yaml and rules/)
    config_dir: Optional[str] = None
    # Validation mode: "local" checks calls on this machine, and "cloud" on a server.
    # Without one, an API key or a base URL selects "cloud"; with neither, calls are refused.
    validation_mode: Optional[ValidationMode] = None
    # Additional validators to run (in addition to cloud validation)
    validators: Optional[list[Union[Validator, NamedValidator]]] = None
    # API timeout in milliseconds
    timeout: Optional[int] = None
    # Number of retries for API calls
    retries: Optional[int] = None
    # Callback fired when a tool call requires human approval
    on_approval_required: Optional[Callable[..., Any]] = None
    # Seconds between approval poll requests (default: 2.0)
    approval_poll_interval: Optional[float] = None
    # Max seconds to wait for approval resolution (default: 300.0)
    approval_timeout: Optional[float] = None
    # Optional local feed provider for feed-/pipeline-backed rule conditions
    feed_provider: Optional[FeedProvider] = None
    # Optional economic authorization policy.
    economic_policy: Optional[dict[str, Any]] = None
    # Optional kernel/custom clients for local model-backed validation.
    kernel_client: Optional[Any] = None
    custom_client: Optional[Any] = None
    kernel_config: Optional[dict[str, Any]] = None
    custom_config: Optional[dict[str, Any]] = None
    # Optional NDJSON receipt store for local SDK decisions.
    receipt_store: Optional[str] = None


@runtime_checkable
class ToolLike(Protocol):
    """Protocol for tool-like objects."""

    name: str


T = TypeVar("T")


class Veto:
    """
    Veto - A guardrail system for AI agent tool calls.

    Veto wraps your tools and validates every call against policies managed
    in the Veto Cloud. Policies are auto-generated from your tool signatures
    and can be configured with constraints through the cloud dashboard.

    Example:
        >>> from veto import Veto
        >>>
        >>> # Initialize Veto (uses VETO_API_KEY env var)
        >>> veto = await Veto.init()
        >>>
        >>> # Wrap your tools (auto-registers with cloud)
        >>> wrapped_tools = veto.wrap(my_tools)
        >>>
        >>> # Pass to AI provider, validation is automatic
    """

    @staticmethod
    def _parse_mode(value: Optional[str]) -> Optional[VetoMode]:
        if value in ("strict", "log", "shadow"):
            return cast(VetoMode, value)
        return None

    def __init__(
        self,
        options: VetoOptions,
        logger: Logger,
        cloud_client: VetoCloudClient,
        rules: LoadedRulesState,
        output_rules: LoadedOutputRulesState,
        validation_mode: ValidationMode,
        event_webhook_config: Optional[EventWebhookConfig],
    ):
        self._logger = logger
        self._mode: VetoMode = options.mode or "strict"
        self._resolved_log_level: LogLevel = options.log_level or "info"
        self._validation_mode: ValidationMode = validation_mode
        self._cloud_client = cloud_client
        self._rules = rules
        self._output_rules = output_rules
        self._event_webhook_emitter = EventWebhookEmitter(
            event_webhook_config,
            self._logger,
        )
        self._feed_provider = options.feed_provider
        self._economic_policy = (
            dict(options.economic_policy)
            if isinstance(options.economic_policy, dict)
            else rules.economic_policy
        )
        self._economic_budget_engine: Optional[LocalBudgetEngine] = None
        self._economic_evaluator: Optional[EconomicEvaluator] = None
        self._init_economic_evaluator()
        self._kernel_client = options.kernel_client
        self._custom_client = options.custom_client
        self._kernel_config = options.kernel_config
        self._custom_config = options.custom_config
        self._receipt_store = (
            Path(options.receipt_store).resolve()
            if options.receipt_store
            else None
        )
        self._custom_config_error: Optional[str] = None
        if self._validation_mode == "custom":
            if not isinstance(self._custom_config, dict) or not self._custom_config.get("provider"):
                self._custom_config_error = (
                    "Missing custom.provider for custom validation. Set custom.provider "
                    "in veto.config.yaml."
                )
            elif not self._custom_config.get("model"):
                provider = self._custom_config.get("provider")
                self._custom_config_error = (
                    f"Missing custom.model for custom provider {provider}. "
                    "Set custom.model in veto.config.yaml."
                )

        # Approval options
        self._on_approval_required = options.on_approval_required
        self._approval_poll_options = ApprovalPollOptions(
            poll_interval=options.approval_poll_interval or 2.0,
            timeout=options.approval_timeout or 300.0,
        )

        # Approval preference cache: tool_name -> "approve_all" | "deny_all"
        self._approval_preferences: dict[str, str] = {}

        #: What else rules may call a tool in a dict of tools, by the name its calls have.
        self._other_names: dict[str, set[str]] = {}

        # Resolve tracking options
        self._session_id = options.session_id or os.environ.get("VETO_SESSION_ID")
        self._agent_id = options.agent_id or os.environ.get("VETO_AGENT_ID")
        self._user_id = options.user_id or os.environ.get("VETO_USER_ID")
        self._role = options.role or os.environ.get("VETO_ROLE")

        self._logger.info(
            "Veto configuration loaded",
            {
                "mode": self._mode,
                "validation_mode": self._validation_mode,
                "base_url": (
                    cloud_client._base_url if validation_mode in _SERVER_MODES else None
                ),
                "rules_loaded": len(rules.all_rules),
                "output_rules_loaded": len(output_rules.all_output_rules),
                "economic_enabled": self._economic_evaluator is not None,
            },
        )

        self._rules_load_error = describe_load_error(self._get_rule_problems())

        # Initialize validation engine
        default_decision = "allow"
        self._validation_engine = ValidationEngine(
            ValidationEngineOptions(
                logger=self._logger,
                default_decision=default_decision,
                rule_validator=_RULE_VALIDATOR,
                only_records=self._only_records,
                get_tool_names=self._get_tool_names,
            )
        )

        def with_plain_arguments(ctx: ValidationContext) -> ValidationContext:
            return replace(ctx, arguments=to_plain(ctx.arguments))

        def refuse_first(ctx: ValidationContext) -> ValidationResult:
            refusal = (
                None if self._only_records else self._refuse_uncheckable(with_plain_arguments(ctx))
            )
            return refusal or ValidationResult(decision="allow")

        self._validation_engine.add_validator(
            NamedValidator(
                name="veto-can-check",
                description=(
                    "Refuses calls the rules can't be used for, "
                    "before any other check can let one through"
                ),
                priority=-sys.maxsize,
                validate=refuse_first,
            )
        )

        # Add the primary rule validator based on validation mode.
        async def validate_with_mode(ctx: ValidationContext) -> ValidationResult:
            ctx = with_plain_arguments(ctx)
            refusal = self._refuse_uncheckable(ctx)
            # In log and shadow mode guard() still gives the answer of the rules that did load.
            goes_on = self._only_records and self._is_guard_evaluation(ctx)
            if refusal is not None and not goes_on:
                return refusal
            result = await self._validate_with_rules(ctx)
            return refusal if refusal is not None and result.decision == "allow" else result

        descriptions = {
            "local": "Validates tool calls via local YAML rules",
            "kernel": "Validates tool calls via local kernel model",
            "custom": "Validates tool calls via a custom LLM provider",
            "cloud": "Validates tool calls via Veto Cloud API",
            "api": "Validates tool calls via external API",
        }
        self._validation_engine.add_validator(
            NamedValidator(
                name=_RULE_VALIDATOR,
                description=descriptions[self._validation_mode],
                priority=50,
                validate=validate_with_mode,
            )
        )

        # Add any additional validators
        if options.validators:
            self._validation_engine.add_validators(options.validators)

        # Initialize history tracker
        self._sequence_memory = SequenceMemory()

        def remember(entry: ToolCallHistoryEntry) -> None:
            for named in self._under_every_name([entry]):
                self._sequence_memory.record(named, self._rules.all_rules, self._feed_provider)

        self._history_tracker = HistoryTracker(
            HistoryTrackerOptions(max_size=100, logger=self._logger, on_add=remember)
        )

        # Initialize interceptor
        self._output_validator = OutputValidator(
            OutputValidatorOptions(
                logger=self._logger,
                get_rules_for_tool=self._get_output_rules_for_tool,
            )
        )

        self._interceptor = Interceptor(
            InterceptorOptions(
                logger=self._logger,
                validation_engine=self._validation_engine,
                history_tracker=self._history_tracker,
                session_id=self._session_id,
                agent_id=self._agent_id,
                user_id=self._user_id,
                role=self._role,
                on_after_validation=self._emit_decision_event,
                output_validator=self._output_validator,
                only_records=self._only_records,
            )
        )

        # Initialize policy cache for client-side deterministic validation
        self._policy_cache = PolicyCache(self._cloud_client)

        self._report_rules()
        self._logger.info("Veto initialized successfully")

    @property
    def rules_load_error(self) -> Optional[str]:
        """Why the rules can't be used, or None when they loaded.

        While this is set, strict mode refuses every tool call with this text as
        the reason. Log and shadow modes run the tools and record the refusal.
        """
        return self._rules_load_error

    @property
    def _only_records(self) -> bool:
        """Log and shadow modes run the tools and only record what strict mode would refuse."""
        return self._mode in ("log", "shadow")

    def _get_rule_problems(self) -> list[str]:
        rules = self._rules
        problems = list(rules.problems)
        if self._validation_mode != "cloud":
            problems = [*rules.input_problems, *problems]
        if self._validation_mode == "local":
            problems.extend(rules.local_problems)
        if rules.no_rule_files is not None and self._validation_mode not in _SERVER_MODES:
            problems.append(rules.no_rule_files)
        return problems

    def _report_rules(self) -> None:
        """Says at startup what the state of the rules means for tool calls."""
        problems = self._get_rule_problems()
        unused = self._rules.input_problems
        if problems:
            report_load_error(problems, self._mode, self._logger)
        elif unused:
            self._logger.warn(
                "Some rules on this machine can't be used. Veto Cloud decides which calls run, "
                f"so that stops nothing, but fix or delete them: {' '.join(unused)}"
            )
        elif (
            self._validation_mode not in _SERVER_MODES
            and not self._rules.all_rules
            and not self._output_rules.all_output_rules
        ):
            self._logger.warn("Veto has no active rules, so no rule will stop a tool call.")

    async def _validate_with_rules(self, context: ValidationContext) -> ValidationResult:
        if self._validation_mode == "local":
            return await self._validate_with_local(context)
        if self._validation_mode == "kernel":
            return await self._validate_with_kernel(context)
        if self._validation_mode == "custom":
            return await self._validate_with_custom(context)
        return await self._validate_with_cloud(context)

    def _refuse_uncheckable(self, context: ValidationContext) -> Optional[ValidationResult]:
        """Refuses a call the rules can't be used for, or records that strict mode would."""
        reason = self._rules_load_error
        metadata: dict[str, Any] = {"source": "local"}
        cause = "it can't be checked"
        if reason is not None:
            metadata["rules_load_error"] = True
            cause = "the rules failed to load"
        else:
            reason = describe_call_problem(context.tool_name, context.arguments)
        if reason is None:
            return None

        details = {"tool": context.tool_name, "reason": reason}
        if self._only_records:
            if self._mode == "shadow":
                recorded = self._apply_shadow_mode_override(context, "deny", reason, metadata)
                # Whoever calls guard() acts on its decision, and this call may run.
                return replace(recorded, decision="allow") if self._is_guard_evaluation(context) else recorded

            self._logger.warn(f"Tool call would be blocked because {cause} (log mode)", details)
            return ValidationResult(
                decision="allow",
                reason=f"[LOG MODE] Would block: {reason}",
                metadata={**metadata, "blocked_in_strict_mode": True},
            )

        self._logger.warn(f"Tool call blocked because {cause}", details)
        return ValidationResult(decision="deny", reason=reason, metadata=metadata)

    def _init_economic_evaluator(self) -> None:
        if not isinstance(self._economic_policy, dict):
            return

        budgets = parse_economic_budget_configs(self._economic_policy.get("budgets"))
        if not budgets:
            return

        budget_engine = LocalBudgetEngine(budgets=budgets, logger=self._logger)
        self._economic_budget_engine = budget_engine
        self._economic_evaluator = EconomicEvaluator(
            policy=self._economic_policy,
            budget_engine=budget_engine,
            logger=self._logger,
        )
        payer_config = self._economic_policy.get("payer")
        self._logger.info(
            "Economic evaluator initialized",
            {
                "budgets": len(budgets),
                "payer_required": isinstance(payer_config, dict)
                and payer_config.get("required") is True,
            },
        )

    async def close(self) -> None:
        await self._cloud_client.close()

    @classmethod
    async def init(cls, options: Optional[VetoOptions] = None) -> "Veto":
        """
        Initialize Veto.

        Args:
            options: Initialization options

        Returns:
            Initialized Veto instance

        Example:
            >>> # Use defaults (uses VETO_API_KEY env var)
            >>> veto = await Veto.init()
            >>>
            >>> # With explicit API key
            >>> veto = await Veto.init(VetoOptions(api_key='your-key'))
        """
        options = options or VetoOptions()

        # Determine log level. Precedence: explicit options > VETO_LOG env var
        # (which can also encode stream mode, e.g. ``stream:verbose``) >
        # VETO_LOG_LEVEL > default ``info``.
        env_log_setting = parse_env_log_setting(os.environ.get("VETO_LOG"))
        env_log_level = os.environ.get("VETO_LOG_LEVEL")
        env_level_fallback: Optional[LogLevel] = (
            env_log_level  # type: ignore[assignment]
            if env_log_level in ("debug", "info", "stream", "warn", "error", "silent")
            else None
        )
        log_level: LogLevel = (
            options.log_level
            or (env_log_setting.level if env_log_setting else None)
            or env_level_fallback
            or "info"
        )

        stream_mode: StreamLogMode = (
            options.stream_mode
            or (env_log_setting.stream_mode if env_log_setting and env_log_setting.stream_mode else None)
            or "compact"
        )

        logger = create_logger(log_level, stream_mode)

        config_dir = Path(options.config_dir or "./veto").resolve()
        config_path = config_dir / "veto.config.yaml"
        config: dict[str, Any] = {}
        config_error: Optional[str] = None
        try:
            config = read_config_file(config_path) or {}
        except UnusableConfigError as error:
            config_error = str(error)

        def section(name: str) -> dict[str, Any]:
            value = config.get(name)
            return value if isinstance(value, dict) else {}

        rules_dir, recursive = locate_rules(config_dir, config)
        unapplied_budget = describe_unapplied_budget(config, display_path(config_path))
        if unapplied_budget is not None:
            logger.warn(unapplied_budget)

        validation = config.get("validation")
        api_key = (
            (options.api_key or "").strip()
            or os.environ.get("VETO_API_KEY")
            or section("cloud").get("apiKey")
        )
        base_url = (
            options.base_url
            or os.environ.get("VETO_API_URL")
            or section("cloud").get("baseUrl")
        )
        empty_api_key = options.api_key is not None and not options.api_key.strip()
        validation_mode, problem = cls._choose_validation_mode(
            requested=options.validation_mode
            or (validation.get("mode") if isinstance(validation, dict) else validation),
            api_key=api_key,
            base_url=base_url,
            empty_api_key=empty_api_key,
            config_path=config_path,
            config_error=config_error,
            rules_dir=rules_dir,
        )

        cloud_client = VetoCloudClient(
            VetoCloudConfig(
                api_key=api_key,
                base_url=str(base_url or DEFAULT_BASE_URL),
                timeout=options.timeout or 30000,
                retries=options.retries or 2,
            ),
            logger,
        )
        if validation_mode in _SERVER_MODES and not cloud_client._api_key:
            logger.warn(
                "No API key provided. Set VETO_API_KEY environment variable or pass api_key in options."
            )

        options.mode = (
            options.mode
            or cls._parse_mode(config.get("mode"))
            or cls._parse_mode(os.environ.get("VETO_MODE"))
            or "strict"
        )
        options.log_level = log_level
        options.kernel_config = options.kernel_config or section("kernel") or None
        options.custom_config = options.custom_config or section("custom") or None

        loaded = (
            LoadedRuleFiles(problems=[problem])
            if problem is not None
            else load_rule_files(rules_dir, recursive, logger)
        )
        rules = cls._index_rules(loaded.rules)
        rules.problems = loaded.problems
        rules.input_problems = [*find_config_problems(config, config_path), *loaded.input_problems]
        rules.local_problems = loaded.local_problems
        rules.no_rule_files = loaded.no_rule_files
        rules.economic_policy = section("economic") or None

        veto = cls(
            options,
            logger,
            cloud_client,
            rules,
            cls._index_output_rules(loaded.output_rules),
            validation_mode,
            parse_event_webhook_config(section("events").get("webhook"), logger),
        )
        if empty_api_key and not api_key and veto.rules_load_error is None:
            logger.warn(
                "api_key was passed, but it's empty, so Veto checks calls with the rules "
                "on this machine and not with Veto Cloud."
            )
        return veto

    @staticmethod
    def _choose_validation_mode(
        *,
        requested: Any,
        api_key: Any,
        base_url: Any,
        empty_api_key: bool,
        config_path: Path,
        config_error: Optional[str],
        rules_dir: Path,
    ) -> tuple[ValidationMode, Optional[str]]:
        """Decide where calls are checked, or why every call has to be refused.

        Tool arguments go to a server only if the user chose it. A config that
        can't be read may have said "local" or named another server, so an API
        key doesn't override it.
        """
        uses_server = requested in _SERVER_MODES
        if config_error is not None and not (uses_server and base_url):
            return "local", config_error

        if requested in ("local", "kernel", "custom") or uses_server:
            return cast(ValidationMode, requested), None

        if requested is not None:
            return "local", (
                f"Validation mode {requested!r} isn't supported. Use local, cloud, kernel "
                f"or custom in VetoOptions or in {display_path(config_path)}."
            )

        if api_key or base_url:
            return "cloud", None

        if empty_api_key:
            return "local", EMPTY_API_KEY_PROBLEM

        return "local", (
            "It wasn't told where to check calls. "
            f'Add "validation: {{mode: local}}" to {display_path(config_path)} to use the rules '
            f"in {display_path(rules_dir)}, or set VETO_API_KEY to use Veto Cloud."
        )

    @classmethod
    def from_rules(
        cls,
        *,
        rules: list[dict[str, Any]],
        output_rules: Optional[list[dict[str, Any]]] = None,
        mode: Optional[VetoMode] = None,
        log_level: Optional[LogLevel] = None,
        stream_mode: Optional[StreamLogMode] = None,
        session_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        user_id: Optional[str] = None,
        role: Optional[str] = None,
        validators: Optional[list[Union[Validator, NamedValidator]]] = None,
        api_key: Optional[str] = None,
        endpoint: Optional[str] = None,
        timeout: Optional[int] = None,
        retries: Optional[int] = None,
        on_approval_required: Optional[Callable[..., Any]] = None,
        approval_poll_interval: Optional[float] = None,
        approval_timeout: Optional[float] = None,
        feed_provider: Optional[FeedProvider] = None,
        economic_policy: Optional[dict[str, Any]] = None,
        validation_mode: ValidationMode = "local",
        kernel_client: Optional[Any] = None,
        custom_client: Optional[Any] = None,
        kernel_config: Optional[dict[str, Any]] = None,
        custom_config: Optional[dict[str, Any]] = None,
        receipt_store: Optional[str] = None,
    ) -> "Veto":
        plain_rules, plain_output_rules = to_plain(rules), to_plain(output_rules)
        found = find_rule_problems(plain_rules, plain_output_rules)
        usable_rules, usable_output_rules = keep_usable_rules(plain_rules, plain_output_rules)
        indexed_rules = cls._index_rules(usable_rules)
        indexed_rules.problems = found.problems
        indexed_rules.local_problems = found.local_problems

        veto_options = VetoOptions(
            api_key=api_key,
            base_url=endpoint,
            mode=mode,
            log_level=log_level,
            stream_mode=stream_mode,
            session_id=session_id,
            agent_id=agent_id,
            user_id=user_id,
            role=role,
            validators=validators,
            timeout=timeout,
            retries=retries,
            on_approval_required=on_approval_required,
            approval_poll_interval=approval_poll_interval,
            approval_timeout=approval_timeout,
            validation_mode=validation_mode,
            feed_provider=feed_provider,
            economic_policy=economic_policy,
            kernel_client=kernel_client,
            custom_client=custom_client,
            kernel_config=kernel_config,
            custom_config=custom_config,
            receipt_store=receipt_store,
        )

        return cls._with_rules(
            indexed_rules, cls._index_output_rules(usable_output_rules), veto_options
        )

    @classmethod
    def _without_rules(cls, problem: str, options: VetoOptions) -> "Veto":
        """An instance without usable rules, for a caller that already knows why there are none."""
        rules = cls._index_rules([])
        rules.problems = [problem]
        return cls._with_rules(rules, cls._index_output_rules([]), options)

    @classmethod
    def _with_rules(
        cls,
        rules: LoadedRulesState,
        output_rules: LoadedOutputRulesState,
        options: VetoOptions,
    ) -> "Veto":
        # Honor VETO_LOG (e.g. ``stream``, ``stream:verbose``) when no explicit
        # log_level is passed, so the env-var contract holds for from_rules too.
        env_log_setting = parse_env_log_setting(os.environ.get("VETO_LOG"))
        log_level = (
            options.log_level
            or (env_log_setting.level if env_log_setting else None)
            or "warn"
        )
        stream_mode = (
            options.stream_mode
            or (env_log_setting.stream_mode if env_log_setting and env_log_setting.stream_mode else None)
            or "compact"
        )
        logger = create_logger(log_level, stream_mode)
        cloud_client = VetoCloudClient(
            VetoCloudConfig(
                api_key=options.api_key,
                base_url=options.base_url or os.environ.get("VETO_API_URL") or DEFAULT_BASE_URL,
                timeout=options.timeout or 30000,
                retries=options.retries or 2,
            ),
            logger,
        )
        return cls(
            replace(
                options,
                mode=options.mode or cls._parse_mode(os.environ.get("VETO_MODE")) or "strict",
                log_level=log_level,
            ),
            logger,
            cloud_client,
            rules,
            output_rules,
            options.validation_mode or "local",
            None,
        )

    @classmethod
    def local(
        cls,
        *,
        bundle: Optional[Mapping[str, Any]] = None,
        rules: Optional[list[dict[str, Any]]] = None,
        output_rules: Optional[list[dict[str, Any]]] = None,
        mode: Optional[VetoMode] = None,
        log_level: Optional[LogLevel] = None,
        stream_mode: Optional[StreamLogMode] = None,
        session_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        user_id: Optional[str] = None,
        role: Optional[str] = None,
        validators: Optional[list[Union[Validator, NamedValidator]]] = None,
        on_approval_required: Optional[Callable[..., Any]] = None,
        approval_poll_interval: Optional[float] = None,
        approval_timeout: Optional[float] = None,
        feed_provider: Optional[FeedProvider] = None,
        economic_policy: Optional[dict[str, Any]] = None,
        receipts: Optional[str | Path] = None,
        receipt_store: Optional[str | Path] = None,
    ) -> "Veto":
        """Create a dependency-free local enforcement instance.

        ``bundle`` is an inline, already-compiled policy bundle represented as
        a Python mapping with optional ``rules``, ``output_rules``, and
        ``economic`` keys. Strict mode raises ``TypeError`` for a key that Veto
        doesn't know. YAML policy files, cloud validation, and admin APIs
        stay out of this constructor so local enforcement can run from the base
        wheel without third-party runtime dependencies.
        """
        if bundle is not None:
            if rules is not None or output_rules is not None or economic_policy is not None:
                raise ValueError(
                    "Veto.local() accepts either bundle=... or explicit "
                    "rules/output_rules/economic_policy, not both"
                )
            rules, output_rules, economic_policy = cls._extract_local_bundle(bundle)
        if rules is None and (output_rules is not None or economic_policy is not None or validators):
            rules = []

        resolved_receipt_store = receipt_store if receipt_store is not None else receipts

        veto = cls.from_rules(
            rules=cast(list[dict[str, Any]], rules),
            output_rules=output_rules,
            mode=mode,
            log_level=log_level,
            stream_mode=stream_mode,
            session_id=session_id,
            agent_id=agent_id,
            user_id=user_id,
            role=role,
            validators=validators,
            on_approval_required=on_approval_required,
            approval_poll_interval=approval_poll_interval,
            approval_timeout=approval_timeout,
            feed_provider=feed_provider,
            economic_policy=economic_policy,
            validation_mode="local",
            receipt_store=str(resolved_receipt_store) if resolved_receipt_store else None,
        )
        for key in map(str, bundle or ()):
            if key not in _BUNDLE_KEYS:
                veto._refuse_setting(
                    f'Veto.local() doesn\'t know "{key}" in a bundle. {suggest_name(key, _BUNDLE_KEYS)}'
                )
        return veto

    def _refuse_setting(self, problem: str) -> None:
        """Raises for a setting Veto would have to ignore. The modes that only record log it instead."""
        if not self._only_records:
            raise TypeError(problem)
        self._logger.warn(problem)

    @staticmethod
    def _extract_local_bundle(
        bundle: Mapping[str, Any],
    ) -> tuple[Any, Any, Optional[dict[str, Any]]]:
        for name in ("rules", "output_rules"):
            if name in bundle and not isinstance(bundle[name], list):
                raise ValueError(f"bundle.{name} must be a list when provided")
        economic = bundle.get("economic")
        if economic is not None and not isinstance(economic, dict):
            raise ValueError("bundle.economic must be an object when provided")

        return bundle.get("rules"), bundle.get("output_rules"), economic

    @classmethod
    def _index_rules(cls, rules: Any) -> LoadedRulesState:
        state = LoadedRulesState(
            all_rules=[],
            rules_by_tool={},
            global_rules=[],
            economic_policy=None,
        )

        for rule in rules if isinstance(rules, list) else ():
            if not isinstance(rule, dict):
                continue

            if rule.get("enabled") is False:
                continue

            normalized_rule = dict(rule)
            normalized_rule.setdefault("enabled", True)
            normalized_rule.setdefault("severity", "medium")
            normalized_rule.setdefault("action", "block")

            state.all_rules.append(normalized_rule)

            tools = normalized_rule.get("tools")
            if isinstance(tools, list) and tools:
                for tool_name in tools:
                    if not isinstance(tool_name, str):
                        continue
                    tool_rules = state.rules_by_tool.setdefault(tool_name, [])
                    tool_rules.append(normalized_rule)
            else:
                state.global_rules.append(normalized_rule)

        return state

    @classmethod
    def _index_output_rules(cls, output_rules: Any) -> LoadedOutputRulesState:
        state = LoadedOutputRulesState(
            all_output_rules=[],
            output_rules_by_tool={},
            global_output_rules=[],
        )

        for output_rule in output_rules if isinstance(output_rules, list) else ():
            if not isinstance(output_rule, dict):
                continue

            if output_rule.get("enabled") is False:
                continue

            normalized_rule = dict(output_rule)
            normalized_rule.setdefault("enabled", True)
            normalized_rule.setdefault("severity", "medium")
            normalized_rule.setdefault("action", "log")

            state.all_output_rules.append(normalized_rule)

            tools = normalized_rule.get("tools")
            if isinstance(tools, list) and tools:
                for tool_name in tools:
                    if not isinstance(tool_name, str):
                        continue
                    tool_rules = state.output_rules_by_tool.setdefault(tool_name, [])
                    tool_rules.append(normalized_rule)
            else:
                state.global_output_rules.append(normalized_rule)

        return state

    def _extract_tool_signature(self, tool_name: Optional[str], tool: Any) -> Optional[ToolRegistration]:
        """
        Extract tool signature for registration with cloud.

        Handles various tool formats (LangChain, custom, etc.)
        """
        if not tool_name:
            return None

        description = getattr(tool, "description", None)

        # Try to extract parameters from various sources
        parameters: list[ToolParameter] = []

        # Try LangChain style args_schema (Pydantic model)
        args_schema = getattr(tool, "args_schema", None)
        if args_schema:
            try:
                schema = args_schema.model_json_schema()
                props = schema.get("properties", {})
                required = schema.get("required", [])

                for prop_name, prop_info in props.items():
                    param_type = prop_info.get("type", "string")
                    # Handle anyOf for Optional types
                    if "anyOf" in prop_info:
                        for any_type in prop_info["anyOf"]:
                            if any_type.get("type") != "null":
                                param_type = any_type.get("type", "string")
                                break

                    # Normalize JSON Schema "integer" to "number"
                    if param_type == "integer":
                        param_type = "number"

                    parameters.append(
                        ToolParameter(
                            name=prop_name,
                            type=param_type,
                            description=prop_info.get("description"),
                            required=prop_name in required,
                            enum=prop_info.get("enum"),
                            minimum=prop_info.get("minimum"),
                            maximum=prop_info.get("maximum"),
                            pattern=prop_info.get("pattern"),
                        )
                    )
            except Exception:
                pass

        # Try input_schema (ToolDefinition format)
        if not parameters:
            input_schema = getattr(tool, "input_schema", None)
            if input_schema and isinstance(input_schema, dict):
                props = input_schema.get("properties", {})
                required = input_schema.get("required", [])

                for prop_name, prop_info in props.items():
                    p_type = prop_info.get("type", "string")
                    if p_type == "integer":
                        p_type = "number"
                    parameters.append(
                        ToolParameter(
                            name=prop_name,
                            type=p_type,
                            description=prop_info.get("description"),
                            required=prop_name in required,
                            enum=prop_info.get("enum"),
                            minimum=prop_info.get("minimum"),
                            maximum=prop_info.get("maximum"),
                            pattern=prop_info.get("pattern"),
                        )
                    )

        # Try function signature inspection as fallback
        if not parameters:
            func = getattr(tool, "func", None) or getattr(tool, "handler", None) or tool
            if callable(func):
                try:
                    sig = inspect.signature(func)
                    for param_name, param in sig.parameters.items():
                        if param_name in ("self", "cls"):
                            continue

                        param_type = "string"  # default
                        if param.annotation != inspect.Parameter.empty:
                            ann = param.annotation
                            if ann is int:
                                param_type = "number"
                            elif ann is float:
                                param_type = "number"
                            elif ann is bool:
                                param_type = "boolean"
                            elif ann is list:
                                param_type = "array"
                            elif ann is dict:
                                param_type = "object"

                        parameters.append(
                            ToolParameter(
                                name=param_name,
                                type=param_type,
                                required=param.default == inspect.Parameter.empty,
                            )
                        )
                except Exception:
                    pass

        return ToolRegistration(
            name=tool_name,
            description=description,
            parameters=parameters,
        )

    async def _register_tools_with_cloud(self, tools: Union[list[Any], Mapping[str, Any]]) -> None:
        """Register tools with the cloud for policy generation."""
        registrations: list[ToolRegistration] = []

        for name, tool in list_tools(tools):
            registration = self._extract_tool_signature(name, tool)
            if registration:
                registrations.append(registration)
                self._logger.debug(
                    "Extracted tool signature",
                    {
                        "name": registration.name,
                        "params": len(registration.parameters),
                    },
                )

        if registrations:
            result = await self._cloud_client.register_tools(registrations)
            if result.success:
                self._logger.info(
                    "Tools registered with cloud",
                    {"tools": result.registered_tools},
                )
            else:
                self._logger.warn(
                    "Failed to register tools with cloud",
                    {"message": result.message},
                )

    async def _register_tool_definitions_with_cloud(
        self, tools: list[ToolDefinition]
    ) -> None:
        """Register canonical tool definitions with the cloud."""
        registrations: list[ToolRegistration] = []
        for tool in tools:
            properties = tool.input_schema.get("properties", {})
            required = tool.input_schema.get("required", [])
            parameters: list[ToolParameter] = []
            if isinstance(properties, dict):
                for name, prop in properties.items():
                    if not isinstance(name, str):
                        continue
                    prop_map = prop if isinstance(prop, dict) else {}
                    p_type = prop_map.get("type", "string")
                    if p_type == "integer":
                        p_type = "number"
                    parameters.append(
                        ToolParameter(
                            name=name,
                            type=p_type if isinstance(p_type, str) else "string",
                            description=prop_map.get("description")
                            if isinstance(prop_map.get("description"), str)
                            else None,
                            required=name in required,
                            enum=prop_map.get("enum")
                            if isinstance(prop_map.get("enum"), list)
                            else None,
                            minimum=prop_map.get("minimum")
                            if isinstance(prop_map.get("minimum"), (int, float))
                            else None,
                            maximum=prop_map.get("maximum")
                            if isinstance(prop_map.get("maximum"), (int, float))
                            else None,
                            pattern=prop_map.get("pattern")
                            if isinstance(prop_map.get("pattern"), str)
                            else None,
                        )
                    )

            registrations.append(
                ToolRegistration(
                    name=tool.name,
                    description=tool.description,
                    parameters=parameters,
                )
            )

        if registrations:
            result = await self._cloud_client.register_tools(registrations)
            if result.success:
                self._logger.info(
                    "MCP tools registered with cloud",
                    {"tools": result.registered_tools},
                )
            else:
                self._logger.warn(
                    "Failed to register MCP tools with cloud",
                    {"message": result.message},
                )

    def _is_guard_evaluation(self, context: ValidationContext) -> bool:
        return context.source == "guard"

    def _should_apply_log_mode_override(self, context: ValidationContext) -> bool:
        return self._mode in ("log", "shadow") and not self._is_guard_evaluation(context)

    def _should_emit_shadow_stderr(self) -> bool:
        return self._mode == "shadow" and self._resolved_log_level != "silent"

    def _emit_shadow_stderr(
        self,
        context: ValidationContext,
        decision: Literal["deny", "require_approval"],
        rule_id: Optional[str] = None,
    ) -> None:
        if not self._should_emit_shadow_stderr():
            return

        tag = (
            "WOULD BE DENIED"
            if decision == "deny"
            else "WOULD REQUIRE APPROVAL"
        )
        rule_info = f" by {rule_id}" if rule_id else ""
        args_str = str(context.arguments)[:80]
        print(
            f"[shadow] {context.tool_name}({args_str}) - {tag}{rule_info}",
            file=sys.stderr,
        )

    def _apply_shadow_mode_override(
        self,
        context: ValidationContext,
        original_decision: Literal["deny", "require_approval"],
        original_reason: Optional[str],
        metadata: Optional[dict[str, Any]] = None,
        rule_id: Optional[str] = None,
    ) -> ValidationResult:
        self._logger.warn(
            (
                "[shadow] Tool call would be denied"
                if original_decision == "deny"
                else "[shadow] Tool call would require approval"
            ),
            {
                "tool": context.tool_name,
                "decision": original_decision,
                "reason": original_reason,
                "rule_id": rule_id,
                "shadow": True,
            },
        )
        self._emit_shadow_stderr(context, original_decision, rule_id)

        merged_metadata = {
            **(metadata or {}),
            "shadow": True,
            "shadow_decision": original_decision,
            "shadow_reason": original_reason,
            "shadow_rule_id": rule_id,
        }

        return ValidationResult(
            decision=original_decision,
            reason=original_reason,
            metadata=merged_metadata,
        )

    def _resolve_session_id(self, context: ValidationContext) -> Optional[str]:
        return (
            context.session_id
            if context.session_id is not None
            else self._session_id
        )

    def _resolve_agent_id(self, context: ValidationContext) -> Optional[str]:
        return context.agent_id if context.agent_id is not None else self._agent_id

    def _resolve_user_id(self, context: ValidationContext) -> Optional[str]:
        return context.user_id if context.user_id is not None else self._user_id

    def _resolve_role(self, context: ValidationContext) -> Optional[str]:
        return context.role if context.role is not None else self._role

    def _get_tool_names(self, tool_name: str) -> list[str]:
        """Return the names a rule may call a tool by, such as its own and its key in a dict of tools."""
        return [tool_name, *(self._other_names.get(tool_name, ()) if isinstance(tool_name, str) else ())]

    def _under_every_name(self, entries: list[ToolCallHistoryEntry]) -> list[ToolCallHistoryEntry]:
        return [
            entry if name is entry.tool_name else replace(entry, tool_name=name)
            for entry in entries
            for name in self._get_tool_names(entry.tool_name)
        ]

    def _select_rules(
        self, tool_name: str, for_all: list[dict[str, Any]], by_tool: dict[str, list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        named = (rule for name in self._get_tool_names(tool_name) for rule in by_tool.get(name, []))
        return [*for_all, *{id(rule): rule for rule in named}.values()]

    def _get_rules_for_tool(self, tool_name: str) -> list[dict[str, Any]]:
        return self._select_rules(tool_name, self._rules.global_rules, self._rules.rules_by_tool)

    def _get_output_rules_for_tool(self, tool_name: str) -> list[dict[str, Any]]:
        rules = self._output_rules
        return self._select_rules(tool_name, rules.global_output_rules, rules.output_rules_by_tool)

    def validate_output(self, tool_name: str, output: Any) -> OutputValidationResult:
        """Validate and transform tool output against configured output rules."""
        if self._rules_load_error is not None and not self._only_records:
            return OutputValidationResult(
                decision="block",
                output=None,
                reason=self._rules_load_error,
                matched_rule_ids=[],
            )
        return self._output_validator.validate(tool_name, output)

    def _validate_output_or_throw(self, tool_name: str, output: Any) -> Any:
        result = self.validate_output(tool_name, output)
        if result.decision == "block":
            if self._only_records:
                self._logger.warn(
                    "[shadow] Tool output would be blocked"
                    if self._mode == "shadow"
                    else "Tool output would be blocked (log mode)",
                    {"tool": tool_name, "reason": result.reason},
                )
                return output
            raise RuntimeError(result.reason or f"Tool output blocked for {tool_name}")
        return result.output

    def _build_local_evaluation_context(
        self, context: ValidationContext
    ) -> dict[str, Any]:
        local_context: dict[str, Any] = dict(context.arguments)
        local_context["tool_name"] = context.tool_name
        local_context["arguments"] = dict(context.arguments)
        local_context["session_id"] = self._resolve_session_id(context)
        local_context["agent_id"] = self._resolve_agent_id(context)
        local_context["user_id"] = self._resolve_user_id(context)
        local_context["role"] = self._resolve_role(context)
        local_context["custom"] = context.custom
        return local_context

    def _to_local_rule_metadata(self, rule: dict[str, Any]) -> dict[str, Any]:
        return {
            "source": "local",
            "rule_id": rule.get("id"),
            "rule_name": rule.get("name"),
            "severity": rule.get("severity"),
            "policy_version": "1.0",
        }

    def _matches_local_rule(
        self,
        rule: dict[str, Any],
        context: ValidationContext,
        local_context: dict[str, Any],
    ) -> bool:
        if not rule_applies_to_agent(rule, self._resolve_agent_id(context)):
            return False

        conditions_raw = rule.get("conditions")
        conditions: Optional[list[Mapping[str, Any]]] = (
            [
                cast(Mapping[str, Any], item)
                for item in conditions_raw
                if isinstance(item, dict)
            ]
            if isinstance(conditions_raw, list)
            else None
        )

        condition_groups_raw = rule.get("condition_groups")
        condition_groups: Optional[list[list[Mapping[str, Any]]]] = None
        if isinstance(condition_groups_raw, list):
            normalized_groups: list[list[Mapping[str, Any]]] = []
            for group in condition_groups_raw:
                if not isinstance(group, list):
                    continue
                normalized_group = [
                    cast(Mapping[str, Any], condition)
                    for condition in group
                    if isinstance(condition, dict)
                ]
                if normalized_group:
                    normalized_groups.append(normalized_group)
            condition_groups = normalized_groups if normalized_groups else None

        conditions_match = evaluate_condition_collections(
            conditions=conditions,
            condition_groups=condition_groups,
            context=local_context,
            now=context.timestamp,
            feed_provider=self._feed_provider,
            unreadable_number_matches=rule.get("action") != "allow",
        )
        if not conditions_match:
            return False

        return evaluate_sequence_constraints(
            rule=rule,
            call_history=self._under_every_name(context.call_history),
            now=context.timestamp,
            feed_provider=self._feed_provider,
            last_met=lambda constraint: self._sequence_memory.last_met(constraint, context.wrapped_call_id),
        )

    async def _validate_with_local(
        self, context: ValidationContext
    ) -> ValidationResult:
        """Validate a tool call locally against YAML rules."""
        rules = self._get_rules_for_tool(context.tool_name)
        if not rules:
            self._logger.debug(
                "No rules for tool, allowing",
                {"tool": context.tool_name},
            )
            return ValidationResult(decision="allow")

        local_context = self._build_local_evaluation_context(context)
        first_allow_rule: Optional[dict[str, Any]] = None
        approval: Optional[ValidationResult] = None
        passed_payment: Optional[ValidationResult] = None

        for rule in rules:
            if not self._matches_local_rule(rule, context, local_context):
                continue

            reason = describe_match(rule, local_context)
            metadata = self._to_local_rule_metadata(rule)
            action = rule.get("action")

            if action == "require_payment":
                payment = self._validate_require_payment_rule(rule, context, metadata)
                if payment.decision == "deny":
                    return self._block_or_record(
                        context, payment.reason or "Payment required", payment.metadata or metadata
                    )
                passed_payment = passed_payment or payment
                continue

            if action == "require_approval":
                if self._should_apply_log_mode_override(context):
                    if self._mode == "shadow":
                        return self._apply_shadow_mode_override(
                            context,
                            "require_approval",
                            reason,
                            metadata,
                            cast(Optional[str], rule.get("id")),
                        )

                    self._logger.warn(
                        "Tool call would require approval locally (log mode)",
                        {
                            "tool": context.tool_name,
                            "rule_id": rule.get("id"),
                            "reason": reason,
                        },
                    )
                    return ValidationResult(
                        decision="allow",
                        reason=f"[LOG MODE] Would require approval: {reason}",
                        metadata={**metadata, "blocked_in_strict_mode": True},
                    )

                if self._is_guard_evaluation(context):
                    # A block rule further down wins over the approval.
                    approval = approval or ValidationResult(
                        decision="require_approval",
                        reason=reason,
                        metadata=metadata,
                    )
                    continue

                self._logger.warn(
                    "Tool call blocked by local approval rule (no approval flow configured)",
                    {
                        "tool": context.tool_name,
                        "rule_id": rule.get("id"),
                        "reason": reason,
                    },
                )
                return ValidationResult(
                    decision="deny",
                    reason=f"Approval required: {reason}",
                    metadata=metadata,
                )

            if action == "block":
                return self._block_or_record(context, reason, metadata)

            if action == "allow" and first_allow_rule is None:
                first_allow_rule = rule

            if action in ("warn", "log"):
                self._logger.warn(
                    "Local rule matched with non-blocking action",
                    {
                        "tool": context.tool_name,
                        "action": action,
                        "rule_id": rule.get("id"),
                    },
                )

        if approval is not None or passed_payment is not None:
            return cast(ValidationResult, approval or passed_payment)

        if first_allow_rule:
            first_allow_reason = (
                first_allow_rule.get("description")
                if isinstance(first_allow_rule.get("description"), str)
                else f"Allowed by rule: {first_allow_rule.get('name', 'Unnamed Rule')}"
            )
            return ValidationResult(
                decision="allow",
                reason=first_allow_reason,
                metadata=self._to_local_rule_metadata(first_allow_rule),
            )

        return ValidationResult(decision="allow")

    def _block_or_record(
        self, context: ValidationContext, reason: str, metadata: dict[str, Any]
    ) -> ValidationResult:
        """Refuses a call a local rule stops, or records that strict mode would."""
        rule_id = cast(Optional[str], metadata.get("rule_id"))
        details = {"tool": context.tool_name, "rule_id": rule_id, "reason": reason}
        if self._should_apply_log_mode_override(context):
            if self._mode == "shadow":
                return self._apply_shadow_mode_override(context, "deny", reason, metadata, rule_id)

            self._logger.warn("Tool call would be blocked locally (log mode)", details)
            return ValidationResult(
                decision="allow",
                reason=f"[LOG MODE] Would block: {reason}",
                metadata={**metadata, "blocked_in_strict_mode": True},
            )

        # The validator always emits this warn; the StreamLogger
        # filters it locally so it doesn't duplicate the deny row.
        # Other loggers (Console, Memory, custom) see it normally.
        self._logger.warn("Tool call blocked by local rule", details)
        return ValidationResult(decision="deny", reason=reason, metadata=metadata)

    async def _get_kernel_client(self) -> Any:
        if self._kernel_client is not None:
            return self._kernel_client
        if not isinstance(self._kernel_config, dict):
            raise RuntimeError("Kernel configuration not available")
        self._kernel_client = KernelClient(config=self._kernel_config, logger=self._logger)
        return self._kernel_client

    async def _validate_with_kernel(
        self,
        context: ValidationContext,
    ) -> ValidationResult:
        rules = self._get_rules_for_tool(context.tool_name)
        if not rules:
            self._logger.debug(
                "No rules for tool, allowing",
                {"tool": context.tool_name},
            )
            return ValidationResult(decision="allow")

        try:
            client = await self._get_kernel_client()
            response = client.evaluate(
                {"tool": context.tool_name, "arguments": context.arguments},
                rules,
            )
            if inspect.isawaitable(response):
                response = await response
            return self._handle_model_response(response, context, "Kernel")
        except Exception as exc:
            return self._handle_model_failure(
                str(exc),
                context,
                "Kernel",
                "kernel_error",
            )

    async def _get_custom_client(self) -> Any:
        if self._custom_client is not None:
            return self._custom_client
        if self._custom_config_error:
            raise RuntimeError(self._custom_config_error)
        if not isinstance(self._custom_config, dict):
            raise RuntimeError(
                'Custom validation is not configured. Set validation.mode="custom" '
                "and provide custom.provider and custom.model in veto.config.yaml"
            )
        self._custom_client = CustomClient(config=self._custom_config, logger=self._logger)
        return self._custom_client

    async def _validate_with_custom(
        self,
        context: ValidationContext,
    ) -> ValidationResult:
        rules = self._get_rules_for_tool(context.tool_name)
        if not rules:
            self._logger.debug(
                "No rules for tool, allowing",
                {"tool": context.tool_name},
            )
            return ValidationResult(decision="allow")

        try:
            client = await self._get_custom_client()
            response = client.evaluate(
                {"tool": context.tool_name, "arguments": context.arguments},
                rules,
            )
            if inspect.isawaitable(response):
                response = await response
            return self._handle_model_response(response, context, "Custom provider")
        except Exception as exc:
            return self._handle_model_failure(
                str(exc),
                context,
                "Custom provider",
                "custom_provider_failed",
            )

    def _handle_model_response(
        self,
        response: KernelResponse | Mapping[str, Any],
        context: ValidationContext,
        label: str,
    ) -> ValidationResult:
        decision: Literal["pass", "block"]
        reasoning: Optional[str]
        if isinstance(response, KernelResponse):
            decision = response.decision
            reasoning = response.reasoning
            metadata: dict[str, Any] = {
                "pass_weight": response.pass_weight,
                "block_weight": response.block_weight,
                "matched_rules": response.matched_rules,
            }
        else:
            raw_decision = response.get("decision")
            decision = (
                cast(Literal["pass", "block"], raw_decision)
                if raw_decision in ("pass", "block")
                else "block"
            )
            raw_reasoning = response.get("reasoning")
            reasoning = raw_reasoning if isinstance(raw_reasoning, str) else None
            metadata = {
                "pass_weight": response.get("pass_weight"),
                "block_weight": response.get("block_weight"),
                "matched_rules": response.get("matched_rules"),
            }

        if decision == "pass":
            return ValidationResult(
                decision="allow",
                reason=reasoning,
                metadata=metadata,
            )

        reason = reasoning or f"{label} blocked tool call"
        matched_rules = metadata.get("matched_rules")
        rule_id = (
            str(matched_rules[0])
            if isinstance(matched_rules, list) and matched_rules
            else None
        )
        if self._mode in ("log", "shadow"):
            if self._mode == "shadow":
                return self._apply_shadow_mode_override(
                    context,
                    "deny",
                    reason,
                    metadata,
                    rule_id,
                )
            return ValidationResult(
                decision="allow",
                reason=f"[LOG MODE] Would block: {reason}",
                metadata={**metadata, "blocked_in_strict_mode": True},
            )

        return ValidationResult(decision="deny", reason=reason, metadata=metadata)

    def _handle_model_failure(
        self,
        reason: str,
        context: ValidationContext,
        label: str,
        metadata_key: str,
    ) -> ValidationResult:
        if self._mode in ("log", "shadow"):
            self._logger.warn(
                f"{label} unavailable ({self._mode} mode, allowing)",
                {"reason": reason},
            )
            return ValidationResult(
                decision="allow",
                reason=f"{label} unavailable: {reason}",
                metadata={metadata_key: True},
            )

        self._logger.error(f"{label} unavailable (strict mode, blocking)", {"reason": reason})
        return ValidationResult(
            decision="deny",
            reason=f"{label} unavailable: {reason}",
            metadata={metadata_key: True},
        )

    def _validate_require_payment_rule(
        self,
        rule: dict[str, Any],
        context: ValidationContext,
        metadata: dict[str, Any],
    ) -> ValidationResult:
        payment_cfg = rule.get("payment")
        if not isinstance(payment_cfg, dict):
            self._logger.warn(
                "[veto] require_payment rule has no payment config — treating as block",
                {"rule_id": rule.get("id")},
            )
            return ValidationResult(
                decision="deny",
                reason="Payment required but payment config is missing",
                metadata=metadata,
            )

        if payment_cfg.get("protocol") == "ap2":
            self._logger.warn(
                "[veto] AP2 mandate signature verification not yet implemented. "
                "Use x402 or MPP for production payment gates."
            )

        if self._economic_evaluator is None:
            self._logger.warn(
                "[veto] require_payment rule matched but no economic evaluator configured — failing closed",
                {"rule_id": rule.get("id")},
            )
            return ValidationResult(
                decision="deny",
                reason="Payment required but no payment provider configured",
                metadata=metadata,
            )

        amount = payment_cfg.get("amount")
        currency = payment_cfg.get("currency")
        protocol = payment_cfg.get("protocol")
        if not isinstance(amount, (int, float)) or isinstance(amount, bool):
            return ValidationResult(
                decision="deny",
                reason="Payment required but amount is invalid",
                metadata=metadata,
            )
        if not isinstance(currency, str) or not isinstance(protocol, str):
            return ValidationResult(
                decision="deny",
                reason="Payment required but currency/protocol is invalid",
                metadata=metadata,
            )

        chain_id = payment_cfg.get("chain_id")
        normalized_protocol: EconomicProtocol = (
            cast(EconomicProtocol, protocol)
            if protocol in ("x402", "mpp", "ap2", "custom")
            else "custom"
        )
        economic_context = EconomicContext(
            cost=float(amount),
            currency=currency,
            protocol=normalized_protocol,
            protocol_metadata={"chain_id": chain_id}
            if chain_id is not None
            else None,
        )
        econ_result = self._economic_evaluator.evaluate(economic_context)
        if econ_result.decision != "allow":
            return ValidationResult(
                decision="deny",
                reason=(
                    econ_result.denial.reason
                    if econ_result.denial is not None
                    else "Payment required"
                ),
                metadata={
                    **metadata,
                    **self._economic_metadata(econ_result.denial),
                },
            )

        return ValidationResult(
            decision="allow",
            reason=rule.get("description")
            if isinstance(rule.get("description"), str)
            else f"Payment gate passed: {rule.get('name', 'Unnamed Rule')}",
            metadata=metadata,
        )

    def _try_local_deterministic(
        self, context: ValidationContext
    ) -> Optional[LocalValidationResult]:
        """The refusal that a cached policy already gives, or None when the server has to decide.

        A cached policy never allows a call. The server also knows limits this
        code doesn't, project policies and whether the agent was stopped.
        """
        policy = self._policy_cache.get(context.tool_name)
        if policy is None:
            return None

        if policy.mode != "deterministic":
            return None
        if policy.has_session_constraints or policy.has_rate_limits:
            return None

        result: Optional[LocalValidationResult] = None
        for constraint in policy.constraints:
            checked = validate_deterministic(context.tool_name, context.arguments, [constraint])
            if checked.decision == "allow":
                continue
            if needs_server(constraint, context.arguments.get(constraint.argument_name)):
                return None
            result = result or checked
        if result is None:
            return None

        shadow_context = (
            {
                "shadow": True,
                "shadow_decision": result.decision,
            }
            if self._mode == "shadow"
            else {}
        )

        self._cloud_client.log_decision(
            {
                "tool_name": context.tool_name,
                "arguments": context.arguments,
                "decision": result.decision,
                "reason": result.reason,
                "mode": "deterministic",
                "latency_ms": result.latency_ms,
                "source": "client",
                "context": {
                    "session_id": self._resolve_session_id(context),
                    "agent_id": self._resolve_agent_id(context),
                    "user_id": self._resolve_user_id(context),
                    "role": self._resolve_role(context),
                    **shadow_context,
                },
            }
        )

        return result

    async def _validate_with_cloud(
        self, context: ValidationContext
    ) -> ValidationResult:
        """Validate a tool call with the Veto Cloud API."""
        # Fast path: refuse without a request when the cached policy already does
        local_result = self._try_local_deterministic(context)
        if local_result is not None:
            if self._should_apply_log_mode_override(context):
                if self._mode == "shadow":
                    return self._apply_shadow_mode_override(
                        context,
                        "deny",
                        local_result.reason,
                        {"source": "client"},
                    )

                self._logger.warn(
                    "Tool call would be blocked locally (log mode)",
                    {"tool": context.tool_name, "reason": local_result.reason},
                )
                return ValidationResult(
                    decision="allow",
                    reason=f"[LOG MODE] Would block: {local_result.reason}",
                    metadata={"blocked_in_strict_mode": True, "source": "client"},
                )

            self._logger.warn(
                "Tool call blocked by local deterministic validation",
                {"tool": context.tool_name, "reason": local_result.reason},
            )
            return ValidationResult(
                decision="deny",
                reason=local_result.reason,
                metadata={"source": "client"},
            )

        # Build context for cloud API
        api_context: dict[str, Any] = {
            "call_id": context.call_id,
            "timestamp": context.timestamp.isoformat(),
            "session_id": self._resolve_session_id(context),
            "agent_id": self._resolve_agent_id(context),
            "user_id": self._resolve_user_id(context),
            "role": self._resolve_role(context),
        }

        if context.custom:
            api_context["custom"] = context.custom

        try:
            response = await self._cloud_client.validate(
                tool_name=context.tool_name,
                arguments=context.arguments,
                context=api_context,
            )
        except Exception as exc:
            reason = str(exc)
            if self._should_apply_log_mode_override(context):
                self._logger.warn(
                    (
                        "Cloud unavailable (shadow mode, allowing)"
                        if self._mode == "shadow"
                        else "Cloud unavailable (log mode, allowing)"
                    ),
                    {"reason": reason},
                )
                return ValidationResult(
                    decision="allow",
                    reason=f"Cloud unavailable: {reason}",
                    metadata={"cloud_error": True},
                )
            self._logger.error(
                "Cloud unavailable (strict mode, blocking)",
                {"reason": reason},
            )
            return ValidationResult(
                decision="deny",
                reason=f"Cloud unavailable: {reason}",
                metadata={"cloud_error": True},
            )

        # Build metadata
        metadata: dict[str, Any] = {}
        if response.failed_constraints:
            metadata["failed_constraints"] = [
                {
                    "parameter": fc.parameter,
                    "constraint_type": fc.constraint_type,
                    "expected": fc.expected,
                    "actual": fc.actual,
                    "message": fc.message,
                }
                for fc in response.failed_constraints
            ]
        if response.metadata:
            metadata.update(response.metadata)
        if response.receipt:
            metadata["receipt"] = response.receipt

        if response.decision == "require_approval":
            approval_reason = response.reason or "Approval required"
            if response.denial:
                metadata["denial"] = response.denial
            metadata_with_approval = dict(metadata)
            if response.approval_id:
                metadata_with_approval["approval_id"] = response.approval_id
            rule_id = self._extract_metadata_string(
                metadata_with_approval, ["ruleId", "rule_id"]
            )

            if self._should_apply_log_mode_override(context):
                if self._mode == "shadow":
                    return self._apply_shadow_mode_override(
                        context,
                        "require_approval",
                        approval_reason,
                        metadata_with_approval if metadata_with_approval else None,
                        rule_id,
                    )

                self._logger.warn(
                    "Tool call would require approval (log mode)",
                    {
                        "tool": context.tool_name,
                        "reason": approval_reason,
                        "approval_id": response.approval_id,
                        "rule_id": rule_id,
                    },
                )
                return ValidationResult(
                    decision="allow",
                    reason=f"[LOG MODE] Would require approval: {approval_reason}",
                    metadata={
                        **metadata_with_approval,
                        "blocked_in_strict_mode": True,
                    },
                )

            if self._is_guard_evaluation(context):
                return ValidationResult(
                    decision="require_approval",
                    reason=approval_reason,
                    metadata=metadata_with_approval if metadata_with_approval else None,
                )

            if response.approval_id:
                # Check approval preference cache first
                cached_pref = self._approval_preferences.get(context.tool_name)
                if cached_pref == "approve_all":
                    self._logger.info(
                        "Auto-approved via cached preference",
                        {"tool": context.tool_name},
                    )
                    return ValidationResult(
                        decision="allow",
                        reason="Auto-approved (approve all preference)",
                        metadata=metadata if metadata else None,
                    )
                elif cached_pref == "deny_all":
                    self._logger.warn(
                        "Auto-denied via cached preference",
                        {"tool": context.tool_name},
                    )
                    return ValidationResult(
                        decision="deny",
                        reason="Auto-denied (deny all preference)",
                        metadata=metadata if metadata else None,
                    )

                self._logger.info(
                    "Awaiting human approval",
                    {"tool": context.tool_name, "approval_id": response.approval_id},
                )

                # Fire on_approval_required hook with full context
                if self._on_approval_required:
                    try:
                        hook_result = self._on_approval_required(
                            context,
                            response.approval_id,
                        )
                        if inspect.isawaitable(hook_result):
                            await hook_result
                    except Exception as hook_err:
                        self._logger.warn(
                            "on_approval_required hook error",
                            {"error": str(hook_err)},
                        )

                try:
                    approval_data = await self._cloud_client.poll_approval(
                        response.approval_id,
                        options=self._approval_poll_options,
                    )
                    if approval_data.status == "approved":
                        self._logger.info(
                            "Approval granted",
                            {
                                "tool": context.tool_name,
                                "approval_id": response.approval_id,
                            },
                        )
                        return ApprovedResult(
                            decision="allow",
                            reason=f"Approved by human: {approval_data.resolved_by or 'unknown'}",
                            metadata=metadata if metadata else None,
                        )
                    else:
                        self._logger.warn(
                            "Approval denied or expired",
                            {"tool": context.tool_name, "status": approval_data.status},
                        )
                        return ValidationResult(
                            decision="deny",
                            reason=f"Approval {approval_data.status}: {approval_reason}",
                            metadata=metadata if metadata else None,
                        )
                except ApprovalTimeoutError:
                    self._logger.warn(
                        "Approval timed out",
                        {"tool": context.tool_name, "approval_id": response.approval_id},
                    )
                    return ValidationResult(
                        decision="deny",
                        reason="Approval timed out waiting for human review",
                        metadata=metadata if metadata else None,
                    )

        if response.decision == "allow":
            self._logger.debug(
                "Cloud allowed tool call",
                {"tool": context.tool_name},
            )
            return ValidationResult(
                decision="allow",
                reason=response.reason,
                metadata=metadata if metadata else None,
            )
        else:
            # Cloud returned deny decision
            if self._should_apply_log_mode_override(context):
                rule_id = self._extract_metadata_string(metadata, ["ruleId", "rule_id"])
                if self._mode == "shadow":
                    return self._apply_shadow_mode_override(
                        context,
                        "deny",
                        response.reason,
                        metadata if metadata else None,
                        rule_id,
                    )

                # Log mode: log the block but allow the call
                self._logger.warn(
                    "Tool call would be blocked (log mode)",
                    {
                        "tool": context.tool_name,
                        "reason": response.reason,
                        "failed_constraints": [
                            fc.message for fc in response.failed_constraints
                        ],
                    },
                )
                return ValidationResult(
                    decision="allow",
                    reason=f"[LOG MODE] Would block: {response.reason}",
                    metadata={**metadata, "blocked_in_strict_mode": True},
                )
            else:
                # Strict mode: actually block the call
                self._logger.warn(
                    "Tool call blocked",
                    {
                        "tool": context.tool_name,
                        "reason": response.reason,
                        "failed_constraints": [
                            fc.message for fc in response.failed_constraints
                        ],
                    },
                )
                if response.denial:
                    metadata["denial"] = response.denial
                return ValidationResult(
                    decision="deny",
                    reason=response.reason,
                    metadata=metadata if metadata else None,
                )

    @overload
    def wrap(self, tools: Mapping[str, T]) -> dict[str, T]: ...

    @overload
    def wrap(self, tools: list[T]) -> list[T]: ...

    def wrap(self, tools: Any) -> Any:
        """
        Wrap tools with Veto validation.

        This method:
        1. Extracts tool signatures and registers them with Veto Cloud (cloud mode only)
        2. Wraps each tool to intercept calls and validate against configured policies

        Args:
            tools: Array of tools to wrap (LangChain, custom, plain functions, etc.),
                or a dict of them under the names your app calls them by

        Returns:
            The same tools with Veto validation injected, in a dict if they came in one

        Example:
            >>> from langchain.tools import tool
            >>> from veto import Veto
            >>>
            >>> @tool
            >>> def search(query: str) -> str:
            ...     return f"Results for: {query}"
            >>>
            >>> veto = await Veto.init()
            >>> wrapped_tools = veto.wrap([search])
        """
        import asyncio

        given = dict(tools) if isinstance(tools, Mapping) else list(tools)

        # Register tools with cloud (fire and forget, don't block wrapping)
        if self._validation_mode == "cloud":
            try:
                asyncio.get_running_loop()
                asyncio.create_task(self._register_tools_with_cloud(given))
            except RuntimeError:
                # No running event loop — run synchronously
                asyncio.run(self._register_tools_with_cloud(given))

        if isinstance(tools, Mapping):
            return self.wrap_tool(tools)
        return [self.wrap_tool(tool) for tool in given]

    def wrap_tool(self, tool: T) -> T:
        """
        Wrap a single tool with Veto validation.

        Args:
            tool: A tool from an agent framework, an object of your own with a
                name and a function such as handler or run, a plain function, or
                a dict of those

        Returns:
            The same tool with Veto validation injected

        Raises:
            UncheckableToolError: In strict mode, if the tool has no name or Veto
                doesn't know which function runs it. Log and shadow modes warn.
        """
        if not is_tool_set(tool):
            return self._wrap_functions(tool)

        wrapped = {}
        for key, item in cast(Mapping[str, Any], tool).items():
            if item is not None:
                name = get_name_in_dict(item, key)
                self._other_names.setdefault(name, set()).update({key, get_tool_name(item) or key} - {name})
            wrapped[key] = None if item is None else self._wrap_functions(item, key)
        return cast(T, wrapped)

    def _wrap_functions(self, tool: T, key: Optional[str] = None) -> T:
        try:
            wrapped = wrap_tool_functions(
                tool,
                approve=self._approve_call,
                release=self._validate_output_or_throw,
                key=key,
            )
        except UncheckableToolError as error:
            if error.runs_here and not self._only_records:
                raise
            self._logger.warn(str(error))
            return tool
        self._logger.debug("Tool wrapped", {"name": get_tool_name(tool) or key})
        return wrapped

    async def _approve_call(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        passed: Optional[PassedArguments] = None,
        wrapped_call_id: Optional[str] = None,
    ) -> ApprovedCall:
        """Return the call the tool may run, or raise when it isn't allowed."""
        result = await self.validate_tool_call(
            ToolCall(id=generate_tool_call_id(), name=tool_name, arguments=arguments), passed, wrapped_call_id
        )
        call_id = result.original_call.id or ""
        if not result.allowed:
            raise ToolCallDeniedError(
                tool_name,
                call_id,
                result.validation_result,
                self._extract_denial(result),
            )

        def confirm() -> None:
            if not result.aggregated_result.is_current():
                self._logger.warn(
                    "Tool call denied because its arguments changed after the check",
                    {"tool_name": tool_name, "call_id": call_id},
                )
                raise deny_late_change(tool_name, call_id)

        confirm()
        return ApprovedCall(result.final_arguments, confirm)

    def wrap_mcp_tools(
        self,
        tools: list[MCPTool],
        server_client: Any,
    ) -> WrappedMCPTools:
        """Wrap MCP tools with Veto validation.

        The tool definitions are returned unchanged for the model. Use the
        returned ``call_tool`` coroutine instead of calling the MCP server
        directly; it validates arguments before forwarding and validates the
        server result before returning. ``server_client`` can be a session or
        client from the ``mcp`` package.
        """
        import asyncio

        tool_definitions = [from_mcp(tool) for tool in tools]

        if self._validation_mode == "cloud":
            try:
                asyncio.get_running_loop()
                asyncio.create_task(
                    self._register_tool_definitions_with_cloud(tool_definitions)
                )
            except RuntimeError:
                asyncio.run(self._register_tool_definitions_with_cloud(tool_definitions))

        async def call_tool(args: MCPToolCallArgs | dict[str, Any]) -> Any:
            if isinstance(args, dict):
                tool_name_raw = args.get("name")
                call_args_raw = args.get("arguments")
            else:
                tool_name_raw = args.name
                call_args_raw = args.arguments

            if not isinstance(tool_name_raw, str) or not tool_name_raw:
                raise ValueError("MCP tool call requires a non-empty name")
            call_args = call_args_raw if isinstance(call_args_raw, dict) else {}

            final_args = (await self._approve_call(tool_name_raw, call_args)).arguments
            mcp_call = MCPToolCallArgs(name=tool_name_raw, arguments=final_args)

            if hasattr(server_client, "call_tool") and callable(
                getattr(server_client, "call_tool")
            ):
                execution_result = (
                    server_client.call_tool(tool_name_raw, final_args)
                    if _takes_name_and_arguments(server_client.call_tool)
                    else server_client.call_tool(mcp_call)
                )
            elif hasattr(server_client, "callTool") and callable(
                getattr(server_client, "callTool")
            ):
                execution_result = server_client.callTool(
                    {"name": tool_name_raw, "arguments": final_args}
                )
            else:
                raise ValueError("MCP server client must expose call_tool or callTool")

            if inspect.isawaitable(execution_result):
                execution_result = await execution_result

            return self._validate_output_or_throw(tool_name_raw, execution_result)

        self._logger.debug("MCP tools wrapped", {"count": len(tools)})
        return WrappedMCPTools(tools=tools, call_tool=call_tool)

    async def validate_tool_call(
        self,
        call: ToolCall,
        passed: Optional[PassedArguments] = None,
        wrapped_call_id: Optional[str] = None,
    ) -> InterceptionResult:
        """Validate a tool call through the interceptor pipeline.

        Used internally by ``wrap()`` and by framework integrations
        (LangChain) to validate tool calls against configured rules
        and policies.

        If the program changes ``call.arguments`` in the meantime, the call is
        checked again, or refused when someone had already approved it. Pass
        ``passed`` when ``call`` holds a copy of what the program can change.

        To check a call again, such as after a reviewer edited it, pass the same
        ``wrapped_call_id`` each time. Rules about earlier calls then count it as
        one call. Get a new ID for every call from ``generate_tool_call_id()``,
        because some providers send the same ``call.id`` more than once.
        """
        normalized_call = ToolCall(
            id=call.id or generate_tool_call_id(),
            name=call.name,
            arguments=to_plain(call.arguments),
            raw_arguments=call.raw_arguments,
        )

        return await self._interceptor.intercept(
            normalized_call, passed or WatchedArguments(lambda: call.arguments), wrapped_call_id
        )

    def _extract_metadata_string(
        self, metadata: Optional[dict[str, Any]], keys: list[str]
    ) -> Optional[str]:
        if not metadata:
            return None

        for key in keys:
            value = metadata.get(key)
            if isinstance(value, str) and value.strip():
                return value
            if isinstance(value, (int, float, bool)):
                return str(value)

        return None

    def _extract_metadata_severity(
        self, metadata: Optional[dict[str, Any]]
    ) -> Optional[GuardSeverity]:
        if not metadata:
            return None

        raw = (
            metadata.get("severity")
            or metadata.get("ruleSeverity")
            or metadata.get("rule_severity")
        )
        if not isinstance(raw, str):
            return None

        normalized = raw.strip().lower()
        if normalized == "critical":
            return "critical"
        if normalized == "high":
            return "high"
        if normalized == "medium":
            return "medium"
        if normalized == "low":
            return "low"
        if normalized == "info":
            return "info"

        return None

    def _is_budget_exceeded_result(self, result: ValidationResult) -> bool:
        metadata = result.metadata
        if not metadata:
            return False

        raw_flag = metadata.get("budgetExceeded", metadata.get("budget_exceeded"))
        if isinstance(raw_flag, bool):
            return raw_flag

        if isinstance(raw_flag, str):
            normalized_flag = raw_flag.strip().lower()
            if normalized_flag in ("true", "1", "budget_exceeded"):
                return True

        raw_event_type = metadata.get("eventType", metadata.get("event_type"))
        return isinstance(raw_event_type, str) and raw_event_type.strip().lower() == "budget_exceeded"

    def _resolve_decision_event_type(
        self, result: ValidationResult
    ) -> Optional[WebhookEventType]:
        if self._is_budget_exceeded_result(result):
            return "budget_exceeded"

        if result.decision == "deny":
            return "deny"

        if result.decision == "require_approval":
            return "require_approval"

        return None

    def _emit_decision_event(
        self,
        context: ValidationContext,
        result: ValidationResult,
        duration_ms: Optional[float] = None,
    ) -> None:
        # Stream the row for every decision (allow / deny / await) — independent
        # of the webhook event type filter below.
        if duration_ms is not None:
            self._stream_decision_row(context, result, duration_ms)

        event_type = self._resolve_decision_event_type(result)
        if event_type is None:
            return

        severity = self._extract_metadata_severity(result.metadata)
        if event_type == "budget_exceeded" and severity is None:
            severity = "high"

        self._event_webhook_emitter.emit(
            WebhookEvent(
                event_type=event_type,
                tool_name=context.tool_name,
                arguments=context.arguments,
                decision=result.decision,
                reason=result.reason,
                rule_id=self._extract_metadata_string(
                    result.metadata, ["ruleId", "rule_id"]
                ),
                severity=severity,
                timestamp=context.timestamp.isoformat(),
                shadow=True if self._mode == "shadow" else None,
            )
        )

    def _stream_decision_row(
        self,
        context: ValidationContext,
        result: ValidationResult,
        duration_ms: float,
    ) -> None:
        """
        Emit a one-line decision row to the active stream logger (when configured
        via ``log_level='stream'`` or ``VETO_LOG=stream``). Fires for every
        decision — allow, deny, and require_approval — so developers see the
        full audit trail inline in their terminal.
        """
        if not is_decision_stream_logger(self._logger):
            return

        decision: DecisionStreamDecision = (
            "await"
            if result.decision == "require_approval"
            else "deny"
            if result.decision == "deny"
            else "allow"
        )

        rule_id = self._extract_metadata_string(
            result.metadata, ["ruleId", "rule_id"]
        )
        approval_id = self._extract_metadata_string(
            result.metadata, ["approvalId", "approval_id"]
        )
        approver = (
            self._extract_metadata_string(
                result.metadata,
                ["approver", "approverEmail", "approver_email"],
            )
            if decision == "allow"
            else None
        )

        event = DecisionStreamEvent(
            decision=decision,
            tool_name=context.tool_name,
            arguments=context.arguments,
            reason=result.reason,
            rule_id=rule_id,
            latency_ms=None if decision == "await" else duration_ms,
            approval_id=approval_id,
            approver=approver,
            timestamp=context.timestamp,
        )

        try:
            self._logger.stream_decision(event)  # type: ignore[attr-defined]
        except Exception:
            # Stream logging must never break the guard flow.
            pass

    @staticmethod
    def _extract_denial(result: InterceptionResult) -> Optional[DenialDetails]:
        """Extract DenialDetails from an interception result's metadata."""
        raw = (
            result.validation_result.metadata.get("denial")
            if result.validation_result.metadata
            else None
        )
        if raw is None:
            return None
        if isinstance(raw, DenialDetails):
            return raw
        if isinstance(raw, dict):
            return DenialDetails(
                severity=raw.get("severity"),
                suggested_fixes=raw.get("suggestedFixes", []),
                policy_id=raw.get("policyId"),
                policy_name=raw.get("policyName"),
                matched_condition=raw.get("matchedCondition"),
                docs_url=raw.get("docsUrl"),
                input=raw.get("input"),
            )
        return DenialDetails(
            severity=getattr(raw, "severity", None),
            suggested_fixes=getattr(raw, "suggested_fixes", []),
            policy_id=getattr(raw, "policy_id", None),
            policy_name=getattr(raw, "policy_name", None),
            matched_condition=getattr(raw, "matched_condition", None),
            docs_url=getattr(raw, "docs_url", None),
            input=getattr(raw, "input", None),
        )

    @staticmethod
    def _economic_metadata(
        denial: Optional[EconomicDenialDetails],
    ) -> dict[str, Any]:
        if denial is None:
            return {"source": "economic"}

        metadata: dict[str, Any] = {
            "source": "economic",
            "economic_denial": denial.to_dict(),
            "economicDenial": denial.to_dict(),
            "economic_denial_reason": denial.reason,
            "severity": "high" if denial.reason == "budget_exceeded" else "medium",
        }
        if denial.reason == "budget_exceeded":
            metadata["budget_exceeded"] = True
            metadata["event_type"] = "budget_exceeded"
        return metadata

    @staticmethod
    def _normalize_economic_context(
        economic: EconomicContext | Mapping[str, Any],
    ) -> EconomicContext:
        if isinstance(economic, EconomicContext):
            return economic
        return EconomicContext.from_mapping(economic)

    def _check_cost(
        self,
        tool_name: str,
        args: dict[str, Any],
        economic: Optional[EconomicContext | Mapping[str, Any]],
    ) -> tuple[Optional[EconomicContext], Optional[GuardResult]]:
        """What a call costs, and the answer when the budget or the payer settings stop it."""
        evaluator = self._economic_evaluator
        if evaluator is None:
            return None, None

        problem: Optional[str] = None
        if economic is not None:
            economic_context = self._normalize_economic_context(economic)
        else:
            if not self._only_records:
                problem = evaluator.describe_unreadable_cost(tool_name, args)
            cost = evaluator.resolve_cost(tool_name, args) if problem is None else math.nan
            if not cost:
                return None, None
            economic_context = EconomicContext(cost=cost, currency="USD", protocol="custom")

        econ_result = evaluator.evaluate(economic_context)
        if econ_result.decision == "allow":
            return economic_context, None
        refusal = self._economic_result_to_guard_result(econ_result)
        refusal.reason = problem or refusal.reason
        return economic_context, refusal

    def _refuse_cost(self, tool_name: str, args: dict[str, Any], refusal: GuardResult) -> GuardResult:
        self._history_tracker.record(
            tool_name,
            args,
            ValidationResult(
                decision=refusal.decision,
                reason=refusal.reason,
                metadata=self._economic_metadata(refusal.economic_denial),
            ),
            None,
        )
        return refusal

    def _economic_result_to_guard_result(
        self,
        econ_result: Any,
    ) -> GuardResult:
        decision: Literal["allow", "deny", "require_approval"] = (
            "allow" if self._mode == "shadow" else econ_result.decision
        )
        return GuardResult(
            decision=decision,
            reason=(
                f"Economic: {econ_result.denial.reason}"
                if econ_result.denial is not None
                else "Economic authorization denied"
            ),
            shadow=True if self._mode == "shadow" else None,
            shadow_decision=econ_result.decision if self._mode == "shadow" else None,
            economic_denial=econ_result.denial,
        )

    def _to_guard_result(self, result: ValidationResult) -> GuardResult:
        decision: Literal["allow", "deny", "require_approval"] = "allow"
        if result.decision == "deny":
            decision = "deny"
        elif result.decision == "require_approval":
            decision = "require_approval"

        metadata = result.metadata
        shadow_decision = self._extract_metadata_string(metadata, ["shadow_decision"]) or decision
        economic_denial = None
        if metadata:
            raw_denial = metadata.get("economic_denial") or metadata.get("economicDenial")
            if isinstance(raw_denial, EconomicDenialDetails):
                economic_denial = raw_denial
            elif isinstance(raw_denial, dict) and isinstance(raw_denial.get("reason"), str):
                economic_denial = EconomicDenialDetails(
                    reason=raw_denial["reason"],
                    cost=float(raw_denial.get("cost", 0)),
                    currency=str(raw_denial.get("currency", "USD")),
                    budget_scope=str(raw_denial.get("budget_scope", "session")),
                    budget_limit=float(raw_denial.get("budget_limit", 0)),
                    budget_spent=float(raw_denial.get("budget_spent", 0)),
                    budget_remaining=float(raw_denial.get("budget_remaining", 0)),
                    approval_threshold=raw_denial.get("approval_threshold")
                    if isinstance(raw_denial.get("approval_threshold"), (int, float))
                    else None,
                    payer=raw_denial.get("payer")
                    if isinstance(raw_denial.get("payer"), str)
                    else None,
                    protocol=raw_denial.get("protocol")
                    if isinstance(raw_denial.get("protocol"), str)
                    else None,
                    message=raw_denial.get("message")
                    if isinstance(raw_denial.get("message"), str)
                    else None,
                    connector_name=raw_denial.get("connector_name")
                    if isinstance(raw_denial.get("connector_name"), str)
                    else None,
                    raw_error=raw_denial.get("raw_error")
                    if isinstance(raw_denial.get("raw_error"), str)
                    else None,
                )
        receipt = self._receipt_summary_from_metadata(metadata)
        return GuardResult(
            decision=decision,
            reason=result.reason,
            rule_id=self._extract_metadata_string(metadata, ["ruleId", "rule_id"]),
            severity=self._extract_metadata_severity(metadata),
            approval_id=self._extract_metadata_string(
                metadata, ["approvalId", "approval_id"]
            ),
            shadow=True if self._mode == "shadow" else None,
            shadow_decision=shadow_decision if self._mode == "shadow" and shadow_decision != "allow" else None,
            economic_denial=economic_denial,
            receipt=receipt,
        )

    def _receipt_summary_from_metadata(
        self,
        metadata: Optional[dict[str, Any]],
    ) -> Optional[ReceiptSummary]:
        if not metadata:
            return None
        raw = metadata.get("receipt")
        if isinstance(raw, ReceiptSummary):
            return raw
        if isinstance(raw, dict):
            try:
                return ReceiptSummary(
                    receipt_id=str(raw["receipt_id"]),
                    receipt_hash=str(raw["receipt_hash"]),
                    previous_receipt_hash=str(raw["previous_receipt_hash"]),
                    merkle_root=str(raw["merkle_root"]),
                )
            except Exception:
                return None
        return None

    def _build_receipt_policy_hash(
        self,
        context: ValidationContext,
        metadata: Optional[dict[str, Any]],
        policy_version: str,
    ) -> str:
        raw = self._extract_metadata_string(metadata, ["policyHash", "policy_hash"])
        if raw and raw.startswith("sha256:"):
            return raw
        return hash_canonical(
            {
                "policy_hash": raw,
                "policy_version": policy_version,
                "rules": self._get_rules_for_tool(context.tool_name),
            }
        )

    def _append_receipt_for_context(
        self,
        context: ValidationContext,
        result: ValidationResult,
    ) -> Optional[ReceiptSummary]:
        if self._receipt_store is None:
            return None

        decision: Literal["allow", "deny", "require_approval"]
        if result.decision == "deny":
            decision = "deny"
        elif result.decision == "require_approval":
            decision = "require_approval"
        else:
            decision = "allow"

        metadata = result.metadata or {}
        policy_version = (
            self._extract_metadata_string(metadata, ["policyVersion", "policy_version"])
            or "1.0"
        )
        receipt = build_decision_receipt(
            tool_name=context.tool_name,
            arguments=context.arguments,
            decision=decision,
            reason=result.reason,
            approval_id=self._extract_metadata_string(metadata, ["approvalId", "approval_id"]),
            session_id=self._resolve_session_id(context),
            agent_id=self._resolve_agent_id(context),
            policy_version=policy_version,
            policy_hash=self._build_receipt_policy_hash(context, metadata, policy_version),
            previous_receipt=load_last_receipt(self._receipt_store),
        )
        append_receipt(self._receipt_store, receipt)
        return receipt_summary(receipt)

    def log_tool_execution(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        result: Any = None,
        *,
        error: Optional[Any] = None,
        tool_call_id: Optional[str] = None,
        session_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> None:
        """Record that a tool ran, for an app that asks guard() and runs its tools itself.

        A ``requires`` rule doesn't count a call that guard() sent for approval.
        Call this once someone approved it and the tool ran.
        """
        metadata: dict[str, Any] = {"source": "tool_execution"}
        for name, value in (
            ("tool_call_id", tool_call_id),
            ("session_id", session_id),
            ("agent_id", agent_id),
            ("execution_result", result),
        ):
            if value is not None:
                metadata[name] = value
        if error is not None:
            metadata["execution_error"] = (
                {"name": type(error).__name__, "message": str(error)}
                if isinstance(error, BaseException)
                else str(error)
            )

        self._history_tracker.record(
            tool_name,
            to_plain(arguments),
            ValidationResult(
                decision="allow",
                reason="Tool execution completed" if error is None else "Tool execution failed",
                metadata=metadata,
            ),
        )

    async def guard(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        session_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        user_id: Optional[str] = None,
        role: Optional[str] = None,
        custom: Optional[dict[str, Any]] = None,
        market: Optional[dict[str, Any]] = None,
        budget: Optional[dict[str, Any]] = None,
        portfolio: Optional[dict[str, Any]] = None,
        economic: Optional[EconomicContext | Mapping[str, Any]] = None,
    ) -> GuardResult:
        """Run a standalone guard check without wrapping or executing a tool.

        A validator that writes to ``context.arguments`` changes ``args`` itself.
        """
        given_args = args
        args = to_plain(given_args)
        economic_context, refusal = self._check_cost(tool_name, args, economic)
        if refusal is not None:
            return self._refuse_cost(tool_name, args, refusal)

        custom_context: dict[str, Any] = dict(custom or {})
        if market is not None:
            custom_context["market"] = market
        if budget is not None:
            custom_context["budget"] = budget
        if portfolio is not None:
            custom_context["portfolio"] = portfolio

        context = ValidationContext(
            tool_name=tool_name,
            arguments=given_args,
            call_id=generate_tool_call_id(),
            timestamp=datetime.now(),
            call_history=self._history_tracker.get_all(),
            session_id=session_id if session_id is not None else self._session_id,
            agent_id=agent_id if agent_id is not None else self._agent_id,
            user_id=user_id if user_id is not None else self._user_id,
            role=role if role is not None else self._role,
            source="guard",
            custom=custom_context if custom_context else None,
        )

        aggregated_result = await self._validation_engine.validate(context)
        validation_result = aggregated_result.final_result
        behavioral_result = self._to_guard_result(validation_result)

        checked_args, args = args, to_plain(given_args)
        context = replace(context, arguments=args)
        if args != checked_args and behavioral_result.decision != "deny":
            economic_context, refusal = self._check_cost(tool_name, args, economic)
            if refusal is not None:
                return self._refuse_cost(tool_name, args, refusal)

        if (
            self._only_records
            and behavioral_result.decision == "allow"
            and self._economic_evaluator is not None
            and economic is None
        ):
            problem = self._economic_evaluator.describe_unreadable_cost(tool_name, args)
            if problem is not None:
                self._logger.warn(
                    f"Tool call would be blocked because its cost can't be read ({self._mode} mode)",
                    {"tool": tool_name, "reason": problem},
                )
                validation_result = replace(
                    validation_result,
                    reason=problem if self._mode == "shadow" else f"[LOG MODE] Would block: {problem}",
                    metadata={**(validation_result.metadata or {}), "blocked_in_strict_mode": True},
                )
                behavioral_result = self._to_guard_result(validation_result)
                behavioral_result.shadow_decision = "deny" if self._mode == "shadow" else None

        if (
            behavioral_result.decision == "allow"
            and self._economic_evaluator is not None
            and economic_context is not None
            and economic_context.cost > 0
            and self._mode != "shadow"
        ):
            reserve_result = self._economic_evaluator.reserve_budget(
                economic_context.cost,
                economic_context.currency,
            )
            if reserve_result.decision != "allow":
                validation_result = ValidationResult(
                    decision=reserve_result.decision,
                    reason=(
                        f"Economic: {reserve_result.denial.reason}"
                        if reserve_result.denial is not None
                        else "Budget reservation failed"
                    ),
                    metadata=self._economic_metadata(reserve_result.denial),
                )
                self._history_tracker.record(
                    tool_name,
                    args,
                    validation_result,
                    aggregated_result.total_duration_ms,
                )
                self._emit_decision_event(
                    context,
                    validation_result,
                    aggregated_result.total_duration_ms,
                )
                guard_result = self._to_guard_result(validation_result)
                guard_result.receipt = (
                    guard_result.receipt
                    or self._append_receipt_for_context(context, validation_result)
                )
                return guard_result

        behavioral_result.receipt = (
            behavioral_result.receipt
            or self._append_receipt_for_context(context, validation_result)
        )
        self._history_tracker.record(
            tool_name,
            args,
            validation_result,
            aggregated_result.total_duration_ms,
        )

        self._emit_decision_event(
            context,
            validation_result,
            aggregated_result.total_duration_ms,
        )

        return behavioral_result

    async def validate(
        self,
        tool_name: str | Mapping[str, Any],
        arguments: Optional[dict[str, Any]] = None,
        **context: Any,
    ) -> DecisionOutcome:
        """Validate one tool call and return the CLI/SDK decision envelope."""
        if isinstance(tool_name, Mapping):
            payload = dict(tool_name)
            raw_tool_name = payload.get("toolName") or payload.get("tool_name")
            raw_arguments = payload.get("arguments")
            if raw_arguments is None:
                raw_arguments = payload.get("args")
            raw_context = payload.get("context")
            if isinstance(raw_context, Mapping):
                context = {**dict(raw_context), **context}
            if not isinstance(raw_tool_name, str) or raw_tool_name == "":
                raise ValueError("validate() requires toolName/tool_name")
            if not isinstance(raw_arguments, dict):
                raise ValueError("validate() requires arguments")
            resolved_tool_name = raw_tool_name
            resolved_arguments = raw_arguments
        else:
            if arguments is None:
                raise ValueError("validate() requires arguments")
            resolved_tool_name = tool_name
            resolved_arguments = arguments

        custom_context = context.get("custom")
        if custom_context is not None and not isinstance(custom_context, dict):
            raise ValueError("custom context must be a dict")

        result = await self.guard(
            resolved_tool_name,
            resolved_arguments,
            session_id=context.get("session_id") or context.get("sessionId"),
            agent_id=context.get("agent_id") or context.get("agentId"),
            user_id=context.get("user_id") or context.get("userId"),
            role=context.get("role"),
            custom=custom_context,
        )
        return DecisionOutcome(
            decision=result.decision,
            mode=self._validation_mode,
            reason=result.reason,
            approval_id=result.approval_id,
            receipt=result.receipt,
        )

    async def export_receipts(
        self,
        *,
        project_id: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        cursor: Optional[str | int] = None,
        limit: Optional[int] = None,
    ) -> str:
        """Export cloud receipts as canonical NDJSON."""
        return await self._cloud_client.export_receipts(
            project_id=project_id,
            start_date=start_date,
            end_date=end_date,
            cursor=cursor,
            limit=limit,
        )

    def set_approval_preference(self, tool_name: str, preference: str) -> None:
        """
        Cache an approval preference for a tool.

        When set, subsequent require_approval decisions for this tool
        are auto-resolved from the cache without polling the server.

        Args:
            tool_name: The tool to set the preference for
            preference: "approve_all" or "deny_all"
        """
        if preference not in ("approve_all", "deny_all"):
            raise ValueError(
                f"Invalid preference: {preference}. Use 'approve_all' or 'deny_all'."
            )
        self._approval_preferences[tool_name] = preference
        self._logger.info(
            "Approval preference set",
            {"tool": tool_name, "preference": preference},
        )

    def clear_approval_preferences(self, tool_name: Optional[str] = None) -> None:
        """
        Clear cached approval preferences.

        Args:
            tool_name: If provided, clear only for this tool. Otherwise clear all.
        """
        if tool_name:
            self._approval_preferences.pop(tool_name, None)
        else:
            self._approval_preferences.clear()

    def get_approval_preference(self, tool_name: str) -> Optional[str]:
        """Get the cached approval preference for a tool, if any."""
        return self._approval_preferences.get(tool_name)

    def get_history_stats(self) -> HistoryStats:
        """Get history statistics."""
        return self._history_tracker.get_stats()

    def export_decisions(self, format: DecisionExportFormat = "json") -> str:
        """Export decision history as JSON or CSV."""
        return self._history_tracker.export_decisions(format)

    def clear_history(self) -> None:
        """Clear call history."""
        self._history_tracker.clear()
        self._sequence_memory.clear()

    def get_economic_budget_status(
        self,
        scope: BudgetScope = "session",
    ) -> Optional[EconomicBudgetStatus]:
        """Return current economic budget status for a scope, if configured."""
        if self._economic_budget_engine is None:
            return None
        return self._economic_budget_engine.get_status(scope)

    def getEconomicBudgetStatus(
        self,
        scope: BudgetScope = "session",
    ) -> Optional[EconomicBudgetStatus]:
        """TypeScript-style alias."""
        return self.get_economic_budget_status(scope)

    def reset_economic_budget(self, scope: BudgetScope = "session") -> None:
        """Reset economic budget state for a scope."""
        if self._economic_budget_engine is not None:
            self._economic_budget_engine.reset(scope)

    def resetEconomicBudget(self, scope: BudgetScope = "session") -> None:
        """TypeScript-style alias."""
        self.reset_economic_budget(scope)


# Re-export error class
__all__ = [
    "Veto",
    "ToolCallDeniedError",
    "GuardResult",
    "VetoOptions",
    "VetoMode",
    "ValidationMode",
    "WrappedTools",
    "WrappedMCPTools",
    "WrappedHandler",
]
