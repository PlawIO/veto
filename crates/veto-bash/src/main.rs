use anyhow::{anyhow, Context, Result};
use regex::{Regex, RegexBuilder};
use scrypt::{scrypt, Params as ScryptParams};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::env;
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, IsTerminal, Read, Write};
use std::os::unix::fs::{FileTypeExt, OpenOptionsExt};
use std::os::unix::process::ExitStatusExt;
use std::path::{Path, PathBuf};
use std::process::{self, Command, Stdio};
use std::thread;
use std::time::{SystemTime, UNIX_EPOCH};
use walkdir::WalkDir;

const DEFAULT_API_URL: &str = "https://api.veto.so";
const TOOL_NAME: &str = "bash";
const HOW_TO_HAVE_NO_RULES: &str =
    "If you want none, add a .yaml file there with version: \"1.0\" and rules: [].";
const POLICY_FRESH_MS: u64 = 60_000;
const POLICY_MAX_MS: u64 = 300_000;
const APPROVAL_POLL_INTERVAL_MS: u64 = 2_000;
const APPROVAL_TIMEOUT_MS: u64 = 300_000;
const DECISION_CACHE_PATH: &str = ".veto/cache/veto-bash-decisions.json";
const POLICY_CACHE_PATH: &str = ".veto/cache/veto-bash-policies.json";
const AUDIT_SPOOL_PATH: &str = ".veto/audit/veto-bash-spool.jsonl";
const API_KEY_NAMESPACE_SALT: &str = "veto-bash-cache-namespace:v1";
const DEFAULT_POLICY_REFRESH_COOLDOWN_MS: u64 = 5_000;
const FILE_LOCK_TIMEOUT_MS: u64 = 5_000;
const FILE_LOCK_STALE_MS: u64 = 30_000;
/// Bash's options that don't change where it finds the text to run.
const PLAIN_LONG_OPTIONS: [&str; 12] = [
    "debug",
    "debugger",
    "dump-po-strings",
    "dump-strings",
    "login",
    "noediting",
    "noprofile",
    "norc",
    "posix",
    "pretty-print",
    "restricted",
    "verbose",
];
const PLAIN_SHORT_OPTIONS: &str = "abefhiklmnprtuvxBCDEHPT";

#[derive(Clone, Debug)]
struct WrapperOptions {
    api_key: Option<String>,
    api_url: String,
    cache_ttl_seconds: u64,
    offline: bool,
}

#[derive(Clone, Debug)]
struct ParsedWrapperArgs {
    options: WrapperOptions,
    bash_argv: Vec<String>,
}

#[derive(Clone, Debug)]
enum Invocation {
    Interactive {
        bash_argv: Vec<String>,
        startup: Option<StartupFile>,
    },
    Command {
        bash_argv: Vec<String>,
        startup: Option<StartupFile>,
        command: String,
    },
    ScriptFile {
        bash_argv: Vec<String>,
        startup: Option<StartupFile>,
        command: String,
        script_path: String,
    },
    Stdin {
        bash_argv: Vec<String>,
        startup: Option<StartupFile>,
        command: String,
        stdin_text: String,
    },
}

/// The file after `--rcfile` or `--init-file`, which bash runs before anything else.
#[derive(Clone, Debug)]
struct StartupFile {
    /// Where the file is in bash's arguments.
    index: usize,
    path: PathBuf,
    text: String,
    /// A pipe is empty once it's read, so bash gets a copy of the text.
    is_pipe: bool,
}

/// Where bash finds the text it runs, as positions in its arguments.
#[derive(Default)]
struct BashWords {
    startup_file: Option<usize>,
    command: Option<usize>,
    script: Option<usize>,
    reads_stdin: bool,
    only_prints: bool,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct ValidationArgs {
    command: String,
    cwd: String,
    argv: Vec<String>,
    #[serde(rename = "shellMode")]
    shell_mode: String,
    #[serde(rename = "scriptPath", skip_serializing_if = "Option::is_none")]
    script_path: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    stdin: Option<bool>,
}

#[derive(Clone, Debug, Serialize)]
struct ValidationContext {
    #[serde(rename = "sessionId", skip_serializing_if = "Option::is_none")]
    session_id: Option<String>,
    #[serde(rename = "agentId", skip_serializing_if = "Option::is_none")]
    agent_id: Option<String>,
    #[serde(rename = "userId", skip_serializing_if = "Option::is_none")]
    user_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    role: Option<String>,
    cwd: String,
    #[serde(rename = "shellMode")]
    shell_mode: String,
    #[serde(rename = "bashArgv")]
    bash_argv: Vec<String>,
    #[serde(rename = "scriptPath", skip_serializing_if = "Option::is_none")]
    script_path: Option<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct DenialDetails {
    #[serde(rename = "policyId", default)]
    policy_id: Option<String>,
    #[serde(rename = "policyName", default)]
    policy_name: Option<String>,
    #[serde(default)]
    severity: Option<String>,
    #[serde(rename = "matchedCondition", default)]
    matched_condition: Option<String>,
    #[serde(rename = "suggestedFixes", default)]
    suggested_fixes: Vec<String>,
    #[serde(rename = "docsUrl", default)]
    docs_url: Option<String>,
    #[serde(default)]
    input: Option<Value>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct TerminalDecision {
    decision: String,
    #[serde(default)]
    reason: Option<String>,
    #[serde(default)]
    denial: Option<DenialDetails>,
    source: String,
    #[serde(default, rename = "fromApprovalFlow")]
    from_approval_flow: bool,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct CachedDecision {
    decision: String,
    #[serde(default)]
    reason: Option<String>,
    #[serde(default)]
    denial: Option<DenialDetails>,
    source: String,
    #[serde(default, rename = "fromApprovalFlow")]
    from_approval_flow: bool,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct DecisionCacheEntry {
    #[serde(rename = "expiresAtMs")]
    expires_at_ms: u64,
    value: CachedDecision,
}

#[derive(Default, Clone, Debug, Serialize, Deserialize)]
struct DecisionCacheStore {
    #[serde(default)]
    entries: HashMap<String, DecisionCacheEntry>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct PolicyConstraint {
    #[serde(rename = "argumentName")]
    argument_name: String,
    enabled: bool,
    #[serde(default)]
    action: Option<String>,
    #[serde(rename = "greaterThan", default)]
    greater_than: Option<f64>,
    #[serde(rename = "lessThan", default)]
    less_than: Option<f64>,
    #[serde(rename = "greaterThanOrEqual", default)]
    greater_than_or_equal: Option<f64>,
    #[serde(rename = "lessThanOrEqual", default)]
    less_than_or_equal: Option<f64>,
    #[serde(default)]
    minimum: Option<f64>,
    #[serde(default)]
    maximum: Option<f64>,
    #[serde(rename = "minLength", default)]
    min_length: Option<usize>,
    #[serde(rename = "maxLength", default)]
    max_length: Option<usize>,
    #[serde(default)]
    regex: Option<String>,
    #[serde(rename = "enum", default)]
    enum_values: Option<Vec<String>>,
    #[serde(rename = "in", default)]
    in_values: Option<Vec<Value>>,
    #[serde(rename = "notIn", default)]
    not_in_values: Option<Vec<Value>>,
    #[serde(rename = "minItems", default)]
    min_items: Option<usize>,
    #[serde(rename = "maxItems", default)]
    max_items: Option<usize>,
    #[serde(default)]
    required: Option<bool>,
    #[serde(rename = "notNull", default)]
    not_null: Option<bool>,
    #[serde(rename = "dynamicMinimum", default)]
    dynamic_minimum: Option<String>,
    #[serde(rename = "dynamicMaximum", default)]
    dynamic_maximum: Option<String>,
    /// Limits that only the server checks, such as `notRegex`.
    #[serde(flatten)]
    other: HashMap<String, Value>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct CloudPolicy {
    #[serde(rename = "toolName")]
    tool_name: String,
    #[serde(rename = "isActive", default)]
    is_active: Option<bool>,
    mode: String,
    #[serde(default)]
    constraints: Vec<PolicyConstraint>,
    version: i64,
    #[serde(rename = "sessionConstraints", default)]
    session_constraints: Option<Value>,
    #[serde(rename = "rateLimits", default)]
    rate_limits: Option<Value>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct PolicyCacheEntry {
    policy: CloudPolicy,
    #[serde(rename = "staleAtMs")]
    stale_at_ms: u64,
    #[serde(rename = "expiredAtMs")]
    expired_at_ms: u64,
}

#[derive(Default, Clone, Debug, Serialize, Deserialize)]
struct PolicyCacheStore {
    #[serde(default)]
    entries: HashMap<String, PolicyCacheEntry>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct CacheKeyInput {
    #[serde(rename = "requestedMode")]
    requested_mode: String,
    #[serde(rename = "apiUrl", skip_serializing_if = "Option::is_none")]
    api_url: Option<String>,
    #[serde(rename = "apiKeyNamespace", skip_serializing_if = "Option::is_none")]
    api_key_namespace: Option<String>,
    command: String,
    cwd: String,
    #[serde(rename = "bashArgv")]
    bash_argv: Vec<String>,
    #[serde(rename = "shellMode")]
    shell_mode: String,
    #[serde(rename = "scriptPath", skip_serializing_if = "Option::is_none")]
    script_path: Option<String>,
    #[serde(rename = "vetoDir", skip_serializing_if = "Option::is_none")]
    veto_dir: Option<String>,
    #[serde(rename = "agentId")]
    agent_id: Option<String>,
    #[serde(rename = "sessionId")]
    session_id: Option<String>,
    #[serde(rename = "userId")]
    user_id: Option<String>,
    role: Option<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct PolicyCacheKey {
    #[serde(rename = "apiUrl")]
    api_url: String,
    #[serde(rename = "apiKeyNamespace")]
    api_key_namespace: String,
    #[serde(rename = "toolName")]
    tool_name: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct ValidateResponse {
    decision: String,
    #[serde(default)]
    reason: Option<String>,
    #[serde(rename = "approval_id", default)]
    approval_id: Option<String>,
    #[serde(default)]
    denial: Option<DenialDetails>,
    #[serde(default)]
    metadata: Option<Value>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct ApprovalRecord {
    id: String,
    status: String,
    #[serde(rename = "toolName", default)]
    tool_name: Option<String>,
    #[serde(default)]
    arguments: Option<Value>,
    #[serde(rename = "expiresAt", default)]
    expires_at: Option<String>,
    #[serde(rename = "resolvedBy", default)]
    resolved_by: Option<String>,
    #[serde(rename = "resolvedAt", default)]
    resolved_at: Option<String>,
    #[serde(rename = "createdAt", default)]
    created_at: Option<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct LocalConfigFile {
    #[serde(default)]
    mode: Option<String>,
    #[serde(default)]
    rules: Option<RulesConfig>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct RulesConfig {
    #[serde(default)]
    directory: Option<String>,
    #[serde(default)]
    recursive: Option<bool>,
}

#[derive(Clone, Debug)]
struct LocalProject {
    veto_dir: PathBuf,
    rules_dir: PathBuf,
    recursive: bool,
    mode: Option<String>,
}

/// Any other field is refused, so a misspelled `rules` can't turn the rules off.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct LocalRuleFile {
    #[serde(rename = "version")]
    _version: Option<Value>,
    #[serde(rename = "name")]
    _name: Option<Value>,
    #[serde(rename = "description")]
    _description: Option<Value>,
    extends: Option<Value>,
    rules: Option<Vec<LocalRule>>,
    output_rules: Option<Value>,
    settings: Option<Value>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct LocalRule {
    id: String,
    #[serde(default)]
    name: Option<String>,
    #[serde(default)]
    description: Option<String>,
    #[serde(default = "default_true")]
    enabled: bool,
    #[serde(default)]
    action: String,
    #[serde(default)]
    tools: Vec<String>,
    #[serde(default)]
    conditions: Vec<LocalCondition>,
    #[serde(rename = "condition_groups", default)]
    condition_groups: Vec<Vec<LocalCondition>>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct LocalCondition {
    field: String,
    operator: String,
    value: Value,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct AuditEvent {
    #[serde(rename = "timestampMs")]
    timestamp_ms: u64,
    source: String,
    decision: String,
    #[serde(default)]
    reason: Option<String>,
    #[serde(rename = "toolName")]
    tool_name: String,
    arguments: Value,
    #[serde(rename = "apiUrl", default)]
    api_url: Option<String>,
    #[serde(rename = "apiKeyNamespace", default)]
    api_key_namespace: Option<String>,
    #[serde(rename = "forwardRequest", default)]
    forward_request: Option<LogDecisionRequest>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct LogDecisionRequest {
    tool_name: String,
    arguments: Value,
    decision: String,
    #[serde(default)]
    reason: Option<String>,
    mode: String,
    latency_ms: u64,
    source: String,
    #[serde(default)]
    context: Option<Value>,
}

#[derive(Clone, Debug)]
struct CaptureExecutionResult {
    status_code: i32,
    stdout: String,
    stderr: String,
}

fn default_true() -> bool {
    true
}

impl LocalRule {
    fn applies_to_bash(&self) -> bool {
        self.enabled && (self.tools.is_empty() || self.tools.iter().any(|tool| tool == TOOL_NAME))
    }

    /// Says what would keep this rule from stopping a command it's meant to stop.
    fn find_problem(&self) -> Option<String> {
        if !self.enabled {
            return None;
        }
        if let Some(name) = self.tools.iter().find(|name| name.contains('*')) {
            return Some(format!(
                "has the tool \"{name}\", and Veto matches tool names exactly. Leave tools out to cover every tool."
            ));
        }
        if !self.applies_to_bash() {
            return None;
        }
        match self.action.as_str() {
            "allow" | "log" | "warn" => None,
            "block" | "require_approval" => self
                .conditions
                .iter()
                .chain(self.condition_groups.iter().flatten())
                .find_map(LocalCondition::find_problem),
            "" => Some("has no action. Use allow, block or require_approval.".to_string()),
            other => Some(format!(
                "has the action \"{other}\", which veto-bash can't apply. Use allow, block or require_approval."
            )),
        }
    }
}

impl LocalCondition {
    /// Only the SDKs know the time and the day.
    fn needs_time(&self) -> bool {
        self.field == "context" || self.field.starts_with("context.")
    }

    /// Whether `not_equals` and `not_in` let a value pass. Names match whatever their case, as in the SDKs.
    /// Arguments don't, because a rule that lets only `rm /tmp/a` pass has to stop `rm /tmp/A`.
    fn accepts(&self, value: &Value, allowed: &Value) -> bool {
        const NAMES: [&str; 5] = ["tool_name", "agent_id", "session_id", "user_id", "role"];
        if NAMES.contains(&self.field.as_str()) {
            is_same(value, allowed)
        } else {
            value == allowed
        }
    }

    fn find_problem(&self) -> Option<String> {
        let LocalCondition {
            field,
            operator,
            value,
        } = self;
        if self.needs_time() {
            return Some(format!(
                "uses the field \"{field}\", which veto-bash can't check. Only the SDKs know the time and the day."
            ));
        }
        match (operator.as_str(), value) {
            ("equals" | "not_equals", _)
            | ("contains" | "not_contains" | "starts_with" | "ends_with", Value::String(_))
            | ("in" | "not_in", Value::Array(_)) => None,
            ("matches", Value::String(pattern)) => compile_pattern(pattern)
                .err()
                .map(|error| format!("has a pattern that veto-bash can't use: {error}")),
            ("contains" | "not_contains" | "starts_with" | "ends_with" | "matches", _) => Some(
                format!("compares {operator} with {value}. It needs text, in quotes."),
            ),
            ("in" | "not_in", _) => Some(format!(
                "compares {operator} with {value}. It needs a list."
            )),
            _ => Some(format!(
                "uses the operator \"{operator}\", which veto-bash can't check."
            )),
        }
    }
}

fn main() -> Result<()> {
    let args = env::args().skip(1).collect::<Vec<_>>();
    match args.first().map(String::as_str) {
        Some("mcp") => run_mcp_command(&args[1..]),
        Some("__refresh-policy") => run_internal_refresh_policy(&args[1..]),
        Some("__flush-audit") => run_internal_flush_audit(&args[1..]),
        _ => run_wrapper_command(args),
    }
}

fn run_wrapper_command(args: Vec<String>) -> Result<()> {
    let parsed = parse_wrapper_args(&args)?;
    let cwd = env::current_dir().context("Failed to determine current working directory")?;
    let invocation = resolve_invocation(&parsed.bash_argv, &cwd, true)?;
    let result = execute_guarded_bash(
        invocation,
        &parsed.options,
        &cwd,
        &cwd,
        ExecutionMode::Passthrough,
    )?;
    exit_with_result(result)
}

fn run_mcp_command(args: &[String]) -> Result<()> {
    match args.first().map(String::as_str) {
        Some("serve") => run_mcp_serve(&args[1..]),
        Some("init") => run_mcp_init(&args[1..]),
        Some(other) => Err(anyhow!("Unknown mcp subcommand: {other}")),
        None => Err(anyhow!("Usage: veto-bash mcp <serve|init>")),
    }
}

fn run_mcp_init(args: &[String]) -> Result<()> {
    let mut output_path: Option<PathBuf> = None;
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--output" => {
                let value = args
                    .get(index + 1)
                    .ok_or_else(|| anyhow!("Missing value for --output"))?;
                output_path = Some(PathBuf::from(value));
                index += 2;
            }
            other => return Err(anyhow!("Unknown mcp init flag: {other}")),
        }
    }

    let generic = serde_json::to_string_pretty(&json!({
        "mcpServers": {
            "veto-bash": {
                "command": "veto-bash",
                "args": ["mcp", "serve"],
                "env": {
                    "VETO_BASH_REAL_BASH": "/bin/bash"
                }
            }
        }
    }))?;

    let claude_code = serde_json::to_string_pretty(&json!({
        "mcpServers": {
            "veto-bash": {
                "command": "veto-bash",
                "args": ["mcp", "serve"],
                "env": {
                    "VETO_BASH_REAL_BASH": "/bin/bash"
                }
            }
        }
    }))?;

    let rendered = format!(
        "# generic MCP JSON\n{}\n\n# Claude Code MCP JSON\n{}\n",
        generic, claude_code,
    );

    if let Some(path) = output_path {
        fs::write(&path, rendered.as_bytes())
            .with_context(|| format!("Failed to write {}", path.display()))?;
        println!("Wrote MCP setup snippets to {}", path.display());
    } else {
        print!("{}", rendered);
    }

    Ok(())
}

fn run_mcp_serve(args: &[String]) -> Result<()> {
    let parsed = parse_wrapper_args(args)?;
    let current_dir =
        env::current_dir().context("Failed to determine current working directory")?;
    let stdin = io::stdin();
    let mut reader = stdin.lock();
    let stdout = io::stdout();
    let mut writer = stdout.lock();

    loop {
        let Some((message, framing)) = read_mcp_message(&mut reader)? else {
            break;
        };

        let id = message.get("id").cloned();
        let method = message
            .get("method")
            .and_then(Value::as_str)
            .unwrap_or_default();

        match method {
            "initialize" => {
                if let Some(id) = id {
                    write_mcp_message(
                        &mut writer,
                        &json!({
                            "jsonrpc": "2.0",
                            "id": id,
                            "result": {
                                "protocolVersion": "2024-11-05",
                                "capabilities": { "tools": { "listChanged": false } },
                                "serverInfo": { "name": "veto-bash", "version": "0.1.0" }
                            }
                        }),
                        framing,
                    )?;
                }
            }
            "notifications/initialized" => {}
            "ping" => {
                if let Some(id) = id {
                    write_mcp_message(
                        &mut writer,
                        &json!({ "jsonrpc": "2.0", "id": id, "result": {} }),
                        framing,
                    )?;
                }
            }
            "tools/list" => {
                if let Some(id) = id {
                    write_mcp_message(
                        &mut writer,
                        &json!({
                            "jsonrpc": "2.0",
                            "id": id,
                            "result": {
                                "tools": [{
                                    "name": "bash_exec",
                                    "description": "Execute guarded bash argv through the Veto Bash runtime. Pass bash argv without the executable, for example ['-lc', 'echo hello'] or ['script.sh']. Interactive shells are rejected in MCP mode.",
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {
                                            "argv": { "type": "array", "items": { "type": "string" } },
                                            "cwd": { "type": "string" },
                                            "stdin": { "type": "string" }
                                        },
                                        "required": ["argv"]
                                    }
                                }]
                            }
                        }),
                        framing,
                    )?;
                }
            }
            "tools/call" => {
                if let Some(id) = id {
                    let payload = match handle_mcp_tools_call(&message, &id, &parsed, &current_dir)
                    {
                        Ok(payload) => payload,
                        Err(McpCallError::InvalidRequest(message)) => {
                            mcp_error_response(id.clone(), -32602, &message)
                        }
                        Err(McpCallError::ToolFailure(message)) => {
                            mcp_error_response(id.clone(), -32000, &message)
                        }
                    };
                    write_mcp_message(&mut writer, &payload, framing)?;
                }
            }
            _ => {
                if let Some(id) = id {
                    write_mcp_message(
                        &mut writer,
                        &json!({
                            "jsonrpc": "2.0",
                            "id": id,
                            "error": { "code": -32601, "message": format!("Unsupported method: {method}") }
                        }),
                        framing,
                    )?;
                }
            }
        }
    }

    Ok(())
}

enum McpCallError {
    InvalidRequest(String),
    ToolFailure(String),
}

fn handle_mcp_tools_call(
    message: &Value,
    id: &Value,
    parsed: &ParsedWrapperArgs,
    current_dir: &Path,
) -> std::result::Result<Value, McpCallError> {
    let params = message
        .get("params")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    let tool_name = params
        .get("name")
        .and_then(Value::as_str)
        .unwrap_or_default();
    if tool_name != "bash_exec" {
        return Err(McpCallError::InvalidRequest(format!(
            "Unknown tool: {tool_name}"
        )));
    }

    let args_value = params
        .get("arguments")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    let bash_argv = args_value
        .get("argv")
        .and_then(Value::as_array)
        .ok_or_else(|| {
            McpCallError::InvalidRequest(
                "tools/call arguments.argv must be an array of strings".to_string(),
            )
        })?
        .iter()
        .map(|value| {
            value.as_str().map(str::to_string).ok_or_else(|| {
                McpCallError::InvalidRequest("argv entries must be strings".to_string())
            })
        })
        .collect::<std::result::Result<Vec<_>, _>>()?;
    let stdin_text = args_value
        .get("stdin")
        .and_then(Value::as_str)
        .map(str::to_string);
    let cwd = args_value
        .get("cwd")
        .and_then(Value::as_str)
        .map(PathBuf::from)
        .unwrap_or_else(|| current_dir.to_path_buf());
    let invocation = resolve_invocation_with_supplied_stdin(&bash_argv, &cwd, stdin_text)
        .map_err(|error| McpCallError::InvalidRequest(error.to_string()))?;
    let result = execute_guarded_bash(
        invocation,
        &parsed.options,
        current_dir,
        &cwd,
        ExecutionMode::Capture,
    )
    .map_err(|error| McpCallError::ToolFailure(error.to_string()))?;
    Ok(mcp_tools_call_result_response(id.clone(), result))
}

fn mcp_tools_call_result_response(id: Value, result: GuardedExecutionResult) -> Value {
    match result {
        GuardedExecutionResult::ExecutedCapture(data) => json!({
            "jsonrpc": "2.0",
            "id": id,
            "result": {
                "content": [{
                    "type": "text",
                    "text": format!("exitCode: {}\nstdout:\n{}\nstderr:\n{}", data.status_code, data.stdout, data.stderr)
                }]
            }
        }),
        GuardedExecutionResult::Denied(message) => json!({
            "jsonrpc": "2.0",
            "id": id,
            "result": {
                "content": [{ "type": "text", "text": message }],
                "isError": true
            }
        }),
        GuardedExecutionResult::ExecutedPassthrough(_) => json!({
            "jsonrpc": "2.0",
            "id": id,
            "result": {
                "content": [{ "type": "text", "text": "Passthrough execution is not available in MCP mode." }],
                "isError": true
            }
        }),
    }
}

fn mcp_error_response(id: Value, code: i32, message: &str) -> Value {
    json!({
        "jsonrpc": "2.0",
        "id": id,
        "error": {
            "code": code,
            "message": message
        }
    })
}

fn parse_wrapper_args(args: &[String]) -> Result<ParsedWrapperArgs> {
    let mut api_key = env::var("VETO_API_KEY").ok();
    let mut api_url = env::var("VETO_API_URL").unwrap_or_else(|_| DEFAULT_API_URL.to_string());
    // A remembered answer hides repeats from limits on calls and from an emergency stop.
    let mut cache_ttl_seconds = 0_u64;
    let mut offline = false;
    let mut index = 0;

    while index < args.len() {
        match args[index].as_str() {
            "--" => {
                return Ok(ParsedWrapperArgs {
                    options: WrapperOptions {
                        api_key,
                        api_url,
                        cache_ttl_seconds,
                        offline,
                    },
                    bash_argv: args[index + 1..].to_vec(),
                });
            }
            "--veto-api-key" => {
                let value = args
                    .get(index + 1)
                    .ok_or_else(|| anyhow!("Missing value for --veto-api-key"))?;
                api_key = Some(value.clone());
                index += 2;
            }
            "--veto-api-url" => {
                let value = args
                    .get(index + 1)
                    .ok_or_else(|| anyhow!("Missing value for --veto-api-url"))?;
                api_url = value.trim_end_matches('/').to_string();
                index += 2;
            }
            "--cache-ttl" => {
                let value = args
                    .get(index + 1)
                    .ok_or_else(|| anyhow!("Missing value for --cache-ttl"))?;
                cache_ttl_seconds = value
                    .parse::<u64>()
                    .with_context(|| format!("Invalid --cache-ttl value: {value}"))?;
                index += 2;
            }
            "--offline" => {
                offline = true;
                index += 1;
            }
            _ => break,
        }
    }

    Ok(ParsedWrapperArgs {
        options: WrapperOptions {
            api_key,
            api_url,
            cache_ttl_seconds,
            offline,
        },
        bash_argv: args[index..].to_vec(),
    })
}

/// Reads the options in the order of parse_long_options and parse_shell_options in bash's shell.c.
fn find_bash_words(bash_argv: &[String]) -> Result<BashWords> {
    let mut words = BashWords::default();
    let mut index = 0;

    while let Some(word) = bash_argv.get(index).filter(|word| word.starts_with('-')) {
        let name = word.strip_prefix("--").unwrap_or(&word[1..]);
        match name {
            "rcfile" | "init-file" => {
                index += 1;
                if index == bash_argv.len() {
                    return Err(anyhow!("Missing file after {word}"));
                }
                words.startup_file = Some(index);
            }
            "help" | "version" => words.only_prints = true,
            name if PLAIN_LONG_OPTIONS.contains(&name) => {}
            _ if word.starts_with("--") && word != "--" => return Err(unreadable_option(word)),
            _ => break,
        }
        index += 1;
    }
    if words.only_prints {
        return Ok(words);
    }

    let mut has_command = false;
    while let Some(group) = bash_argv
        .get(index)
        .filter(|word| word.starts_with(['-', '+']))
    {
        index += 1;
        if group == "-" || group == "--" {
            break;
        }
        if group.starts_with("--") {
            return Err(unreadable_option(group));
        }
        for letter in group[1..].chars() {
            match letter {
                'c' => has_command = true,
                's' => words.reads_stdin = true,
                'o' | 'O' => index = bash_argv.len().min(index + 1),
                letter if PLAIN_SHORT_OPTIONS.contains(letter) => {}
                letter => return Err(unreadable_option(&format!("{}{letter}", &group[..1]))),
            }
        }
    }

    if has_command {
        if index == bash_argv.len() {
            return Err(anyhow!("Missing command after -c"));
        }
        words.command = Some(index);
    } else if !words.reads_stdin && index < bash_argv.len() {
        words.script = Some(index);
    }
    Ok(words)
}

fn unreadable_option(option: &str) -> anyhow::Error {
    anyhow!(
        "Veto can't tell what bash would run, because it doesn't know the option {option} in this place. \
         Leave it out, or put long options such as --norc before short ones such as -c."
    )
}

fn resolve_invocation_with_supplied_stdin(
    bash_argv: &[String],
    cwd: &Path,
    stdin_override: Option<String>,
) -> Result<Invocation> {
    resolve_invocation_internal(bash_argv, cwd, stdin_override)
}

fn resolve_invocation(
    bash_argv: &[String],
    cwd: &Path,
    allow_stdin_read: bool,
) -> Result<Invocation> {
    let stdin_override = if allow_stdin_read && !io::stdin().is_terminal() {
        let mut buffer = String::new();
        io::stdin().read_to_string(&mut buffer)?;
        Some(buffer)
    } else {
        None
    };
    resolve_invocation_internal(bash_argv, cwd, stdin_override)
}

fn resolve_invocation_internal(
    bash_argv: &[String],
    cwd: &Path,
    stdin_text: Option<String>,
) -> Result<Invocation> {
    let words = find_bash_words(bash_argv)?;
    let bash_argv = bash_argv.to_vec();
    if words.only_prints {
        return Ok(Invocation::Interactive {
            bash_argv,
            startup: None,
        });
    }

    let startup = words
        .startup_file
        .map(|index| read_startup_file(&bash_argv, index, cwd))
        .transpose()?;
    if let Some(index) = words.command {
        return Ok(Invocation::Command {
            command: bash_argv[index].clone(),
            bash_argv,
            startup,
        });
    }
    if let Some(index) = words.script {
        let script_path = full_path(cwd, &bash_argv[index]);
        return Ok(Invocation::ScriptFile {
            command: read_script(&script_path)?,
            script_path: script_path.to_string_lossy().to_string(),
            bash_argv,
            startup,
        });
    }
    Ok(match stdin_text {
        Some(stdin_text) if words.reads_stdin || !stdin_text.is_empty() => Invocation::Stdin {
            command: without_nul_bytes(&stdin_text),
            stdin_text,
            bash_argv,
            startup,
        },
        _ => Invocation::Interactive { bash_argv, startup },
    })
}

/// A rule on /srv/jobs/ has to match `bash ./jobs/job.sh` as well as `bash jobs/job.sh`.
fn full_path(cwd: &Path, name: &str) -> PathBuf {
    cwd.join(name).components().collect()
}

/// Bash skips these bytes, so a rule has to see the text without them.
fn without_nul_bytes(text: &str) -> String {
    text.replace('\0', "")
}

fn read_script(script_path: &Path) -> Result<String> {
    let name = script_path.display();
    if is_pipe(script_path) {
        return Err(anyhow!(
            "{name} is a pipe, so bash would read other text from it than Veto checked. \
             Save the script to a file, or send it to bash -s."
        ));
    }
    fs::read_to_string(script_path)
        .map(|text| without_nul_bytes(&text))
        .with_context(|| format!("Failed to read bash script {name}"))
}

/// A file that isn't there has no text, because bash then has nothing to run from it.
fn read_startup_file(bash_argv: &[String], index: usize, cwd: &Path) -> Result<StartupFile> {
    let option = &bash_argv[index - 1];
    let name = &bash_argv[index];
    let path = match name.strip_prefix('~') {
        Some(rest) if rest.is_empty() || rest.starts_with('/') => {
            let home = env::var("HOME").context("HOME environment variable is not set")?;
            full_path(cwd, &(home + rest))
        }
        Some(_) => {
            return Err(anyhow!(
                "Veto can't tell which file {option} {name} is. Write its full path."
            ))
        }
        None => full_path(cwd, name),
    };
    let is_pipe = is_pipe(&path);
    let text = match fs::read(&path) {
        Ok(bytes) => without_nul_bytes(&String::from_utf8_lossy(&bytes)),
        Err(error) if error.kind() == io::ErrorKind::NotFound => String::new(),
        Err(error) => {
            return Err(anyhow!(
                "Veto can't read {}, which bash would run first: {error}. Fix the file, or leave out {option}.",
                path.display()
            ))
        }
    };
    Ok(StartupFile {
        index,
        path,
        text,
        is_pipe,
    })
}

fn is_pipe(path: &Path) -> bool {
    fs::metadata(path).is_ok_and(|metadata| metadata.file_type().is_fifo())
}

impl Invocation {
    fn argv_and_startup(&self) -> (&[String], Option<&StartupFile>) {
        match self {
            Invocation::Interactive { bash_argv, startup }
            | Invocation::Command {
                bash_argv, startup, ..
            }
            | Invocation::ScriptFile {
                bash_argv, startup, ..
            }
            | Invocation::Stdin {
                bash_argv, startup, ..
            } => (bash_argv, startup.as_ref()),
        }
    }

    /// Bash reads its files again, so they have to hold the text that was checked.
    fn refuse_changed_files(&self, cwd: &Path) -> Result<()> {
        let mut changed = None;
        if let Invocation::ScriptFile {
            command,
            script_path,
            ..
        } = self
        {
            let script_path = Path::new(script_path);
            if read_script(script_path)? != *command {
                changed = Some(script_path);
            }
        }
        let (bash_argv, startup) = self.argv_and_startup();
        if let Some(startup) = startup.filter(|startup| !startup.is_pipe) {
            if read_startup_file(bash_argv, startup.index, cwd)?.text != startup.text {
                changed = Some(&startup.path);
            }
        }
        match changed {
            Some(path) => Err(anyhow!(
                "{} changed while Veto was checking it, so nothing ran. Run the command again.",
                path.display()
            )),
            None => Ok(()),
        }
    }
}

/// Returns every text that has to be allowed before bash runs, and the startup file if the text includes it.
/// A command is checked on its own too, so that the file can't keep a rule such as `starts_with` from matching it.
fn validation_args_from_invocation<'a>(
    invocation: &'a Invocation,
    cwd: &Path,
) -> Vec<(ValidationArgs, Option<&'a StartupFile>)> {
    let (bash_argv, startup) = invocation.argv_and_startup();
    let (command, shell_mode, script_path, stdin) = match invocation {
        Invocation::Interactive { .. } => (None, "", None, None),
        Invocation::Command { command, .. } => (Some(command), "command", None, None),
        Invocation::ScriptFile {
            command,
            script_path,
            ..
        } => (
            Some(command),
            "script-file",
            Some(script_path.clone()),
            None,
        ),
        Invocation::Stdin { command, .. } => (Some(command), "stdin", None, Some(true)),
    };
    let args = |command: String, shell_mode: &str, script_path| ValidationArgs {
        command,
        cwd: cwd.to_string_lossy().to_string(),
        argv: bash_argv.to_vec(),
        shell_mode: shell_mode.to_string(),
        script_path,
        stdin,
    };

    let mut checks = Vec::new();
    if let Some(command) = command {
        checks.push((args(command.clone(), shell_mode, script_path), None));
    }
    if let Some(startup) = startup.filter(|startup| !startup.text.is_empty()) {
        let text = match command {
            Some(command) => format!("{}\n{command}", startup.text),
            None => startup.text.clone(),
        };
        let path = startup.path.to_string_lossy().to_string();
        checks.push((args(text, "script-file", Some(path)), Some(startup)));
    }
    checks
}

fn validation_context_from_args(args: &ValidationArgs) -> ValidationContext {
    ValidationContext {
        session_id: env::var("VETO_SESSION_ID").ok(),
        agent_id: env::var("VETO_AGENT_ID").ok(),
        user_id: env::var("VETO_USER_ID").ok(),
        role: env::var("VETO_ROLE").ok(),
        cwd: args.cwd.clone(),
        shell_mode: args.shell_mode.clone(),
        bash_argv: args.argv.clone(),
        script_path: args.script_path.clone(),
    }
}

enum ExecutionMode {
    Passthrough,
    Capture,
}

enum GuardedExecutionResult {
    ExecutedPassthrough(i32),
    ExecutedCapture(CaptureExecutionResult),
    Denied(String),
}

fn execute_guarded_bash(
    invocation: Invocation,
    options: &WrapperOptions,
    start_dir: &Path,
    cwd: &Path,
    mode: ExecutionMode,
) -> Result<GuardedExecutionResult> {
    let current_exe = env::current_exe().context("Failed to determine current executable")?;
    let real_bash = resolve_real_bash()?;

    let is_session = matches!(invocation, Invocation::Interactive { .. });
    if is_session && matches!(mode, ExecutionMode::Capture) {
        return Ok(GuardedExecutionResult::Denied(
            "[veto-bash] Interactive bash sessions are not exposed through MCP mode.".to_string(),
        ));
    }
    let checks = validation_args_from_invocation(&invocation, cwd);
    // Nothing checks what's typed in a terminal, so checking its startup file would only keep editors from opening one.
    if checks.is_empty() || (is_session && io::stdin().is_terminal()) {
        return run_bash(&invocation, &real_bash, cwd, mode);
    }

    let api_key_namespace = derive_api_key_namespace(options.api_key.as_deref())?;
    let requested_mode = if options.offline {
        "offline"
    } else if options.api_key.is_some() {
        "cloud"
    } else {
        "local"
    };
    let local_projects = find_local_projects(start_dir, cwd)?;
    for (validation_args, startup) in &checks {
        let validation_context = validation_context_from_args(validation_args);
        let cache_key = CacheKeyInput {
            requested_mode: requested_mode.to_string(),
            api_url: Some(options.api_url.clone()),
            api_key_namespace: api_key_namespace.clone(),
            command: validation_args.command.clone(),
            cwd: validation_args.cwd.clone(),
            bash_argv: validation_args.argv.clone(),
            shell_mode: validation_args.shell_mode.clone(),
            script_path: validation_args.script_path.clone(),
            veto_dir: local_projects
                .first()
                .map(|project| project.veto_dir.to_string_lossy().to_string()),
            agent_id: validation_context.agent_id.clone(),
            session_id: validation_context.session_id.clone(),
            user_id: validation_context.user_id.clone(),
            role: validation_context.role.clone(),
        };

        let cached = if options.cache_ttl_seconds > 0 {
            load_cached_decision(&cache_key)?
        } else {
            None
        };
        let decision = match cached {
            Some(cached) => cached,
            None => {
                let decision = decide(
                    validation_args,
                    &validation_context,
                    options,
                    &local_projects,
                    api_key_namespace.as_deref(),
                    &current_exe,
                )?;
                append_audit_event(
                    &decision,
                    validation_args,
                    options,
                    api_key_namespace.as_deref(),
                )?;
                maybe_spawn_audit_flush(&current_exe, options, api_key_namespace.as_deref())?;
                if should_cache_decision(options.cache_ttl_seconds, &decision) {
                    store_cached_decision(&cache_key, &decision, options.cache_ttl_seconds)?;
                }
                decision
            }
        };
        if decision.decision != "allow" {
            let mut message = format_decision_message(&decision);
            if let Some(startup) = startup {
                message.push_str(&format!(
                    "[veto-bash] This is about {}, which bash runs first. Change that file, or leave it out.\n",
                    startup.path.display()
                ));
            }
            return Ok(GuardedExecutionResult::Denied(message));
        }
    }

    invocation.refuse_changed_files(cwd)?;
    run_bash(&invocation, &real_bash, cwd, mode)
}

fn run_bash(
    invocation: &Invocation,
    real_bash: &Path,
    cwd: &Path,
    mode: ExecutionMode,
) -> Result<GuardedExecutionResult> {
    let (bash_argv, startup) = invocation.argv_and_startup();
    let mut bash_argv = bash_argv.to_vec();
    let mut copy = None;
    if let Some(startup) = startup.filter(|startup| startup.is_pipe) {
        let file = PrivateCopy::of(&startup.text)?;
        bash_argv[startup.index] = file.path.to_string_lossy().to_string();
        copy = Some(file);
    }
    let stdin_text = match invocation {
        Invocation::Stdin { stdin_text, .. } => Some(stdin_text.as_str()),
        Invocation::Interactive { .. } if !io::stdin().is_terminal() => Some(""),
        _ => None,
    };

    let result = match mode {
        ExecutionMode::Passthrough => exec_passthrough(real_bash, &bash_argv, stdin_text, cwd)
            .map(GuardedExecutionResult::ExecutedPassthrough),
        ExecutionMode::Capture => exec_capture(real_bash, &bash_argv, stdin_text, cwd)
            .map(GuardedExecutionResult::ExecutedCapture),
    };
    drop(copy);
    result
}

/// A copy of text that bash can't read again. Only this user can read it, and it's gone when bash ends.
struct PrivateCopy {
    path: PathBuf,
}

impl PrivateCopy {
    fn of(text: &str) -> Result<Self> {
        let path = home_relative(&format!(
            ".veto/cache/startup-{}-{}.sh",
            process::id(),
            now_ms()
        ))?;
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)?;
        let copy = Self { path };
        file.write_all(text.as_bytes())?;
        Ok(copy)
    }
}

impl Drop for PrivateCopy {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.path);
    }
}

fn decide(
    validation_args: &ValidationArgs,
    validation_context: &ValidationContext,
    options: &WrapperOptions,
    local_projects: &[LocalProject],
    api_key_namespace: Option<&str>,
    current_exe: &Path,
) -> Result<TerminalDecision> {
    let evaluate_locally = |source: &str| {
        evaluate_local_projects(local_projects, validation_args, validation_context, source)
    };
    if options.offline {
        if local_projects.is_empty() {
            return Err(anyhow!(
                "Offline mode requested but no local veto/veto.config.yaml was found."
            ));
        }
        return evaluate_locally("local");
    }

    if let Some(api_key) = options.api_key.as_deref() {
        let policy_state = maybe_get_cloud_policy(options, api_key_namespace, current_exe)?;
        if let Some(policy) = policy_state
            .as_ref()
            .and_then(|state| state.policy_if_usable())
        {
            if let Some(refusal) = refuse_by_cached_policy(validation_args, policy)? {
                return Ok(refusal);
            }
        }

        match validate_with_cloud(options, api_key, validation_args, validation_context) {
            Ok(response) => return resolve_cloud_response(response, options, api_key),
            Err(error) if error.network => {
                if local_projects.is_empty() {
                    return Err(anyhow!(
                        "Cloud validation failed and no local veto project was found: {}",
                        error.message
                    ));
                }
                return evaluate_locally("cloud-fallback-local");
            }
            Err(error) => return Err(anyhow!("Cloud validation failed: {}", error.message)),
        }
    }

    if !local_projects.is_empty() {
        return evaluate_locally("local");
    }

    Err(anyhow!(
        "No Veto policy source configured. Make one with: npx --package veto-cli@latest veto init"
    ))
}

fn format_decision_message(decision: &TerminalDecision) -> String {
    let mut lines = vec![format!(
        "[veto-bash] {}",
        decision
            .reason
            .clone()
            .unwrap_or_else(|| "Blocked by policy.".to_string())
    )];
    if let Some(denial) = decision.denial.as_ref() {
        if !denial.suggested_fixes.is_empty() {
            lines.push(format!(
                "[veto-bash] fixes: {}",
                denial.suggested_fixes.join(" | ")
            ));
        }
        if let Some(docs_url) = denial.docs_url.as_ref() {
            lines.push(format!("[veto-bash] docs: {docs_url}"));
        }
    }
    format!("{}\n", lines.join("\n"))
}

fn resolve_cloud_response(
    response: ValidateResponse,
    options: &WrapperOptions,
    api_key: &str,
) -> Result<TerminalDecision> {
    match response.decision.as_str() {
        "allow" => Ok(TerminalDecision {
            decision: "allow".to_string(),
            reason: response.reason,
            denial: None,
            source: "cloud".to_string(),
            from_approval_flow: false,
        }),
        "deny" => Ok(TerminalDecision {
            decision: "deny".to_string(),
            reason: response.reason,
            denial: response.denial,
            source: "cloud".to_string(),
            from_approval_flow: false,
        }),
        "require_approval" => {
            let approval_id = response.approval_id.ok_or_else(|| {
                anyhow!("Approval required but no approval id was returned by the server.")
            })?;
            let record = poll_approval(options, api_key, &approval_id)?;
            if record.status == "approved" {
                Ok(TerminalDecision {
                    decision: "allow".to_string(),
                    reason: Some(format!(
                        "Approved by human{}",
                        record
                            .resolved_by
                            .as_ref()
                            .map(|value| format!(": {value}"))
                            .unwrap_or_default()
                    )),
                    denial: None,
                    source: "cloud".to_string(),
                    from_approval_flow: true,
                })
            } else {
                Ok(TerminalDecision {
                    decision: "deny".to_string(),
                    reason: Some(format!(
                        "Approval {}: {}",
                        record.status,
                        response
                            .reason
                            .unwrap_or_else(|| "no reason provided".to_string())
                    )),
                    denial: response.denial,
                    source: "cloud".to_string(),
                    from_approval_flow: true,
                })
            }
        }
        other => Err(anyhow!("Unsupported cloud decision: {other}")),
    }
}

struct PolicyState {
    policy: Option<CloudPolicy>,
    freshness: PolicyFreshness,
}

impl PolicyState {
    fn policy_if_usable(&self) -> Option<&CloudPolicy> {
        if self.freshness == PolicyFreshness::Missing || self.freshness == PolicyFreshness::Expired
        {
            None
        } else {
            self.policy.as_ref()
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum PolicyFreshness {
    Missing,
    Fresh,
    Stale,
    Expired,
}

fn maybe_get_cloud_policy(
    options: &WrapperOptions,
    api_key_namespace: Option<&str>,
    current_exe: &Path,
) -> Result<Option<PolicyState>> {
    let Some(api_key_namespace) = api_key_namespace else {
        return Ok(None);
    };
    let key = PolicyCacheKey {
        api_url: options.api_url.clone(),
        api_key_namespace: api_key_namespace.to_string(),
        tool_name: TOOL_NAME.to_string(),
    };
    let now = now_ms();
    let entry = load_policy_entry(&key)?;
    let state = match entry {
        None => {
            spawn_policy_refresh(current_exe, options)?;
            PolicyState {
                policy: None,
                freshness: PolicyFreshness::Missing,
            }
        }
        Some(entry) if now < entry.stale_at_ms => PolicyState {
            policy: Some(entry.policy),
            freshness: PolicyFreshness::Fresh,
        },
        Some(entry) if now < entry.expired_at_ms => {
            spawn_policy_refresh(current_exe, options)?;
            PolicyState {
                policy: Some(entry.policy),
                freshness: PolicyFreshness::Stale,
            }
        }
        Some(_) => {
            spawn_policy_refresh(current_exe, options)?;
            PolicyState {
                policy: None,
                freshness: PolicyFreshness::Expired,
            }
        }
    };
    Ok(Some(state))
}

fn supported_cloud_policy(policy: &CloudPolicy) -> bool {
    policy.is_active != Some(false)
        && policy.mode == "deterministic"
        && policy.session_constraints.is_none()
        && policy.rate_limits.is_none()
}

impl PolicyConstraint {
    /// True when the server refuses every command that fails this limit. Otherwise only the server can tell.
    fn can_refuse(&self) -> bool {
        self.enabled
            && matches!(self.action.as_deref(), None | Some("deny"))
            && self.dynamic_minimum.is_none()
            && self.dynamic_maximum.is_none()
            && self.other.values().all(Value::is_null)
    }
}

/// Never allows a command, because the server also checks what a cached policy can't know, such as an emergency stop.
fn refuse_by_cached_policy(
    validation_args: &ValidationArgs,
    policy: &CloudPolicy,
) -> Result<Option<TerminalDecision>> {
    if !supported_cloud_policy(policy) {
        return Ok(None);
    }

    let args_value = serde_json::to_value(validation_args)?;
    for constraint in policy
        .constraints
        .iter()
        .filter(|constraint| constraint.can_refuse())
    {
        let outcome = evaluate_constraint(args_value.get(&constraint.argument_name), constraint)?;
        if !outcome.passed {
            return Ok(Some(TerminalDecision {
                decision: outcome.decision,
                reason: Some(format!(
                    "Argument '{}' failed: {}",
                    constraint.argument_name,
                    outcome
                        .reason
                        .unwrap_or_else(|| "constraint failed".to_string())
                )),
                denial: None,
                source: "cloud-policy-cache".to_string(),
                from_approval_flow: false,
            }));
        }
    }
    Ok(None)
}

#[derive(Clone, Debug)]
struct ConstraintOutcome {
    passed: bool,
    decision: String,
    reason: Option<String>,
}

fn evaluate_constraint(
    value: Option<&Value>,
    constraint: &PolicyConstraint,
) -> Result<ConstraintOutcome> {
    if value.is_none() || value == Some(&Value::Null) {
        if constraint.required == Some(true) && value.is_none() {
            return Ok(ConstraintOutcome {
                passed: false,
                decision: constraint
                    .action
                    .clone()
                    .unwrap_or_else(|| "deny".to_string()),
                reason: Some("required value missing".to_string()),
            });
        }
        if constraint.not_null == Some(true) && value == Some(&Value::Null) {
            return Ok(ConstraintOutcome {
                passed: false,
                decision: constraint
                    .action
                    .clone()
                    .unwrap_or_else(|| "deny".to_string()),
                reason: Some("value cannot be null".to_string()),
            });
        }
        return Ok(ConstraintOutcome {
            passed: true,
            decision: "allow".to_string(),
            reason: None,
        });
    }

    let value = value.expect("checked above");
    if let Some(number) = value.as_f64() {
        if let Some(limit) = constraint.greater_than {
            if number <= limit {
                return Ok(ConstraintOutcome {
                    passed: false,
                    decision: constraint
                        .action
                        .clone()
                        .unwrap_or_else(|| "deny".to_string()),
                    reason: Some(format!("value {number} must be greater than {limit}")),
                });
            }
        }
        if let Some(limit) = constraint.less_than {
            if number >= limit {
                return Ok(ConstraintOutcome {
                    passed: false,
                    decision: constraint
                        .action
                        .clone()
                        .unwrap_or_else(|| "deny".to_string()),
                    reason: Some(format!("value {number} must be less than {limit}")),
                });
            }
        }
        if let Some(limit) = constraint.greater_than_or_equal {
            if number < limit {
                return Ok(ConstraintOutcome {
                    passed: false,
                    decision: constraint
                        .action
                        .clone()
                        .unwrap_or_else(|| "deny".to_string()),
                    reason: Some(format!("value {number} must be >= {limit}")),
                });
            }
        }
        if let Some(limit) = constraint.less_than_or_equal {
            if number > limit {
                return Ok(ConstraintOutcome {
                    passed: false,
                    decision: constraint
                        .action
                        .clone()
                        .unwrap_or_else(|| "deny".to_string()),
                    reason: Some(format!("value {number} must be <= {limit}")),
                });
            }
        }
        if let Some(minimum) = constraint.minimum {
            if number < minimum {
                return Ok(ConstraintOutcome {
                    passed: false,
                    decision: constraint
                        .action
                        .clone()
                        .unwrap_or_else(|| "deny".to_string()),
                    reason: Some(format!("value {number} must be >= {minimum}")),
                });
            }
        }
        if let Some(maximum) = constraint.maximum {
            if number > maximum {
                return Ok(ConstraintOutcome {
                    passed: false,
                    decision: constraint
                        .action
                        .clone()
                        .unwrap_or_else(|| "deny".to_string()),
                    reason: Some(format!("value {number} must be <= {maximum}")),
                });
            }
        }
    }

    if let Some(string) = value.as_str() {
        // The server counts UTF-16 units, as JavaScript does.
        let length = string.encode_utf16().count();
        if let Some(min) = constraint.min_length {
            if length < min {
                return Ok(ConstraintOutcome {
                    passed: false,
                    decision: constraint
                        .action
                        .clone()
                        .unwrap_or_else(|| "deny".to_string()),
                    reason: Some(format!("length {length} is less than minimum {min}")),
                });
            }
        }
        if let Some(max) = constraint.max_length {
            if length > max {
                return Ok(ConstraintOutcome {
                    passed: false,
                    decision: constraint
                        .action
                        .clone()
                        .unwrap_or_else(|| "deny".to_string()),
                    reason: Some(format!("length {length} exceeds maximum {max}")),
                });
            }
        }
        // The server's patterns are JavaScript. It decides where they can mean something else here.
        let pattern = constraint
            .regex
            .as_ref()
            .filter(|_| string.is_ascii())
            .and_then(|source| Some((source, Regex::new(source).ok()?)));
        if let Some((regex_source, regex)) = pattern {
            if !regex.is_match(string) {
                return Ok(ConstraintOutcome {
                    passed: false,
                    decision: constraint
                        .action
                        .clone()
                        .unwrap_or_else(|| "deny".to_string()),
                    reason: Some(format!("value does not match pattern {regex_source}")),
                });
            }
        }
        if let Some(allowed) = constraint.enum_values.as_ref() {
            if !allowed.iter().any(|entry| entry == string) {
                return Ok(ConstraintOutcome {
                    passed: false,
                    decision: constraint
                        .action
                        .clone()
                        .unwrap_or_else(|| "deny".to_string()),
                    reason: Some(format!("value '{string}' is not in allowed values")),
                });
            }
        }
    }

    if let Some(array) = value.as_array() {
        if let Some(min_items) = constraint.min_items {
            if array.len() < min_items {
                return Ok(ConstraintOutcome {
                    passed: false,
                    decision: constraint
                        .action
                        .clone()
                        .unwrap_or_else(|| "deny".to_string()),
                    reason: Some(format!(
                        "array has {} items, minimum is {min_items}",
                        array.len()
                    )),
                });
            }
        }
        if let Some(max_items) = constraint.max_items {
            if array.len() > max_items {
                return Ok(ConstraintOutcome {
                    passed: false,
                    decision: constraint
                        .action
                        .clone()
                        .unwrap_or_else(|| "deny".to_string()),
                    reason: Some(format!(
                        "array has {} items, maximum is {max_items}",
                        array.len()
                    )),
                });
            }
        }
    }

    if let Some(in_values) = constraint.in_values.as_ref() {
        if !in_values.iter().any(|candidate| candidate == value) {
            return Ok(ConstraintOutcome {
                passed: false,
                decision: constraint
                    .action
                    .clone()
                    .unwrap_or_else(|| "deny".to_string()),
                reason: Some("value is not in allowed list".to_string()),
            });
        }
    }
    if let Some(not_in_values) = constraint.not_in_values.as_ref() {
        if not_in_values.iter().any(|candidate| candidate == value) {
            return Ok(ConstraintOutcome {
                passed: false,
                decision: constraint
                    .action
                    .clone()
                    .unwrap_or_else(|| "deny".to_string()),
                reason: Some("value is in denied list".to_string()),
            });
        }
    }

    Ok(ConstraintOutcome {
        passed: true,
        decision: "allow".to_string(),
        reason: None,
    })
}

/// Applies the rules of every project as one set, so a command runs only when no project stops it.
fn evaluate_local_projects(
    projects: &[LocalProject],
    validation_args: &ValidationArgs,
    validation_context: &ValidationContext,
    source: &str,
) -> Result<TerminalDecision> {
    let mut rules = Vec::new();
    for project in projects {
        rules.extend(load_local_rules(project)?);
    }
    let context = rule_context(validation_args, validation_context)?;
    let mut first_block: Option<&LocalRule> = None;
    let mut first_approval: Option<&LocalRule> = None;
    let mut first_allow: Option<&LocalRule> = None;

    for rule in rules.iter().filter(|rule| rule.applies_to_bash()) {
        let matched = if !rule.conditions.is_empty() {
            rule.conditions
                .iter()
                .all(|condition| evaluate_local_condition(condition, &context))
        } else if !rule.condition_groups.is_empty() {
            rule.condition_groups.iter().any(|group| {
                group
                    .iter()
                    .all(|condition| evaluate_local_condition(condition, &context))
            })
        } else {
            true
        };
        if !matched {
            continue;
        }
        match rule.action.as_str() {
            "block" => {
                if first_block.is_none() {
                    first_block = Some(rule);
                }
            }
            "require_approval" => {
                if first_approval.is_none() {
                    first_approval = Some(rule);
                }
            }
            "allow" => {
                if first_allow.is_none() {
                    first_allow = Some(rule);
                }
            }
            _ => {}
        }
    }

    if let Some(rule) = first_block.or(first_approval).or(first_allow) {
        let reason = rule
            .description
            .clone()
            .or_else(|| rule.name.clone())
            .or_else(|| Some(rule.id.clone()));
        return Ok(match rule.action.as_str() {
            "allow" => TerminalDecision {
                decision: "allow".to_string(),
                reason,
                denial: None,
                source: source.to_string(),
                from_approval_flow: false,
            },
            "require_approval" => TerminalDecision {
                decision: "deny".to_string(),
                reason: Some(format!(
                    "Approval required: {}",
                    reason.unwrap_or_else(|| "Local rule requires human review".to_string())
                )),
                denial: Some(DenialDetails {
                    policy_id: Some(rule.id.clone()),
                    policy_name: rule.name.clone(),
                    severity: Some("require_approval".to_string()),
                    matched_condition: None,
                    suggested_fixes: Vec::new(),
                    docs_url: None,
                    input: None,
                }),
                source: source.to_string(),
                from_approval_flow: false,
            },
            _ => TerminalDecision {
                decision: "deny".to_string(),
                reason,
                denial: Some(DenialDetails {
                    policy_id: Some(rule.id.clone()),
                    policy_name: rule.name.clone(),
                    severity: Some("deny".to_string()),
                    matched_condition: None,
                    suggested_fixes: Vec::new(),
                    docs_url: None,
                    input: None,
                }),
                source: source.to_string(),
                from_approval_flow: false,
            },
        });
    }

    Ok(TerminalDecision {
        decision: "allow".to_string(),
        reason: None,
        denial: None,
        source: source.to_string(),
        from_approval_flow: false,
    })
}

/// The fields a rule can name, as in the SDKs.
fn rule_context(args: &ValidationArgs, context: &ValidationContext) -> Result<Value> {
    let arguments = serde_json::to_value(args)?;
    let mut fields = arguments.as_object().cloned().unwrap_or_default();
    fields.insert("tool_name".to_string(), json!(TOOL_NAME));
    fields.insert("arguments".to_string(), arguments);
    for (name, value) in [
        ("agent_id", &context.agent_id),
        ("session_id", &context.session_id),
        ("user_id", &context.user_id),
        ("role", &context.role),
    ] {
        if let Some(value) = value {
            fields.insert(name.to_string(), json!(value));
        }
    }
    Ok(Value::Object(fields))
}

fn evaluate_local_condition(condition: &LocalCondition, context: &Value) -> bool {
    if condition.needs_time() {
        return false;
    }
    let resolved = resolve_local_field(condition.field.as_str(), context);
    let Some(value) = resolved else {
        return match condition.operator.as_str() {
            "not_equals" => true,
            "not_in" => condition.value.is_array(),
            _ => false,
        };
    };
    match condition.operator.as_str() {
        "equals" => is_same(value, &condition.value),
        "not_equals" => !condition.accepts(value, &condition.value),
        "contains" => contains(value, &condition.value).unwrap_or(false),
        "not_contains" => contains(value, &condition.value).is_some_and(|found| !found),
        "starts_with" => value
            .as_str()
            .zip(condition.value.as_str())
            .map(|(lhs, rhs)| lhs.to_lowercase().starts_with(&rhs.to_lowercase()))
            .unwrap_or(false),
        "ends_with" => value
            .as_str()
            .zip(condition.value.as_str())
            .map(|(lhs, rhs)| lhs.to_lowercase().ends_with(&rhs.to_lowercase()))
            .unwrap_or(false),
        "matches" => value
            .as_str()
            .zip(condition.value.as_str())
            .map(|(lhs, rhs)| {
                compile_pattern(rhs)
                    .map(|regex| regex.is_match(lhs))
                    .unwrap_or(false)
            })
            .unwrap_or(false),
        "in" => condition
            .value
            .as_array()
            .map(|items| items.iter().any(|item| is_same(value, item)))
            .unwrap_or(false),
        "not_in" => condition
            .value
            .as_array()
            .map(|items| !items.iter().any(|item| condition.accepts(value, item)))
            .unwrap_or(false),
        _ => false,
    }
}

/// Text matches whatever its case, as in the SDKs.
fn is_same(value: &Value, expected: &Value) -> bool {
    match (value.as_str(), expected.as_str()) {
        (Some(value), Some(expected)) => value.to_lowercase() == expected.to_lowercase(),
        _ => value == expected,
    }
}

fn contains(value: &Value, expected: &Value) -> Option<bool> {
    match value {
        Value::String(text) => expected
            .as_str()
            .map(|part| text.to_lowercase().contains(&part.to_lowercase())),
        Value::Array(items) => Some(items.iter().any(|item| is_same(item, expected))),
        _ => None,
    }
}

fn compile_pattern(pattern: &str) -> std::result::Result<Regex, regex::Error> {
    RegexBuilder::new(pattern).case_insensitive(true).build()
}

fn resolve_local_field<'a>(path: &str, context: &'a Value) -> Option<&'a Value> {
    let mut current = context;
    for part in path.split('.') {
        current = current.get(part)?;
    }
    Some(current)
}

/// Fails when rules are missing or can't be applied, because skipping them would let commands through.
/// In log and shadow mode it says so instead, and returns the rules that can still block.
fn load_local_rules(project: &LocalProject) -> Result<Vec<LocalRule>> {
    let (rules, problems) = read_local_rules(project);
    let Some(first) = problems.first() else {
        return Ok(rules);
    };
    let Some(mode @ ("log" | "shadow")) = project.mode.as_deref() else {
        return Err(anyhow!("Veto couldn't load its rules. {first}"));
    };
    for problem in &problems {
        eprintln!("[veto-bash] Veto couldn't load its rules. {problem} The command isn't refused for this, because mode is {mode}.");
    }
    Ok(rules)
}

/// Returns the rules that can be read, and a sentence for everything that can't be used.
fn read_local_rules(project: &LocalProject) -> (Vec<LocalRule>, Vec<String>) {
    let rules_dir = &project.rules_dir;
    let mut rules = Vec::new();
    let mut problems = Vec::new();
    if !rules_dir.exists() {
        problems.push(format!(
            "{} doesn't exist. {HOW_TO_HAVE_NO_RULES}",
            rules_dir.display()
        ));
        return (rules, problems);
    }

    let max_depth = if project.recursive { usize::MAX } else { 1 };
    let mut file_count = 0;
    let entries = WalkDir::new(rules_dir)
        .follow_links(true)
        .max_depth(max_depth)
        .into_iter()
        .filter_entry(|entry| {
            entry.depth() == 0
                || !(is_editor_leftover(entry.path())
                    || entry.path_is_symlink() && leads_back_to(rules_dir, entry.path()))
        });
    for entry in entries {
        let entry = match entry {
            Ok(entry) => entry,
            Err(error) => {
                let path = error.path().unwrap_or(rules_dir);
                if error.loop_ancestor().is_none() && !is_harmless_link(path) {
                    let reason = error
                        .io_error()
                        .map_or_else(|| error.to_string(), ToString::to_string);
                    problems.push(format!("{} can't be read: {reason}", path.display()));
                }
                continue;
            }
        };
        let extension = extension_of(entry.path());
        if !entry.file_type().is_file() || (extension != "yaml" && extension != "yml") {
            continue;
        }
        file_count += 1;
        let (found, problem) = read_rule_file(entry.path());
        rules.extend(found);
        problems.extend(problem);
    }

    if file_count == 0 && problems.is_empty() {
        problems.push(format!(
            "{} has no rule files. {HOW_TO_HAVE_NO_RULES}",
            rules_dir.display()
        ));
    }
    (rules, problems)
}

fn extension_of(path: &Path) -> String {
    path.extension()
        .and_then(|value| value.to_str())
        .unwrap_or_default()
        .to_ascii_lowercase()
}

/// Emacs leaves a `.#name` link next to a file that's being edited, and macOS a `._name` file next to a copied one.
fn is_editor_leftover(path: &Path) -> bool {
    path.file_name().is_some_and(|name| {
        let name = name.to_string_lossy();
        name.starts_with(".#") || name.starts_with("._")
    })
}

fn leads_back_to(rules_dir: &Path, link: &Path) -> bool {
    match (fs::canonicalize(rules_dir), fs::canonicalize(link)) {
        (Ok(rules_dir), Ok(target)) => rules_dir.starts_with(target),
        _ => false,
    }
}

/// A broken link matters only when its name could be that of a rule file or a folder with rules.
fn is_harmless_link(path: &Path) -> bool {
    is_editor_leftover(path)
        || !path.exists() && !matches!(extension_of(path).as_str(), "" | "yaml" | "yml")
}

/// Returns the rules of a file, and what keeps the file from being used as it was meant.
fn read_rule_file(path: &Path) -> (Vec<LocalRule>, Option<String>) {
    let name = path.display();
    let text = match fs::read_to_string(path) {
        Ok(text) => text,
        Err(error) => return (Vec::new(), Some(format!("{name} can't be read: {error}"))),
    };
    match parse_rule_file(path, &text) {
        Ok(rules) => (rules, None),
        Err(problem) => (parse_readable_rules(&text), Some(problem)),
    }
}

fn parse_readable_rules(text: &str) -> Vec<LocalRule> {
    #[derive(Default, Deserialize)]
    struct ReadableRules {
        #[serde(default)]
        rules: Vec<Value>,
    }
    serde_yaml::from_str::<ReadableRules>(text)
        .unwrap_or_default()
        .rules
        .into_iter()
        .filter_map(|rule| serde_json::from_value(rule).ok())
        .collect()
}

fn parse_rule_file(path: &Path, text: &str) -> std::result::Result<Vec<LocalRule>, String> {
    let name = path.display();
    let file: LocalRuleFile =
        serde_yaml::from_str(text).map_err(|error| format!("{name}: {error}"))?;
    if file.extends.is_some() {
        return Err(format!(
            "{name}: veto-bash can't use extends. Copy the rules into the file."
        ));
    }
    let default_action = file
        .settings
        .as_ref()
        .and_then(|settings| settings.get("default_action"))
        .and_then(Value::as_str);
    if let Some(action @ ("block" | "require_approval" | "require_payment")) = default_action {
        return Err(format!(
            "{name}: settings.default_action: {action} does nothing in a rule file, so remove it."
        ));
    }
    if file.rules.is_none() && file.output_rules.is_none() {
        return Err(format!(
            "{name} has no rules. Add one, or write rules: [] if you want none."
        ));
    }

    let rules = file.rules.unwrap_or_default();
    match rules
        .iter()
        .find_map(|rule| Some((&rule.id, rule.find_problem()?)))
    {
        Some((id, problem)) => Err(format!("{name}: rule \"{id}\" {problem}")),
        None => Ok(rules),
    }
}

/// The rules of the folder Veto was started in always apply. The command's folder can add those of its own project,
/// whether the folder is found there by name or through a link.
fn find_local_projects(start_dir: &Path, cwd: &Path) -> Result<Vec<LocalProject>> {
    let cwd = start_dir.join(cwd);
    let real_cwd = fs::canonicalize(&cwd).unwrap_or_else(|_| cwd.clone());
    let mut projects: Vec<LocalProject> = Vec::new();
    for dir in [start_dir, &cwd, &real_cwd] {
        let Some(project) = find_local_project(dir)? else {
            continue;
        };
        let real_dir = fs::canonicalize(&project.veto_dir)?;
        if projects
            .iter()
            .all(|other| fs::canonicalize(&other.veto_dir).ok().as_ref() != Some(&real_dir))
        {
            projects.push(project);
        }
    }
    Ok(projects)
}

fn find_local_project(start_dir: &Path) -> Result<Option<LocalProject>> {
    let mut current = start_dir.to_path_buf();
    loop {
        let veto_dir = current.join("veto");
        let config_path = veto_dir.join("veto.config.yaml");
        if config_path.exists() {
            let raw = fs::read_to_string(&config_path)
                .with_context(|| format!("Failed to read {}", config_path.display()))?;
            let parsed: LocalConfigFile = serde_yaml::from_str(&raw)
                .with_context(|| format!("Failed to parse {}", config_path.display()))?;
            let rules_dir = veto_dir
                .join(
                    parsed
                        .rules
                        .as_ref()
                        .and_then(|rules| rules.directory.clone())
                        .unwrap_or_else(|| "./rules".to_string()),
                )
                .components()
                .collect();
            let recursive = parsed
                .rules
                .as_ref()
                .and_then(|rules| rules.recursive)
                .unwrap_or(true);
            return Ok(Some(LocalProject {
                veto_dir,
                rules_dir,
                recursive,
                mode: parsed.mode,
            }));
        }
        if !current.pop() {
            break;
        }
    }
    Ok(None)
}

struct CloudError {
    message: String,
    network: bool,
}

fn validate_with_cloud(
    options: &WrapperOptions,
    api_key: &str,
    validation_args: &ValidationArgs,
    context: &ValidationContext,
) -> std::result::Result<ValidateResponse, CloudError> {
    let request_body = json!({
        "toolName": TOOL_NAME,
        "arguments": validation_args,
        "context": context,
    });
    let url = format!("{}/v1/validate", options.api_url.trim_end_matches('/'));
    let agent = ureq::AgentBuilder::new()
        .timeout(std::time::Duration::from_secs(10))
        .build();
    let response = agent
        .post(&url)
        .set("Content-Type", "application/json")
        .set("X-Veto-API-Key", api_key)
        .send_string(&request_body.to_string());
    match response {
        Ok(resp) => resp
            .into_json::<ValidateResponse>()
            .map_err(|error| CloudError {
                message: error.to_string(),
                network: false,
            }),
        Err(ureq::Error::Status(status, resp)) => {
            let body = resp.into_string().unwrap_or_default();
            Err(CloudError {
                message: format!("API returned {status}: {body}"),
                network: false,
            })
        }
        Err(error) => Err(CloudError {
            message: error.to_string(),
            network: true,
        }),
    }
}

fn poll_approval(
    options: &WrapperOptions,
    api_key: &str,
    approval_id: &str,
) -> Result<ApprovalRecord> {
    let url = format!(
        "{}/v1/approvals/{}",
        options.api_url.trim_end_matches('/'),
        approval_id
    );
    let agent = ureq::AgentBuilder::new()
        .timeout(std::time::Duration::from_secs(10))
        .build();
    let deadline = now_ms() + APPROVAL_TIMEOUT_MS;
    loop {
        let response = agent.get(&url).set("X-Veto-API-Key", api_key).call();
        match response {
            Ok(resp) => {
                let record: ApprovalRecord = resp.into_json()?;
                if record.status != "pending" {
                    return Ok(record);
                }
            }
            Err(ureq::Error::Status(status, resp)) => {
                if !should_retry_approval_status(status) {
                    let body = resp.into_string().unwrap_or_default();
                    return Err(anyhow!("Approval API returned {status}: {body}"));
                }
            }
            Err(_) => {}
        }
        if now_ms() >= deadline {
            return Ok(ApprovalRecord {
                id: approval_id.to_string(),
                status: "expired".to_string(),
                tool_name: None,
                arguments: None,
                expires_at: None,
                resolved_by: None,
                resolved_at: None,
                created_at: None,
            });
        }
        std::thread::sleep(std::time::Duration::from_millis(APPROVAL_POLL_INTERVAL_MS));
    }
}

fn should_retry_approval_status(status: u16) -> bool {
    status == 429 || status >= 500
}

fn fetch_cloud_policy(options: &WrapperOptions, api_key: &str) -> Result<Option<CloudPolicy>> {
    let url = format!(
        "{}/v1/policies/{}",
        options.api_url.trim_end_matches('/'),
        TOOL_NAME
    );
    let agent = ureq::AgentBuilder::new()
        .timeout(std::time::Duration::from_secs(10))
        .build();
    match agent.get(&url).set("X-Veto-API-Key", api_key).call() {
        Ok(resp) => Ok(Some(resp.into_json::<CloudPolicy>()?)),
        Err(ureq::Error::Status(_, _)) => Ok(None),
        Err(error) => Err(anyhow!(error.to_string())),
    }
}

fn maybe_log_decision(
    options: &WrapperOptions,
    api_key: &str,
    request: &LogDecisionRequest,
) -> Result<()> {
    let url = format!("{}/v1/decisions", options.api_url.trim_end_matches('/'));
    let agent = ureq::AgentBuilder::new()
        .timeout(std::time::Duration::from_secs(10))
        .build();
    let _ = agent
        .post(&url)
        .set("Content-Type", "application/json")
        .set("X-Veto-API-Key", api_key)
        .send_string(&serde_json::to_string(request)?);
    Ok(())
}

fn append_audit_event(
    decision: &TerminalDecision,
    validation_args: &ValidationArgs,
    options: &WrapperOptions,
    api_key_namespace: Option<&str>,
) -> Result<()> {
    let forward_request = if decision.source == "cloud-policy-cache" {
        Some(LogDecisionRequest {
            tool_name: TOOL_NAME.to_string(),
            arguments: serde_json::to_value(validation_args)?,
            decision: decision.decision.clone(),
            reason: decision.reason.clone(),
            mode: "deterministic".to_string(),
            latency_ms: 0,
            source: "client".to_string(),
            context: Some(serde_json::to_value(validation_context_from_args(
                validation_args,
            ))?),
        })
    } else {
        None
    };
    let event = AuditEvent {
        timestamp_ms: now_ms(),
        source: decision.source.clone(),
        decision: decision.decision.clone(),
        reason: decision.reason.clone(),
        tool_name: TOOL_NAME.to_string(),
        arguments: serde_json::to_value(validation_args)?,
        api_url: if options.api_key.is_some() {
            Some(options.api_url.clone())
        } else {
            None
        },
        api_key_namespace: api_key_namespace.map(str::to_string),
        forward_request,
    };
    let path = home_relative(AUDIT_SPOOL_PATH)?;
    let _lock = acquire_mutation_lock(&path)?;
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let mut file = OpenOptions::new().create(true).append(true).open(path)?;
    writeln!(file, "{}", serde_json::to_string(&event)?)?;
    Ok(())
}

fn maybe_spawn_audit_flush(
    current_exe: &Path,
    options: &WrapperOptions,
    api_key_namespace: Option<&str>,
) -> Result<()> {
    let Some(api_key) = options.api_key.as_ref() else {
        return Ok(());
    };
    let Some(namespace) = api_key_namespace else {
        return Ok(());
    };
    let lock_path = home_relative(&format!(".veto/cache/flush-{}.lock", namespace))?;
    if lock_recent(&lock_path, DEFAULT_POLICY_REFRESH_COOLDOWN_MS)? {
        return Ok(());
    }
    touch_lock(&lock_path)?;
    Command::new(current_exe)
        .arg("__flush-audit")
        .arg("--api-key")
        .arg(api_key)
        .arg("--api-url")
        .arg(&options.api_url)
        .arg("--api-key-namespace")
        .arg(namespace)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .context("Failed to spawn audit flush worker")?;
    Ok(())
}

fn run_internal_flush_audit(args: &[String]) -> Result<()> {
    let mut api_key: Option<String> = None;
    let mut api_url = DEFAULT_API_URL.to_string();
    let mut namespace: Option<String> = None;
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--api-key" => {
                api_key = Some(
                    args.get(index + 1)
                        .ok_or_else(|| anyhow!("Missing value for --api-key"))?
                        .clone(),
                );
                index += 2;
            }
            "--api-url" => {
                api_url = args
                    .get(index + 1)
                    .ok_or_else(|| anyhow!("Missing value for --api-url"))?
                    .clone();
                index += 2;
            }
            "--api-key-namespace" => {
                namespace = Some(
                    args.get(index + 1)
                        .ok_or_else(|| anyhow!("Missing value for --api-key-namespace"))?
                        .clone(),
                );
                index += 2;
            }
            other => return Err(anyhow!("Unknown flush flag: {other}")),
        }
    }
    let api_key = api_key.ok_or_else(|| anyhow!("Missing --api-key"))?;
    let namespace = namespace.ok_or_else(|| anyhow!("Missing --api-key-namespace"))?;
    let path = home_relative(AUDIT_SPOOL_PATH)?;
    let _lock = acquire_mutation_lock(&path)?;
    let lock_path = home_relative(&format!(".veto/cache/flush-{}.lock", namespace))?;
    let existing = match fs::read_to_string(&path) {
        Ok(raw) => raw,
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            remove_lock(&lock_path)?;
            return Ok(());
        }
        Err(error) => return Err(error.into()),
    };

    let mut retained = Vec::new();
    for line in existing.lines().filter(|line| !line.trim().is_empty()) {
        let event: AuditEvent = match serde_json::from_str(line) {
            Ok(value) => value,
            Err(_) => continue,
        };
        if event.api_key_namespace.as_deref() != Some(namespace.as_str())
            || event.api_url.as_deref() != Some(api_url.as_str())
        {
            retained.push(line.to_string());
            continue;
        }
        if let Some(request) = event.forward_request.as_ref() {
            let options = WrapperOptions {
                api_key: Some(api_key.clone()),
                api_url: api_url.clone(),
                cache_ttl_seconds: 0,
                offline: false,
            };
            if maybe_log_decision(&options, &api_key, request).is_err() {
                retained.push(line.to_string());
            }
        }
    }
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    rewrite_jsonl_file(&path, &retained)?;
    remove_lock(&lock_path)?;
    Ok(())
}

fn run_internal_refresh_policy(args: &[String]) -> Result<()> {
    let parsed = parse_wrapper_args(args)?;
    let api_key = parsed
        .options
        .api_key
        .clone()
        .ok_or_else(|| anyhow!("Missing --veto-api-key"))?;
    let namespace = derive_api_key_namespace(Some(&api_key))?
        .ok_or_else(|| anyhow!("Missing api key namespace"))?;
    if let Some(policy) = fetch_cloud_policy(&parsed.options, &api_key)? {
        let key = PolicyCacheKey {
            api_url: parsed.options.api_url.clone(),
            api_key_namespace: namespace.clone(),
            tool_name: TOOL_NAME.to_string(),
        };
        store_policy_entry(&key, &policy)?;
    }
    let lock_path = home_relative(&format!(".veto/cache/policy-refresh-{}.lock", namespace))?;
    remove_lock(&lock_path)?;
    Ok(())
}

fn spawn_policy_refresh(current_exe: &Path, options: &WrapperOptions) -> Result<()> {
    let Some(api_key) = options.api_key.as_ref() else {
        return Ok(());
    };
    let namespace = derive_api_key_namespace(Some(api_key.as_str()))?
        .ok_or_else(|| anyhow!("Failed to derive api key namespace"))?;
    let lock_path = home_relative(&format!(".veto/cache/policy-refresh-{}.lock", namespace))?;
    if lock_recent(&lock_path, DEFAULT_POLICY_REFRESH_COOLDOWN_MS)? {
        return Ok(());
    }
    touch_lock(&lock_path)?;
    Command::new(current_exe)
        .arg("__refresh-policy")
        .arg("--veto-api-key")
        .arg(api_key)
        .arg("--veto-api-url")
        .arg(&options.api_url)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .context("Failed to spawn policy refresh worker")?;
    Ok(())
}

fn resolve_real_bash() -> Result<PathBuf> {
    if let Ok(override_path) = env::var("VETO_BASH_REAL_BASH") {
        let path = PathBuf::from(override_path);
        if path.exists() {
            return Ok(path);
        }
        return Err(anyhow!("VETO_BASH_REAL_BASH does not exist."));
    }
    for candidate in ["/bin/bash", "/usr/bin/bash"] {
        let path = PathBuf::from(candidate);
        if path.exists() {
            return Ok(path);
        }
    }
    Err(anyhow!("Unable to locate a real bash binary."))
}

fn exec_passthrough(
    real_bash: &Path,
    bash_argv: &[String],
    stdin_text: Option<&str>,
    cwd: &Path,
) -> Result<i32> {
    let mut command = Command::new(real_bash);
    command.args(bash_argv).current_dir(cwd);
    if stdin_text.is_some() {
        command.stdin(Stdio::piped());
    }
    let mut child = command
        .spawn()
        .with_context(|| format!("Failed to launch {}", real_bash.display()))?;
    if let Some(stdin_text) = stdin_text {
        if let Some(mut stdin) = child.stdin.take() {
            stdin.write_all(stdin_text.as_bytes())?;
        }
    }
    let status = child.wait()?;
    if let Some(code) = status.code() {
        Ok(code)
    } else {
        Ok(128 + status.signal().unwrap_or(1))
    }
}

fn exec_capture(
    real_bash: &Path,
    bash_argv: &[String],
    stdin_text: Option<&str>,
    cwd: &Path,
) -> Result<CaptureExecutionResult> {
    let mut command = Command::new(real_bash);
    command
        .args(bash_argv)
        .current_dir(cwd)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if stdin_text.is_some() {
        command.stdin(Stdio::piped());
    } else {
        // The server's own input holds the next requests, and nothing has checked those yet.
        command.stdin(Stdio::null());
    }
    let mut child = command
        .spawn()
        .with_context(|| format!("Failed to launch {}", real_bash.display()))?;
    if let Some(stdin_text) = stdin_text {
        if let Some(mut stdin) = child.stdin.take() {
            stdin.write_all(stdin_text.as_bytes())?;
        }
    }
    let output = child.wait_with_output()?;
    Ok(CaptureExecutionResult {
        status_code: output
            .status
            .code()
            .unwrap_or_else(|| 128 + output.status.signal().unwrap_or(1)),
        stdout: String::from_utf8_lossy(&output.stdout).to_string(),
        stderr: String::from_utf8_lossy(&output.stderr).to_string(),
    })
}

fn should_cache_decision(ttl_seconds: u64, decision: &TerminalDecision) -> bool {
    ttl_seconds > 0
        && !matches!(decision.source.as_str(), "local" | "cloud-fallback-local")
        && !decision.from_approval_flow
}

fn load_cached_decision(key: &CacheKeyInput) -> Result<Option<TerminalDecision>> {
    let path = home_relative(DECISION_CACHE_PATH)?;
    load_cached_decision_from_path(&path, key)
}

fn load_cached_decision_from_path(
    path: &Path,
    key: &CacheKeyInput,
) -> Result<Option<TerminalDecision>> {
    let raw = match fs::read_to_string(&path) {
        Ok(value) => value,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error.into()),
    };
    let mut store: DecisionCacheStore = serde_json::from_str(&raw).unwrap_or_default();
    let key_string = serde_json::to_string(key)?;
    let now = now_ms();
    let original_len = store.entries.len();
    store.entries.retain(|_, entry| entry.expires_at_ms > now);
    if store.entries.len() != original_len {
        let _ = persist_pruned_decision_cache(path, now);
    }
    if let Some(entry) = store.entries.get(&key_string) {
        return Ok(Some(TerminalDecision {
            decision: entry.value.decision.clone(),
            reason: entry.value.reason.clone(),
            denial: entry.value.denial.clone(),
            source: "cache".to_string(),
            from_approval_flow: entry.value.from_approval_flow,
        }));
    }
    Ok(None)
}

fn persist_pruned_decision_cache(path: &Path, now: u64) -> Result<()> {
    let _lock = acquire_mutation_lock(path)?;
    let mut store = read_or_default::<DecisionCacheStore>(path)?;
    let original_len = store.entries.len();
    store.entries.retain(|_, entry| entry.expires_at_ms > now);
    if store.entries.len() != original_len {
        write_json_file(path, &store)?;
    }
    Ok(())
}

fn store_cached_decision(
    key: &CacheKeyInput,
    decision: &TerminalDecision,
    ttl_seconds: u64,
) -> Result<()> {
    let path = home_relative(DECISION_CACHE_PATH)?;
    let _lock = acquire_mutation_lock(&path)?;
    let mut store = read_or_default::<DecisionCacheStore>(&path)?;
    let now = now_ms();
    store.entries.retain(|_, entry| entry.expires_at_ms > now);
    store.entries.insert(
        serde_json::to_string(key)?,
        DecisionCacheEntry {
            expires_at_ms: now + ttl_seconds * 1000,
            value: CachedDecision {
                decision: decision.decision.clone(),
                reason: decision.reason.clone(),
                denial: decision.denial.clone(),
                source: decision.source.clone(),
                from_approval_flow: decision.from_approval_flow,
            },
        },
    );
    write_json_file(&path, &store)
}

fn load_policy_entry(key: &PolicyCacheKey) -> Result<Option<PolicyCacheEntry>> {
    let path = home_relative(POLICY_CACHE_PATH)?;
    let store = read_or_default::<PolicyCacheStore>(&path)?;
    Ok(store.entries.get(&serde_json::to_string(key)?).cloned())
}

fn store_policy_entry(key: &PolicyCacheKey, policy: &CloudPolicy) -> Result<()> {
    let path = home_relative(POLICY_CACHE_PATH)?;
    let _lock = acquire_mutation_lock(&path)?;
    let mut store = read_or_default::<PolicyCacheStore>(&path)?;
    let now = now_ms();
    store.entries.insert(
        serde_json::to_string(key)?,
        PolicyCacheEntry {
            policy: policy.clone(),
            stale_at_ms: now + POLICY_FRESH_MS,
            expired_at_ms: now + POLICY_MAX_MS,
        },
    );
    write_json_file(&path, &store)
}

fn read_or_default<T>(path: &Path) -> Result<T>
where
    T: Default + for<'de> Deserialize<'de>,
{
    match fs::read_to_string(path) {
        Ok(raw) => Ok(serde_json::from_str(&raw).unwrap_or_default()),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(T::default()),
        Err(error) => Err(error.into()),
    }
}

fn write_json_file<T>(path: &Path, value: &T) -> Result<()>
where
    T: Serialize,
{
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    atomic_write_bytes(path, &serde_json::to_vec_pretty(value)?)?;
    Ok(())
}

fn rewrite_jsonl_file(path: &Path, lines: &[String]) -> Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    if lines.is_empty() {
        atomic_write_bytes(path, b"")?;
    } else {
        let mut content = lines.join("\n");
        content.push('\n');
        atomic_write_bytes(path, content.as_bytes())?;
    }
    Ok(())
}

fn atomic_write_bytes(path: &Path, bytes: &[u8]) -> Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let file_name = path
        .file_name()
        .and_then(|value| value.to_str())
        .ok_or_else(|| anyhow!("Invalid file name for atomic write: {}", path.display()))?;
    let temp_path =
        path.with_file_name(format!(".{}.{}.{}.tmp", file_name, process::id(), now_ms()));
    fs::write(&temp_path, bytes)?;
    fs::rename(&temp_path, path)?;
    Ok(())
}

struct ExclusiveFileLock {
    path: PathBuf,
}

impl Drop for ExclusiveFileLock {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.path);
    }
}

fn acquire_mutation_lock(target_path: &Path) -> Result<ExclusiveFileLock> {
    acquire_exclusive_lock(&mutation_lock_path(target_path), FILE_LOCK_TIMEOUT_MS)
}

fn acquire_exclusive_lock(lock_path: &Path, timeout_ms: u64) -> Result<ExclusiveFileLock> {
    if let Some(parent) = lock_path.parent() {
        fs::create_dir_all(parent)?;
    }
    let deadline = now_ms() + timeout_ms;
    loop {
        match OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(lock_path)
        {
            Ok(mut file) => {
                writeln!(file, "{} {}", process::id(), now_ms())?;
                return Ok(ExclusiveFileLock {
                    path: lock_path.to_path_buf(),
                });
            }
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
                if is_stale_lock(lock_path, FILE_LOCK_STALE_MS)? {
                    remove_lock(lock_path)?;
                    continue;
                }
                if now_ms() >= deadline {
                    return Err(anyhow!(
                        "Timed out acquiring file lock: {}",
                        lock_path.display()
                    ));
                }
                thread::sleep(std::time::Duration::from_millis(10));
            }
            Err(error) => return Err(error.into()),
        }
    }
}

fn mutation_lock_path(target_path: &Path) -> PathBuf {
    let file_name = target_path
        .file_name()
        .and_then(|value| value.to_str())
        .unwrap_or("lock");
    target_path.with_file_name(format!(".{file_name}.lock"))
}

fn is_stale_lock(path: &Path, max_age_ms: u64) -> Result<bool> {
    let metadata = match fs::metadata(path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(false),
        Err(error) => return Err(error.into()),
    };
    let modified = metadata.modified().unwrap_or(SystemTime::UNIX_EPOCH);
    let age = SystemTime::now()
        .duration_since(modified)
        .unwrap_or_default()
        .as_millis() as u64;
    Ok(age >= max_age_ms)
}

fn derive_api_key_namespace(api_key: Option<&str>) -> Result<Option<String>> {
    let Some(api_key) = api_key else {
        return Ok(None);
    };
    let params = ScryptParams::recommended();
    let mut output = [0u8; 32];
    scrypt(
        api_key.as_bytes(),
        API_KEY_NAMESPACE_SALT.as_bytes(),
        &params,
        &mut output,
    )
    .map_err(|error| anyhow!(error.to_string()))?;
    Ok(Some(
        output
            .iter()
            .map(|byte| format!("{byte:02x}"))
            .collect::<String>(),
    ))
}

fn home_relative(path: &str) -> Result<PathBuf> {
    let home = env::var("HOME").context("HOME environment variable is not set")?;
    Ok(PathBuf::from(home).join(path))
}

fn lock_recent(path: &Path, max_age_ms: u64) -> Result<bool> {
    let metadata = match fs::metadata(path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(false),
        Err(error) => return Err(error.into()),
    };
    let modified = metadata.modified().unwrap_or(SystemTime::UNIX_EPOCH);
    let age = SystemTime::now()
        .duration_since(modified)
        .unwrap_or_default()
        .as_millis() as u64;
    Ok(age < max_age_ms)
}

fn touch_lock(path: &Path) -> Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    File::create(path)?;
    Ok(())
}

fn remove_lock(path: &Path) -> Result<()> {
    match fs::remove_file(path) {
        Ok(_) => Ok(()),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(error.into()),
    }
}

fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

fn exit_with_result(result: GuardedExecutionResult) -> Result<()> {
    match result {
        GuardedExecutionResult::ExecutedPassthrough(code) => {
            process::exit(code);
        }
        GuardedExecutionResult::ExecutedCapture(data) => {
            print!("{}", data.stdout);
            eprint!("{}", data.stderr);
            process::exit(data.status_code);
        }
        GuardedExecutionResult::Denied(message) => {
            eprint!("{}", message);
            process::exit(1);
        }
    }
}

/// How a client marks the end of a message. MCP clients send one message per line. Earlier versions of
/// this server only read messages behind a `Content-Length` header, so that still works.
#[derive(Clone, Copy)]
enum McpFraming {
    Line,
    ContentLength,
}

fn read_mcp_message(reader: &mut impl BufRead) -> Result<Option<(Value, McpFraming)>> {
    let mut line = String::new();
    while line.trim().is_empty() {
        line.clear();
        if reader.read_line(&mut line)? == 0 {
            return Ok(None);
        }
    }
    if line.trim_start().starts_with('{') {
        return Ok(Some((serde_json::from_str(&line)?, McpFraming::Line)));
    }

    let mut content_length: Option<usize> = None;
    while !line.trim().is_empty() {
        if let Some(rest) = line.strip_prefix("Content-Length:") {
            content_length = Some(rest.trim().parse::<usize>()?);
        }
        line.clear();
        if reader.read_line(&mut line)? == 0 {
            return Err(anyhow!("Unexpected EOF while reading MCP headers"));
        }
    }
    let length = content_length.ok_or_else(|| anyhow!("Missing Content-Length header"))?;
    let mut body = vec![0u8; length];
    reader.read_exact(&mut body)?;
    Ok(Some((
        serde_json::from_slice(&body)?,
        McpFraming::ContentLength,
    )))
}

fn write_mcp_message(writer: &mut impl Write, value: &Value, framing: McpFraming) -> Result<()> {
    let mut body = serde_json::to_vec(value)?;
    match framing {
        McpFraming::Line => body.push(b'\n'),
        McpFraming::ContentLength => write!(writer, "Content-Length: {}\r\n\r\n", body.len())?,
    }
    writer.write_all(&body)?;
    writer.flush()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parser_skips_value_taking_options_before_c() {
        let cwd = PathBuf::from("/tmp");
        let invocation = resolve_invocation_with_supplied_stdin(
            &vec![
                "--init-file".into(),
                "/tmp/customrc".into(),
                "-c".into(),
                "echo ok".into(),
            ],
            &cwd,
            None,
        )
        .unwrap();
        match invocation {
            Invocation::Command { command, .. } => assert_eq!(command, "echo ok"),
            other => panic!("unexpected invocation: {:?}", other),
        }
    }

    #[test]
    fn parser_skips_short_option_value_before_script() {
        let root = std::env::temp_dir().join(format!("veto-bash-test-{}", now_ms()));
        std::fs::create_dir_all(&root).unwrap();
        let script = root.join("script.sh");
        std::fs::write(&script, "echo hi\n").unwrap();
        let invocation = resolve_invocation_with_supplied_stdin(
            &vec![
                "-o".into(),
                "pipefail".into(),
                script.to_string_lossy().to_string(),
            ],
            &root,
            None,
        )
        .unwrap();
        match invocation {
            Invocation::ScriptFile { script_path, .. } => {
                assert_eq!(script_path, script.to_string_lossy())
            }
            other => panic!("unexpected invocation: {:?}", other),
        }
    }

    #[test]
    fn api_key_namespace_differs_by_key() {
        let a = derive_api_key_namespace(Some("tenant-a")).unwrap().unwrap();
        let b = derive_api_key_namespace(Some("tenant-b")).unwrap().unwrap();
        assert_ne!(a, b);
    }

    #[test]
    fn cache_key_is_namespaced_by_api_key() {
        let namespace_a = derive_api_key_namespace(Some("tenant-a")).unwrap().unwrap();
        let namespace_b = derive_api_key_namespace(Some("tenant-b")).unwrap().unwrap();
        let key_a = CacheKeyInput {
            requested_mode: "cloud".into(),
            api_url: Some("https://api.veto.so".into()),
            api_key_namespace: Some(namespace_a),
            command: "echo ok".into(),
            cwd: "/tmp".into(),
            bash_argv: vec!["-c".into(), "echo ok".into()],
            shell_mode: "command".into(),
            script_path: None,
            veto_dir: None,
            agent_id: None,
            session_id: None,
            user_id: None,
            role: None,
        };
        let key_b = CacheKeyInput {
            requested_mode: "cloud".into(),
            api_url: Some("https://api.veto.so".into()),
            api_key_namespace: Some(namespace_b),
            command: "echo ok".into(),
            cwd: "/tmp".into(),
            bash_argv: vec!["-c".into(), "echo ok".into()],
            shell_mode: "command".into(),
            script_path: None,
            veto_dir: None,
            agent_id: None,
            session_id: None,
            user_id: None,
            role: None,
        };

        assert_ne!(
            serde_json::to_string(&key_a).unwrap(),
            serde_json::to_string(&key_b).unwrap()
        );
    }

    #[test]
    fn fallback_local_decisions_are_not_cacheable() {
        let decision = TerminalDecision {
            decision: "allow".into(),
            reason: None,
            denial: None,
            source: "cloud-fallback-local".into(),
            from_approval_flow: false,
        };

        assert!(!should_cache_decision(60, &decision));
        assert!(!should_cache_decision(
            0,
            &TerminalDecision {
                source: "cloud".into(),
                ..decision
            }
        ));
    }

    #[test]
    fn approval_retry_policy_matches_retriable_statuses() {
        assert!(should_retry_approval_status(429));
        assert!(should_retry_approval_status(503));
        assert!(!should_retry_approval_status(403));
        assert!(!should_retry_approval_status(404));
    }

    #[test]
    fn approval_flow_allows_are_not_cacheable() {
        let decision = TerminalDecision {
            decision: "allow".into(),
            reason: Some("Approved by human: reviewer".into()),
            denial: None,
            source: "cloud".into(),
            from_approval_flow: true,
        };

        assert!(!should_cache_decision(60, &decision));
    }

    #[test]
    fn rewrite_jsonl_file_preserves_trailing_newline_for_future_appends() {
        let root = std::env::temp_dir().join(format!("veto-bash-jsonl-{}", now_ms()));
        std::fs::create_dir_all(&root).unwrap();
        let path = root.join("spool.jsonl");

        rewrite_jsonl_file(&path, &[r#"{"a":1}"#.to_string()]).unwrap();

        let mut file = OpenOptions::new().append(true).open(&path).unwrap();
        writeln!(file, "{}", r#"{"b":2}"#).unwrap();

        let contents = std::fs::read_to_string(&path).unwrap();
        assert!(contents.ends_with('\n'));

        let lines = contents
            .lines()
            .filter(|line| !line.trim().is_empty())
            .collect::<Vec<_>>();
        assert_eq!(lines.len(), 2);
        let first: Value = serde_json::from_str(lines[0]).unwrap();
        let second: Value = serde_json::from_str(lines[1]).unwrap();
        assert_eq!(first["a"], json!(1));
        assert_eq!(second["b"], json!(2));
    }

    #[test]
    fn rewrite_jsonl_file_with_empty_lines_writes_empty_file() {
        let root = std::env::temp_dir().join(format!("veto-bash-jsonl-empty-{}", now_ms()));
        std::fs::create_dir_all(&root).unwrap();
        let path = root.join("spool.jsonl");

        rewrite_jsonl_file(&path, &[]).unwrap();

        assert_eq!(std::fs::read_to_string(&path).unwrap(), "");
    }

    #[test]
    fn exclusive_file_lock_serializes_writers() {
        let root = std::env::temp_dir().join(format!("veto-bash-lock-{}", now_ms()));
        std::fs::create_dir_all(&root).unwrap();
        let lock_path = root.join(".cache.lock");

        let first = acquire_exclusive_lock(&lock_path, 20).unwrap();
        let second = acquire_exclusive_lock(&lock_path, 20);
        assert!(second.is_err());

        drop(first);

        let third = acquire_exclusive_lock(&lock_path, 20);
        assert!(third.is_ok());
    }

    #[test]
    fn atomic_write_bytes_replaces_file_contents() {
        let root = std::env::temp_dir().join(format!("veto-bash-atomic-{}", now_ms()));
        std::fs::create_dir_all(&root).unwrap();
        let path = root.join("cache.json");

        atomic_write_bytes(&path, br#"{"a":1}"#).unwrap();
        atomic_write_bytes(&path, br#"{"b":2}"#).unwrap();

        assert_eq!(std::fs::read_to_string(&path).unwrap(), r#"{"b":2}"#);
    }

    #[test]
    fn load_cached_decision_persists_pruned_entries() {
        let root = std::env::temp_dir().join(format!("veto-bash-cache-prune-{}", now_ms()));
        std::fs::create_dir_all(&root).unwrap();
        let path = root.join("decisions.json");
        let key = CacheKeyInput {
            requested_mode: "cloud".into(),
            api_url: Some("https://api.veto.so".into()),
            api_key_namespace: Some("tenant".into()),
            command: "echo ok".into(),
            cwd: "/tmp".into(),
            bash_argv: vec!["-c".into(), "echo ok".into()],
            shell_mode: "command".into(),
            script_path: None,
            veto_dir: None,
            agent_id: None,
            session_id: None,
            user_id: None,
            role: None,
        };
        let expired_key = CacheKeyInput {
            command: "echo stale".into(),
            bash_argv: vec!["-c".into(), "echo stale".into()],
            ..key.clone()
        };
        let now = now_ms();
        let store = DecisionCacheStore {
            entries: HashMap::from([
                (
                    serde_json::to_string(&key).unwrap(),
                    DecisionCacheEntry {
                        expires_at_ms: now + 60_000,
                        value: CachedDecision {
                            decision: "allow".into(),
                            reason: None,
                            denial: None,
                            source: "cloud".into(),
                            from_approval_flow: false,
                        },
                    },
                ),
                (
                    serde_json::to_string(&expired_key).unwrap(),
                    DecisionCacheEntry {
                        expires_at_ms: now - 1,
                        value: CachedDecision {
                            decision: "deny".into(),
                            reason: Some("stale".into()),
                            denial: None,
                            source: "cloud".into(),
                            from_approval_flow: false,
                        },
                    },
                ),
            ]),
        };
        write_json_file(&path, &store).unwrap();

        let loaded = load_cached_decision_from_path(&path, &key).unwrap();
        assert!(loaded.is_some());

        let persisted: DecisionCacheStore =
            serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        assert_eq!(persisted.entries.len(), 1);
        assert!(persisted
            .entries
            .contains_key(&serde_json::to_string(&key).unwrap()));
        assert!(!persisted
            .entries
            .contains_key(&serde_json::to_string(&expired_key).unwrap()));
    }

    #[test]
    fn mcp_tools_call_invalid_argv_returns_request_error() {
        let parsed = ParsedWrapperArgs {
            options: WrapperOptions {
                api_key: None,
                api_url: DEFAULT_API_URL.to_string(),
                cache_ttl_seconds: 60,
                offline: true,
            },
            bash_argv: Vec::new(),
        };
        let message = json!({
            "params": {
                "name": "bash_exec",
                "arguments": {
                    "argv": ["-lc", 123]
                }
            }
        });

        let error = handle_mcp_tools_call(&message, &json!(1), &parsed, Path::new("/tmp"))
            .expect_err("expected invalid request");
        match error {
            McpCallError::InvalidRequest(message) => {
                assert!(message.contains("argv entries must be strings"))
            }
            other => panic!("unexpected error: {:?}", other_type_name(&other)),
        }
    }

    #[test]
    fn mcp_tools_call_unknown_tool_returns_request_error() {
        let parsed = ParsedWrapperArgs {
            options: WrapperOptions {
                api_key: None,
                api_url: DEFAULT_API_URL.to_string(),
                cache_ttl_seconds: 60,
                offline: true,
            },
            bash_argv: Vec::new(),
        };
        let message = json!({
            "params": {
                "name": "nope",
                "arguments": {
                    "argv": ["-lc", "echo ok"]
                }
            }
        });

        let error = handle_mcp_tools_call(&message, &json!(1), &parsed, Path::new("/tmp"))
            .expect_err("expected invalid request");
        match error {
            McpCallError::InvalidRequest(message) => {
                assert!(message.contains("Unknown tool"))
            }
            other => panic!("unexpected error: {:?}", other_type_name(&other)),
        }
    }

    fn other_type_name(error: &McpCallError) -> &'static str {
        match error {
            McpCallError::InvalidRequest(_) => "InvalidRequest",
            McpCallError::ToolFailure(_) => "ToolFailure",
        }
    }
}
