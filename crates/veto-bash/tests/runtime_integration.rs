use serde_json::{json, Value};
use std::fs;
use std::io::{Read, Write};
use std::os::unix::fs::symlink;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Output, Stdio};
use std::sync::mpsc::{self, Receiver};
use std::thread;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

const MCP_MESSAGE_TIMEOUT: Duration = Duration::from_secs(5);
const MCP_SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(30);
const MCP_SHUTDOWN_POLL_INTERVAL: Duration = Duration::from_millis(50);

fn binary_path() -> &'static str {
    env!("CARGO_BIN_EXE_veto-bash-native")
}

fn unique_temp_dir(prefix: &str) -> PathBuf {
    let millis = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis();
    let root = std::env::temp_dir().join(format!(
        "veto-bash-integration-{prefix}-{}-{millis}",
        std::process::id()
    ));
    fs::create_dir_all(&root).unwrap();
    root
}

fn write_local_project(root: &Path, rules_yaml: &str) {
    let veto_dir = root.join("veto");
    let rules_dir = veto_dir.join("rules");
    fs::create_dir_all(&rules_dir).unwrap();
    fs::write(veto_dir.join("veto.config.yaml"), "mode: local\n").unwrap();
    fs::write(rules_dir.join("bash.yaml"), rules_yaml).unwrap();
}

fn run_native(args: &[&str], cwd: &Path, home: &Path) -> Output {
    Command::new(binary_path())
        .args(args)
        .current_dir(cwd)
        .env("HOME", home)
        .env("VETO_BASH_REAL_BASH", "/bin/bash")
        .output()
        .unwrap()
}

fn audit_spool_path(home: &Path) -> PathBuf {
    home.join(".veto")
        .join("audit")
        .join("veto-bash-spool.jsonl")
}

fn read_jsonl(path: &Path) -> Vec<Value> {
    fs::read_to_string(path)
        .unwrap()
        .lines()
        .filter(|line| !line.trim().is_empty())
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

fn write_mcp_message(writer: &mut impl Write, value: &Value) {
    let body = serde_json::to_vec(value).unwrap();
    write!(writer, "Content-Length: {}\r\n\r\n", body.len()).unwrap();
    writer.write_all(&body).unwrap();
    writer.flush().unwrap();
}

fn read_mcp_message(reader: &mut impl Read) -> Result<Option<Value>, String> {
    let mut header_bytes = Vec::new();
    let mut buffer = [0u8; 1];
    loop {
        match reader.read_exact(&mut buffer) {
            Ok(()) => {}
            Err(error)
                if header_bytes.is_empty() && error.kind() == std::io::ErrorKind::UnexpectedEof =>
            {
                return Ok(None);
            }
            Err(error) => return Err(error.to_string()),
        }
        header_bytes.push(buffer[0]);
        if header_bytes.ends_with(b"\r\n\r\n") {
            break;
        }
    }

    let header_text = String::from_utf8(header_bytes).map_err(|error| error.to_string())?;
    let content_length = header_text
        .split("\r\n")
        .find_map(|line| line.strip_prefix("Content-Length:"))
        .ok_or_else(|| "missing Content-Length header".to_string())?
        .trim()
        .parse::<usize>()
        .map_err(|error| error.to_string())?;

    let mut body = vec![0u8; content_length];
    reader
        .read_exact(&mut body)
        .map_err(|error| error.to_string())?;
    serde_json::from_slice(&body)
        .map(Some)
        .map_err(|error| error.to_string())
}

fn spawn_mcp_reader(mut reader: impl Read + Send + 'static) -> Receiver<Result<Value, String>> {
    let (sender, receiver) = mpsc::channel();
    thread::spawn(move || loop {
        match read_mcp_message(&mut reader) {
            Ok(Some(message)) => {
                if sender.send(Ok(message)).is_err() {
                    break;
                }
            }
            Ok(None) => break,
            Err(error) => {
                let _ = sender.send(Err(error));
                break;
            }
        }
    });
    receiver
}

fn wait_for_child_with_timeout(
    child: &mut Child,
    stderr: &mut impl Read,
    timeout: Duration,
    label: &str,
) -> std::process::ExitStatus {
    let deadline = std::time::Instant::now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return status,
            Ok(None) => {
                if std::time::Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    let mut stderr_text = String::new();
                    let _ = stderr.read_to_string(&mut stderr_text);
                    panic!(
                        "child process did not exit within {:?} ({label}); stderr: {stderr_text}",
                        timeout
                    );
                }
                thread::sleep(MCP_SHUTDOWN_POLL_INTERVAL);
            }
            Err(error) => {
                let _ = child.kill();
                let _ = child.wait();
                let mut stderr_text = String::new();
                let _ = stderr.read_to_string(&mut stderr_text);
                panic!("failed to poll child status ({label}): {error}; stderr: {stderr_text}");
            }
        }
    }
}

fn recv_mcp_message(
    receiver: &Receiver<Result<Value, String>>,
    child: &mut Child,
    label: &str,
) -> Value {
    match receiver.recv_timeout(MCP_MESSAGE_TIMEOUT) {
        Ok(Ok(message)) => message,
        Ok(Err(error)) => {
            let _ = child.kill();
            let _ = child.wait();
            panic!("failed to read MCP message for {label}: {error}");
        }
        Err(mpsc::RecvTimeoutError::Timeout) => {
            let _ = child.kill();
            let _ = child.wait();
            panic!(
                "timed out waiting {:?} for MCP message: {label}",
                MCP_MESSAGE_TIMEOUT
            );
        }
        Err(mpsc::RecvTimeoutError::Disconnected) => {
            let _ = child.kill();
            let _ = child.wait();
            panic!("MCP reader disconnected while waiting for {label}");
        }
    }
}

#[test]
fn offline_local_allow_executes_and_spools_audit_event() {
    let root = unique_temp_dir("allow");
    let home = root.join("home");
    let workspace = root.join("workspace");
    fs::create_dir_all(&home).unwrap();
    fs::create_dir_all(&workspace).unwrap();
    write_local_project(
        &workspace,
        r#"rules:
  - id: allow-integration-echo
    description: allow integration echo
    action: allow
    tools: [bash]
    conditions:
      - field: arguments.command
        operator: equals
        value: echo integration-ok
"#,
    );

    let output = run_native(
        &["--offline", "-c", "echo integration-ok"],
        &workspace,
        &home,
    );

    assert!(
        output.status.success(),
        "stderr: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(String::from_utf8_lossy(&output.stdout), "integration-ok\n");

    let events = read_jsonl(&audit_spool_path(&home));
    assert_eq!(events.len(), 1);
    assert_eq!(events[0]["decision"], "allow");
    assert_eq!(events[0]["source"], "local");
    assert_eq!(events[0]["reason"], "allow integration echo");
    assert_eq!(events[0]["arguments"]["command"], "echo integration-ok");
    assert_eq!(events[0]["arguments"]["shellMode"], "command");
}

#[test]
fn offline_local_block_denies_without_running_command() {
    let root = unique_temp_dir("block");
    let home = root.join("home");
    let workspace = root.join("workspace");
    fs::create_dir_all(&home).unwrap();
    fs::create_dir_all(&workspace).unwrap();
    write_local_project(
        &workspace,
        r#"rules:
  - id: block-denied-write
    description: denied.txt writes require review
    action: block
    tools: [bash]
    conditions:
      - field: arguments.command
        operator: contains
        value: denied.txt
"#,
    );

    let denied_file = workspace.join("denied.txt");
    let output = run_native(
        &["--offline", "-c", "echo blocked > denied.txt"],
        &workspace,
        &home,
    );

    assert!(!output.status.success(), "command unexpectedly succeeded");
    assert!(
        String::from_utf8_lossy(&output.stderr).contains("denied.txt writes require review"),
        "stderr: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(!denied_file.exists(), "blocked command should not execute");

    let events = read_jsonl(&audit_spool_path(&home));
    assert_eq!(events.len(), 1);
    assert_eq!(events[0]["decision"], "deny");
    assert_eq!(events[0]["source"], "local");
    assert_eq!(
        events[0]["arguments"]["command"],
        "echo blocked > denied.txt"
    );
}

fn rule_that_blocks_denied_txt(action: &str, tools: &str, operator: &str, value: &str) -> String {
    format!(
        "version: \"1.0\"\nrules:\n  - id: block-denied-write\n    {action}\n    tools: {tools}\n    \
         conditions:\n      - field: arguments.command\n        operator: {operator}\n        value: {value}\n"
    )
}

/// Runs a command that the rules in `workspace` are meant to block. Returns whether it ran, and stderr.
fn try_denied_write(root: &Path, workspace: &Path) -> (bool, String) {
    let output = run_native(
        &["--offline", "-c", "echo blocked > denied.txt"],
        workspace,
        &root.join("home"),
    );
    (
        workspace.join("denied.txt").exists(),
        String::from_utf8_lossy(&output.stderr).into_owned(),
    )
}

#[test]
fn unusable_rule_files_refuse_every_command_and_say_why() {
    let valid = rule_that_blocks_denied_txt("action: block", "[bash]", "contains", "denied.txt");
    let rule = |action, tools, operator, value| {
        rule_that_blocks_denied_txt(action, tools, operator, value)
    };
    let block = "action: block";
    let cases: [(&str, String, &str); 19] = [
        ("empty", String::new(), "has no rules"),
        (
            "commented",
            valid
                .replace('\n', "\n# ")
                .replacen("version", "# version", 1),
            "has no rules",
        ),
        (
            "null-rules",
            "version: \"1.0\"\nrules:\n".into(),
            "has no rules",
        ),
        ("broken-yaml", format!("{valid}: : [\n"), "line"),
        (
            "rule-typo",
            valid.replace("rules:", "rule:"),
            "unknown field `rule`",
        ),
        (
            "extends",
            format!("extends: \"@veto/coding-agent\"\n{valid}"),
            "can't use extends",
        ),
        (
            "default-action",
            format!("settings: {{ default_action: block }}\n{valid}"),
            "default_action",
        ),
        (
            "economic",
            format!("economic: {{ budgets: [] }}\n{valid}"),
            "unknown field `economic`",
        ),
        (
            "no-action",
            rule("name: Block", "[bash]", "contains", "denied.txt"),
            "has no action",
        ),
        (
            "wrong-action",
            rule("action: deny", "[bash]", "contains", "denied.txt"),
            "\"deny\"",
        ),
        (
            "payment",
            rule(
                "action: require_payment",
                "[bash]",
                "contains",
                "denied.txt",
            ),
            "\"require_payment\"",
        ),
        (
            "star",
            rule(block, "[\"*\"]", "contains", "denied.txt"),
            "Leave tools out",
        ),
        (
            "wrong-operator",
            rule(block, "[bash]", "includes", "denied.txt"),
            "\"includes\"",
        ),
        (
            "sdk-operator",
            rule(block, "[bash]", "length_greater_than", "5"),
            "\"length_greater_than\"",
        ),
        (
            "broken-pattern",
            rule(block, "[bash]", "matches", "'(denied'"),
            "unclosed group",
        ),
        (
            "lookahead",
            rule(block, "[bash]", "matches", "'denied(?!x)'"),
            "look-around",
        ),
        (
            "in-text",
            rule(block, "[bash]", "in", "denied.txt"),
            "needs a list",
        ),
        (
            "number",
            rule(block, "[bash]", "contains", "7"),
            "needs text",
        ),
        (
            "groups",
            valid
                .replace(
                    "conditions:\n      - field",
                    "condition_groups:\n      - - field",
                )
                .replace("\n        operator", "\n          operator")
                .replace("\n        value", "\n          value")
                .replace("contains", "has"),
            "\"has\"",
        ),
    ];

    for (name, rules, says) in cases {
        let root = unique_temp_dir(&format!("unusable-{name}"));
        let workspace = root.join("workspace");
        write_local_project(&workspace, &rules);

        let (ran, stderr) = try_denied_write(&root, &workspace);

        assert!(!ran, "{name}: the command ran");
        assert!(
            stderr.contains("Veto couldn't load its rules."),
            "{name}: {stderr}"
        );
        assert!(
            stderr.contains("workspace/veto/rules/bash.yaml"),
            "{name}: {stderr}"
        );
        assert!(stderr.contains(says), "{name}: {stderr}");
    }
}

#[test]
fn unusable_rules_folders_refuse_every_command_and_say_why() {
    let valid = rule_that_blocks_denied_txt("action: block", "[bash]", "contains", "denied.txt");
    let other = rule_that_blocks_denied_txt("action: block", "[bash]", "contains", "other.txt");
    type Arrange<'a> = &'a dyn Fn(&Path);
    let cases: [(&str, Arrange, &str); 5] = [
        (
            "missing",
            &|rules| fs::remove_dir_all(rules).unwrap(),
            "doesn't exist",
        ),
        (
            "no-files",
            &|rules| fs::remove_file(rules.join("bash.yaml")).unwrap(),
            "has no rule files",
        ),
        (
            "other-extension",
            &|rules| fs::rename(rules.join("bash.yaml"), rules.join("bash.yaml.txt")).unwrap(),
            "has no rule files",
        ),
        (
            "broken-link",
            &|rules| symlink(rules.join("gone.yaml"), rules.join("shared.yaml")).unwrap(),
            "shared.yaml can't be read",
        ),
        (
            "one-broken-file",
            &|rules| {
                fs::write(rules.join("a.yaml"), &other).unwrap();
                fs::write(rules.join("bash.yaml"), valid.replace("contains", "has")).unwrap();
            },
            "bash.yaml",
        ),
    ];

    for (name, arrange, says) in cases {
        let root = unique_temp_dir(&format!("folder-{name}"));
        let workspace = root.join("workspace");
        write_local_project(&workspace, &valid);
        arrange(&workspace.join("veto").join("rules"));

        let (ran, stderr) = try_denied_write(&root, &workspace);

        assert!(!ran, "{name}: the command ran");
        assert!(
            stderr.contains("Veto couldn't load its rules."),
            "{name}: {stderr}"
        );
        assert!(stderr.contains(says), "{name}: {stderr}");
    }
}

#[test]
fn a_changed_rule_applies_to_the_next_command() {
    let root = unique_temp_dir("changed-rules");
    let workspace = root.join("workspace");
    let rules = workspace.join("veto").join("rules");
    let rule = |text| rule_that_blocks_denied_txt("action: block", "[bash]", "contains", text);
    write_local_project(&workspace, &rule("other.txt"));

    let runs = || {
        let _ = fs::remove_file(workspace.join("denied.txt"));
        try_denied_write(&root, &workspace).0
    };

    assert!(runs(), "the first rule allows this command");
    fs::write(rules.join("bash.yaml"), rule("denied.txt")).unwrap();
    assert!(!runs(), "the new rule blocks it");
    fs::write(rules.join("bash.yaml"), rule("other.txt")).unwrap();
    assert!(runs(), "the first rule is back");
    fs::remove_dir_all(&rules).unwrap();
    assert!(!runs(), "there are no rules left");
}

#[test]
fn local_rules_match_the_way_the_sdks_do() {
    let cases = [
        ("pattern", "operator: matches", "value: 'ECHO blocked'"),
        (
            "equals",
            "operator: equals",
            "value: 'ECHO blocked > denied.txt'",
        ),
        (
            "in",
            "operator: in",
            "value: [ls, 'ECHO blocked > denied.txt']",
        ),
        (
            "argv",
            "operator: contains",
            "value: 'echo blocked > denied.txt'",
        ),
    ];
    for (name, operator, value) in cases {
        let root = unique_temp_dir(&format!("same-{name}"));
        let workspace = root.join("workspace");
        let field = if name == "argv" { "argv" } else { "command" };
        write_local_project(
            &workspace,
            &format!(
                "rules:\n  - id: a\n    name: Blocked\n    action: block\n    conditions:\n      \
                 - field: arguments.{field}\n        {operator}\n        {value}\n"
            ),
        );

        let (ran, stderr) = try_denied_write(&root, &workspace);

        assert!(!ran, "{name}: the command ran");
        assert!(stderr.contains("[veto-bash] Blocked"), "{name}: {stderr}");
    }
}

#[test]
fn a_linked_rule_file_is_enforced() {
    let root = unique_temp_dir("linked");
    let workspace = root.join("workspace");
    write_local_project(&workspace, "rules: []\n");
    let shared = root.join("shared.yaml");
    fs::write(
        &shared,
        rule_that_blocks_denied_txt("action: block", "[bash]", "contains", "denied.txt"),
    )
    .unwrap();
    symlink(&shared, workspace.join("veto/rules/shared.yaml")).unwrap();

    let (ran, stderr) = try_denied_write(&root, &workspace);

    assert!(!ran, "stderr: {stderr}");
    assert!(stderr.contains("block-denied-write"), "stderr: {stderr}");
}

#[test]
fn rules_that_do_not_concern_bash_let_commands_run() {
    let cases = [
        ("none", "rules: []\n".to_string()),
        ("only-output-rules", "output_rules: []\n".to_string()),
        (
            "other-tool",
            rule_that_blocks_denied_txt(
                "action: block",
                "[transfer_funds]",
                "greater_than",
                "1000",
            ),
        ),
        (
            "warn",
            rule_that_blocks_denied_txt("action: warn", "[bash]", "contains", "denied.txt"),
        ),
        (
            "disabled",
            rule_that_blocks_denied_txt("enabled: false", "[bash]", "has", "denied.txt"),
        ),
    ];
    for (name, rules) in cases {
        let root = unique_temp_dir(&format!("usable-{name}"));
        let workspace = root.join("workspace");
        write_local_project(&workspace, &rules);

        let (ran, stderr) = try_denied_write(&root, &workspace);

        assert!(ran, "{name}: {stderr}");
    }
}

#[test]
fn mcp_serve_survives_invalid_request_and_executes_next_call() {
    let root = unique_temp_dir("mcp");
    let home = root.join("home");
    let workspace = root.join("workspace");
    fs::create_dir_all(&home).unwrap();
    fs::create_dir_all(&workspace).unwrap();
    write_local_project(
        &workspace,
        r#"rules:
  - id: allow-mcp-echo
    description: allow mcp echo
    action: allow
    tools: [bash]
    conditions:
      - field: arguments.command
        operator: equals
        value: echo mcp-ok
"#,
    );

    let mut child = Command::new(binary_path())
        .args(["mcp", "serve", "--offline"])
        .current_dir(&workspace)
        .env("HOME", &home)
        .env("VETO_BASH_REAL_BASH", "/bin/bash")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();

    let mut stdin = child.stdin.take().unwrap();
    let stdout = child.stdout.take().unwrap();
    let mut stderr = child.stderr.take().unwrap();
    let receiver = spawn_mcp_reader(stdout);

    write_mcp_message(
        &mut stdin,
        &json!({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {
                    "name": "integration-test",
                    "version": "0.0.0"
                }
            }
        }),
    );
    let initialize = recv_mcp_message(&receiver, &mut child, "initialize");
    assert_eq!(initialize["id"], 1);
    assert_eq!(initialize["result"]["serverInfo"]["name"], "veto-bash");

    write_mcp_message(
        &mut stdin,
        &json!({
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
            "params": {}
        }),
    );

    write_mcp_message(
        &mut stdin,
        &json!({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "bash_exec",
                "arguments": {
                    "argv": ["-lc", 123]
                }
            }
        }),
    );
    let invalid = recv_mcp_message(&receiver, &mut child, "invalid tools/call");
    assert_eq!(invalid["id"], 2);
    assert_eq!(invalid["error"]["code"], -32602);
    assert_eq!(invalid["error"]["message"], "argv entries must be strings");

    write_mcp_message(
        &mut stdin,
        &json!({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "bash_exec",
                "arguments": {
                    "argv": ["-lc", "echo mcp-ok"],
                    "cwd": workspace.to_string_lossy().to_string()
                }
            }
        }),
    );
    let success = recv_mcp_message(&receiver, &mut child, "successful tools/call");
    let text = success["result"]["content"][0]["text"].as_str().unwrap();
    assert_eq!(success["id"], 3);
    assert!(success["error"].is_null());
    assert!(text.contains("exitCode: 0"), "unexpected response: {text}");
    assert!(
        text.contains("stdout:\nmcp-ok\n"),
        "unexpected response: {text}"
    );

    drop(stdin);
    let status = wait_for_child_with_timeout(
        &mut child,
        &mut stderr,
        MCP_SHUTDOWN_TIMEOUT,
        "mcp serve shutdown after stdin close",
    );
    let mut stderr_text = String::new();
    stderr.read_to_string(&mut stderr_text).unwrap();
    assert!(status.success(), "stderr: {stderr_text}");
}
