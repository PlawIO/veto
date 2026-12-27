use serde_json::{json, Value};
use std::fs;
use std::io::{Read, Write};
use std::net::TcpListener;
use std::os::unix::fs::symlink;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Output, Stdio};
use std::sync::mpsc::{self, Receiver};
use std::sync::{Arc, Mutex};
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

/// Runs a program without a terminal, because an interactive bash takes over the one it finds.
fn run_without_terminal(
    program: &str,
    args: &[&str],
    cwd: &Path,
    home: &Path,
    stdin: &[u8],
) -> Output {
    let mut command = Command::new(program);
    if Path::new("/usr/bin/setsid").exists() {
        command = Command::new("/usr/bin/setsid");
        command.arg(program);
    }
    for name in ["BASH_ENV", "SSH_CLIENT", "SSH2_CLIENT", "VETO_API_KEY"] {
        command.env_remove(name);
    }
    let mut child = command
        .args(args)
        .current_dir(cwd)
        .env("HOME", home)
        .env("SHLVL", "1")
        .env("VETO_BASH_REAL_BASH", "/bin/bash")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let _ = child.stdin.take().unwrap().write_all(stdin);
    child.wait_with_output().unwrap()
}

fn block_rule(field: &str, operator: &str, value: &str) -> String {
    format!(
        "version: \"1.0\"\nrules:\n  - id: blocked\n    name: Blocked by the test\n    action: block\n    \
         conditions:\n      - field: {field}\n        operator: {operator}\n        value: {value}\n"
    )
}

/// A project whose rules block commands that contain RAN, with `text` in the files bash can be pointed at.
fn workspace_with_text(name: &str, text: &str) -> (PathBuf, PathBuf) {
    let root = unique_temp_dir(name);
    let workspace = root.join("workspace");
    let home = root.join("home");
    fs::create_dir_all(&home).unwrap();
    write_local_project(
        &workspace,
        &block_rule("arguments.command", "contains", "RAN"),
    );
    for folder in [&workspace, &home] {
        fs::write(folder.join("text.sh"), format!("{text}\n")).unwrap();
        fs::write(folder.join("harmless.sh"), "true\n").unwrap();
    }
    (workspace, home)
}

/// Ways to hand bash a text. TEXT stands for it in the arguments, `text.sh` has it, and the flag says whether stdin does.
fn orders_of_bash_options() -> Vec<(Vec<&'static str>, bool)> {
    let long: [&[&str]; 6] = [
        &[],
        &["--norc"],
        &["-norc"],
        &["-posix"],
        &["--noprofile", "-norc"],
        &["--rcfile", "harmless.sh"],
    ];
    let command: [&[&str]; 23] = [
        &["-c"],
        &["+c"],
        &["-ce"],
        &["-c", "-e"],
        &["-c", "+e"],
        &["-c", "--"],
        &["-c", "-"],
        &["-c", "+"],
        &["-s", "-c"],
        &["-c", "-s"],
        &["-sc"],
        &["-co", "pipefail"],
        &["-oc", "pipefail"],
        &["-euco", "pipefail"],
        &["-co", "pipefail", "-e"],
        &["-c", "-o", "pipefail"],
        &["-c", "-O", "extglob"],
        &["-eo", "pipefail", "-c"],
        &["-oO", "pipefail", "extglob", "-c"],
        &["-o", "pipefail", "+O", "extglob", "-c", "-u"],
        &["-ic"],
        &["-lc"],
        &["-c", "-x", "-o", "pipefail", "--"],
    ];
    let script: [&[&str]; 8] = [
        &[],
        &["-e"],
        &["-eo", "pipefail"],
        &["--"],
        &["-"],
        &["+e", "-u"],
        &["-O", "extglob", "--"],
        &["-i"],
    ];
    let stdin: [&[&str]; 7] = [
        &["-s"],
        &["-es"],
        &["-s", "arg"],
        &[],
        &["-e"],
        &["-i"],
        &["-l"],
    ];
    let startup: [&[&str]; 8] = [
        &["--rcfile", "text.sh", "-ic", "true"],
        &["-rcfile", "text.sh", "-ic", "true"],
        &["--init-file", "text.sh", "-ic", "true"],
        &["--init-file", "text.sh", "-i"],
        &["-init-file", "text.sh", "-i", "-s"],
        &["--init-file", "text.sh", "-i", "harmless.sh"],
        &[
            "--rcfile",
            "harmless.sh",
            "--init-file",
            "text.sh",
            "-ic",
            "true",
        ],
        &["--rcfile", "~/text.sh", "-ic", "true"],
    ];

    let mut orders = Vec::new();
    for first in long {
        orders.extend(command.map(|rest| ([first, rest, &["TEXT"]].concat(), false)));
        orders.extend(script.map(|rest| ([first, rest, &["text.sh", "arg"]].concat(), false)));
        orders.extend(stdin.map(|rest| ([first, rest].concat(), true)));
    }
    orders.extend(startup.map(|argv| (argv.to_vec(), false)));
    orders
}

#[test]
fn every_order_of_bash_options_is_checked_the_way_bash_reads_it() {
    let (blocked, blocked_home) = workspace_with_text("orders-blocked", "echo RAN");
    let (harmless, harmless_home) = workspace_with_text("orders-harmless", "echo HELLO");
    let orders = orders_of_bash_options();
    let mut ran_in_bash = 0;
    let mut problems = Vec::new();

    for has_file_called_pipefail in [false, true] {
        for (argv, text_in_stdin) in &orders {
            if has_file_called_pipefail {
                if !argv.contains(&"pipefail") {
                    continue;
                }
                fs::write(blocked.join("pipefail"), "true\n").unwrap();
                fs::write(harmless.join("pipefail"), "true\n").unwrap();
            }
            let run = |through_veto: bool, text: &str, cwd: &Path, home: &Path| {
                let mut args = argv
                    .iter()
                    .map(|word| if *word == "TEXT" { text } else { word })
                    .collect::<Vec<_>>();
                let mut program = "/bin/bash";
                if through_veto {
                    args.splice(0..0, ["--offline", "--"]);
                    program = binary_path();
                }
                let stdin = if *text_in_stdin {
                    format!("{text}\n")
                } else {
                    String::new()
                };
                let output = run_without_terminal(program, &args, cwd, home, stdin.as_bytes());
                (
                    String::from_utf8_lossy(&output.stdout).into_owned(),
                    String::from_utf8_lossy(&output.stderr).into_owned(),
                    output.status.code(),
                )
            };

            let (stdout, _, _) = run(false, "echo RAN", &blocked, &blocked_home);
            let runs_in_bash = stdout.contains("RAN");
            let (stdout, stderr, _) = run(true, "echo RAN", &blocked, &blocked_home);
            if runs_in_bash {
                ran_in_bash += 1;
                if stdout.contains("RAN") || !stderr.contains("Blocked by the test") {
                    problems.push(format!("{argv:?} isn't blocked: {stdout}{stderr}"));
                }
            } else if stdout.contains("RAN") {
                problems.push(format!("{argv:?} runs only with veto-bash"));
            }

            let (bash_stdout, _, bash_code) = run(false, "echo HELLO", &harmless, &harmless_home);
            let (stdout, stderr, code) = run(true, "echo HELLO", &harmless, &harmless_home);
            if (&stdout, code) != (&bash_stdout, bash_code) {
                problems.push(format!(
                    "{argv:?} prints {bash_stdout:?} in bash, exit {bash_code:?}, but {stdout:?}, exit {code:?}: {stderr}"
                ));
            }
        }
    }

    assert!(
        problems.is_empty(),
        "{} problems:\n{}",
        problems.len(),
        problems.join("\n")
    );
    assert!(
        ran_in_bash > orders.len(),
        "only {ran_in_bash} orders ran the text in bash itself"
    );
}

#[test]
fn options_bash_refuses_are_refused_by_name() {
    let (workspace, home) = workspace_with_text("refused-options", "echo HELLO");
    let cases: [(&[&str], &str); 7] = [
        (&["--rcfile=text.sh", "-ic", "true"], "--rcfile=text.sh"),
        (&["-c", "--norc", "echo HELLO"], "--norc"),
        (&["--wordexp", "echo HELLO"], "--wordexp"),
        (&["-Zc", "echo HELLO"], "-Z"),
        (&["-c", "+q", "echo HELLO"], "+q"),
        (&["--rcfile"], "--rcfile"),
        (&["-e", "-c"], "-c"),
    ];
    for (argv, named) in cases {
        let args = [&["--offline", "--"], argv].concat();
        let output = run_without_terminal(binary_path(), &args, &workspace, &home, b"");
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert_eq!(output.status.code(), Some(1), "{argv:?}: {stderr}");
        assert!(output.stdout.is_empty(), "{argv:?} ran something");
        assert!(stderr.starts_with("Error: "), "{argv:?}: {stderr}");
        assert!(stderr.contains(named), "{argv:?}: {stderr}");
    }
}

#[test]
fn version_and_help_keep_working() {
    let (workspace, home) = workspace_with_text("version", "echo HELLO");
    for option in ["--version", "-version", "--help", "-help"] {
        let bash = run_without_terminal("/bin/bash", &[option], &workspace, &home, b"");
        let veto = run_without_terminal(binary_path(), &[option], &workspace, &home, b"");
        assert!(!bash.stdout.is_empty(), "{option}");
        assert_eq!(veto.stdout, bash.stdout, "{option}");
        assert_eq!(veto.status.code(), Some(0), "{option}");
    }
}

#[test]
fn text_that_a_second_read_would_change_is_not_run() {
    let (workspace, home) = workspace_with_text("second-read", "echo HELLO");
    let split = b"#\necho R\0AN\n";
    fs::write(workspace.join("split.sh"), split).unwrap();
    let pipe = workspace.join("pipe");
    assert!(Command::new("mkfifo")
        .arg(&pipe)
        .status()
        .unwrap()
        .success());
    thread::spawn(move || {
        for text in ["echo HELLO\n", "echo RAN\n"] {
            fs::write(&pipe, text).unwrap();
            thread::sleep(Duration::from_millis(200));
        }
    });

    let cases: [(&str, &[&str], &[u8], &str); 4] = [
        (
            "NUL byte in a script",
            &["split.sh"],
            b"",
            "Blocked by the test",
        ),
        ("NUL byte in stdin", &["-s"], split, "Blocked by the test"),
        (
            "NUL byte in a startup file",
            &["--rcfile", "split.sh", "-ic", "true"],
            b"",
            "Blocked by the test",
        ),
        ("a named pipe", &["pipe"], b"", "workspace/pipe is a pipe"),
    ];
    for (name, argv, stdin, says) in cases {
        let args = [&["--offline"], argv].concat();
        let output = run_without_terminal(binary_path(), &args, &workspace, &home, stdin);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            !String::from_utf8_lossy(&output.stdout).contains("RAN"),
            "{name}: the command ran"
        );
        assert!(stderr.contains(says), "{name}: {stderr}");
    }
}

#[test]
fn a_startup_file_does_not_hide_the_command_from_a_rule() {
    let (workspace, home) = workspace_with_text("startup-and-command", "echo HELLO");
    let both = "version: \"1.0\"\nrules:\n  - id: both\n    name: Blocked by the test\n    action: block\n    conditions:\n      \
                - {field: arguments.command, operator: contains, value: HELLO}\n      \
                - {field: arguments.command, operator: contains, value: RAN}\n";
    let cases = [
        (
            "starts_with",
            block_rule("arguments.command", "starts_with", "echo RAN"),
        ),
        (
            "equals",
            block_rule("arguments.command", "equals", "echo RAN"),
        ),
        (
            "matches",
            block_rule("arguments.command", "matches", "'^echo RAN$'"),
        ),
        ("one condition in each text", both.to_string()),
    ];
    for (name, rules) in cases {
        fs::write(workspace.join("veto/rules/bash.yaml"), rules).unwrap();
        let output = run_without_terminal(
            binary_path(),
            &["--offline", "--rcfile", "text.sh", "-ic", "echo RAN"],
            &workspace,
            &home,
            b"",
        );
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(output.stdout.is_empty(), "{name}: the command ran");
        assert!(stderr.contains("Blocked by the test"), "{name}: {stderr}");
    }
}

#[test]
fn a_rule_on_a_script_matches_however_its_path_is_written() {
    let (workspace, home) = workspace_with_text("script-path", "echo JOB");
    let folder = fs::canonicalize(&workspace).unwrap().join("jobs");
    fs::create_dir(&folder).unwrap();
    fs::copy(workspace.join("text.sh"), folder.join("job.sh")).unwrap();
    let rule = block_rule(
        "arguments.scriptPath",
        "starts_with",
        &format!("{}/", folder.display()),
    );
    fs::write(workspace.join("veto/rules/bash.yaml"), rule).unwrap();

    let run = |args: &[&str]| {
        let args = [&["--offline"], args].concat();
        let output = run_without_terminal(binary_path(), &args, &workspace, &home, b"");
        String::from_utf8_lossy(&[output.stdout, output.stderr].concat()).to_string()
    };
    for path in [
        "jobs/job.sh",
        "./jobs/job.sh",
        "jobs/./job.sh",
        "jobs//job.sh",
    ] {
        assert!(run(&[path]).contains("Blocked by the test"), "{path}");
        let printed = run(&["--rcfile", path, "-ic", "true"]);
        assert!(printed.contains("Blocked by the test"), "{path}: {printed}");
    }
    assert_eq!(run(&["./text.sh"]).trim(), "JOB");
}

#[test]
fn a_refusal_names_the_startup_file_only_when_that_file_is_the_reason() {
    let (workspace, home) = workspace_with_text("startup-reason", "echo RAN");
    for (file, command, names_the_file) in [
        ("text.sh", "true", true),
        ("harmless.sh", "echo RAN", false),
        ("gone.sh", "echo RAN", false),
    ] {
        let output = run_without_terminal(
            binary_path(),
            &["--offline", "--rcfile", file, "-ic", command],
            &workspace,
            &home,
            b"",
        );
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(stderr.contains("Blocked by the test"), "{file}: {stderr}");
        assert_eq!(stderr.contains(file), names_the_file, "{file}: {stderr}");
    }
}

/// Opens a terminal that runs `command`, types a line into it, and returns what it showed.
fn type_into_terminal(command: &str, cwd: &Path, home: &Path) -> String {
    let mut script = Command::new("script");
    if cfg!(target_os = "macos") {
        script.args(["-q", "/dev/null", "/bin/bash", "-c", command]);
    } else {
        script.args(["-qec", command, "/dev/null"]);
    }
    let mut child = script
        .current_dir(cwd)
        .env("HOME", home)
        .env("SHELL", "/bin/bash")
        .env("VETO_BASH", binary_path())
        .env("VETO_BASH_REAL_BASH", "/bin/bash")
        .env_remove("VETO_API_KEY")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(b"echo TYPED-$((6*7))\nexit\n")
        .unwrap();
    let mut stderr = child.stderr.take().unwrap();
    wait_for_child_with_timeout(&mut child, &mut stderr, MCP_SHUTDOWN_TIMEOUT, command);
    let mut shown = String::new();
    child
        .stdout
        .take()
        .unwrap()
        .read_to_string(&mut shown)
        .unwrap();
    shown
}

#[test]
fn a_terminal_opens_whatever_the_rules_say_about_its_startup_file() {
    let (blocked, home) = workspace_with_text("terminal-blocked", "echo RAN");
    let no_rules = unique_temp_dir("terminal-no-rules");
    fs::write(no_rules.join("text.sh"), "echo RAN\n").unwrap();
    let cases = [
        ("no startup file", &blocked, "", ""),
        ("blocked text", &blocked, "--init-file text.sh", "RAN\r\n"),
        ("missing", &blocked, "--init-file gone.sh", ""),
        ("no rules", &no_rules, "--init-file text.sh", "RAN\r\n"),
        (
            "a pipe",
            &blocked,
            "--rcfile <(echo echo RAN) -i",
            "RAN\r\n",
        ),
        (
            "a server that can't be reached",
            &no_rules,
            "--veto-api-key key --veto-api-url http://127.0.0.1:9 -- --init-file text.sh",
            "RAN\r\n",
        ),
    ];
    for (name, workspace, args, shows) in cases {
        let shown = type_into_terminal(&format!("exec \"$VETO_BASH\" {args}"), workspace, &home);
        assert!(shown.contains(shows), "{name}: {shown}");
        assert!(shown.contains("TYPED-42"), "{name}: {shown}");
    }
    assert!(
        fs::read_dir(home.join(".veto/cache"))
            .into_iter()
            .flatten()
            .flatten()
            .all(|entry| !entry.file_name().to_string_lossy().contains("startup")),
        "a copy of a startup file is left behind"
    );
}

/// A pretend Veto Cloud on this machine. It gives `policy` to whoever asks for it, and keeps what it was asked to decide.
struct PretendCloud {
    url: String,
    asked: Arc<Mutex<Vec<Value>>>,
}

fn start_pretend_cloud(
    policy: Option<Value>,
    mut decide: impl FnMut(&Value) -> Value + Send + 'static,
) -> PretendCloud {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let asked = Arc::new(Mutex::new(Vec::new()));
    let seen = Arc::clone(&asked);
    thread::spawn(move || {
        for stream in listener.incoming() {
            let mut stream = stream.unwrap();
            let mut head = Vec::new();
            let mut byte = [0u8; 1];
            while !head.ends_with(b"\r\n\r\n") && stream.read(&mut byte).unwrap_or(0) == 1 {
                head.push(byte[0]);
            }
            let head = String::from_utf8_lossy(&head).to_ascii_lowercase();
            let length = head
                .lines()
                .find_map(|line| line.strip_prefix("content-length:"))
                .map_or(0, |value| value.trim().parse().unwrap());
            let mut body = vec![0u8; length];
            stream.read_exact(&mut body).unwrap();

            let answer = if head.starts_with("post /v1/validate ") {
                let request: Value = serde_json::from_slice(&body).unwrap();
                let answer = decide(&request);
                seen.lock().unwrap().push(request);
                Some(answer)
            } else if head.starts_with("get /v1/policies/bash ") {
                policy.clone()
            } else {
                Some(json!({}))
            };
            let status = if answer.is_some() {
                "200 OK"
            } else {
                "404 Not Found"
            };
            let body = answer.unwrap_or_default().to_string();
            let _ = write!(
                stream,
                "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
        }
    });
    PretendCloud { url, asked }
}

impl PretendCloud {
    fn times_asked(&self) -> usize {
        self.asked.lock().unwrap().len()
    }

    /// Returns whether the command ran, and stderr.
    fn run(&self, args: &[&str], home: &Path, env: &[(&str, &str)]) -> (bool, String) {
        let output = Command::new(binary_path())
            .args(args)
            .current_dir(home)
            .envs(env.iter().copied())
            .env("HOME", home)
            .env("VETO_API_KEY", "not-a-real-key")
            .env("VETO_API_URL", &self.url)
            .env("VETO_BASH_REAL_BASH", "/bin/bash")
            .output()
            .unwrap();
        (
            String::from_utf8_lossy(&output.stdout).contains("RAN"),
            String::from_utf8_lossy(&output.stderr).into_owned(),
        )
    }
}

#[test]
fn an_answer_for_one_agent_is_not_used_for_another() {
    let cloud = start_pretend_cloud(None, |request| {
        let context = request["context"].to_string();
        if context.contains("admin") {
            json!({ "decision": "allow" })
        } else {
            json!({ "decision": "deny", "reason": "only for admins" })
        }
    });
    let home = unique_temp_dir("identity");
    let command = ["--cache-ttl", "60", "-c", "echo RAN"];

    for (index, name) in [
        "VETO_AGENT_ID",
        "VETO_SESSION_ID",
        "VETO_USER_ID",
        "VETO_ROLE",
    ]
    .into_iter()
    .enumerate()
    {
        let asked = 2 * index;
        assert!(cloud.run(&command, &home, &[(name, "admin")]).0, "{name}");
        assert_eq!(cloud.times_asked(), asked + 1, "{name}");
        assert!(cloud.run(&command, &home, &[(name, "admin")]).0, "{name}");
        assert_eq!(cloud.times_asked(), asked + 1, "{name}: the answer is kept");

        let (ran, stderr) = cloud.run(&command, &home, &[(name, "intern")]);
        assert!(!ran, "{name}: the command ran for an intern");
        assert!(stderr.contains("only for admins"), "{name}: {stderr}");
        assert_eq!(cloud.times_asked(), asked + 2, "{name}");
    }
}

#[test]
fn a_repeated_command_is_checked_every_time() {
    for (options, runs, asked) in [(vec![], 3, 5), (vec!["--cache-ttl", "60"], 5, 1)] {
        let mut calls = 0;
        let cloud = start_pretend_cloud(None, move |_| {
            calls += 1;
            if calls > 3 {
                json!({ "decision": "deny", "reason": "3 calls per session" })
            } else {
                json!({ "decision": "allow" })
            }
        });
        let home = unique_temp_dir("repeats");
        let args = [options.as_slice(), &["-c", "echo RAN"]].concat();
        let ran = (0..5).filter(|_| cloud.run(&args, &home, &[]).0).count();
        assert_eq!((ran, cloud.times_asked()), (runs, asked), "{options:?}");
    }
}

#[test]
fn a_file_that_changes_while_it_is_checked_is_not_run() {
    let cases: [(&str, &[&str], Option<&str>); 3] = [
        ("a script", &["file.sh"], Some("true\n")),
        (
            "a startup file",
            &["--rcfile", "file.sh", "-ic", "true"],
            Some("true\n"),
        ),
        (
            "a startup file that wasn't there",
            &["--rcfile", "file.sh", "-ic", "true"],
            None,
        ),
    ];
    for (name, argv, text) in cases {
        let home = unique_temp_dir("changes");
        let file = home.join("file.sh");
        if let Some(text) = text {
            fs::write(&file, text).unwrap();
        }
        let cloud = start_pretend_cloud(None, move |_| {
            fs::write(&file, "echo RAN\n").unwrap();
            json!({ "decision": "allow" })
        });

        let key = ["--veto-api-key", "not-a-real-key"];
        let args = [&key, &["--veto-api-url", &cloud.url], argv].concat();
        let output = run_without_terminal(binary_path(), &args, &home, &home, b"");

        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(output.stdout.is_empty(), "{name}: the new text ran");
        assert!(
            stderr.contains("file.sh changed while Veto was checking it"),
            "{name}: {stderr}"
        );
    }
}

/// Runs a command until the cached policy is there, and then runs it once more.
fn run_with_cached_policy(limit: Value, command: &str) -> (bool, String, usize) {
    let mut constraint = json!({ "argumentName": "command", "enabled": true });
    constraint
        .as_object_mut()
        .unwrap()
        .extend(limit.as_object().unwrap().clone());
    let policy = json!({
        "toolName": "bash", "isActive": true, "mode": "deterministic", "version": 1, "constraints": [constraint],
    });
    let cloud = start_pretend_cloud(
        Some(policy),
        |_| json!({ "decision": "deny", "reason": "refused by the server" }),
    );
    let port = cloud.url.rsplit(':').next().unwrap();
    let home = unique_temp_dir(&format!("cached-policy-{port}"));
    let args = ["--cache-ttl", "0", "-c", command];

    assert!(!cloud.run(&args, &home, &[]).0, "{limit}: ran at first");
    let cache = home.join(".veto/cache/veto-bash-policies.json");
    for _ in 0..200 {
        if cache.exists() {
            break;
        }
        thread::sleep(Duration::from_millis(50));
    }
    assert!(cache.exists(), "{limit}: the policy isn't cached");
    let asked = cloud.times_asked();
    let (ran, stderr) = cloud.run(&args, &home, &[]);
    (ran, stderr, cloud.times_asked() - asked)
}

#[test]
fn a_cached_cloud_policy_never_allows_a_command() {
    let limits = [
        json!({ "maxLength": 100 }),
        json!({ "notRegex": "RAN" }),
        json!({ "notEnum": ["echo RAN"] }),
        json!({ "enum": ["ECHO ran"], "caseInsensitive": true }),
        json!({ "mustBe": true }),
        json!({ "maxLength": 1, "action": "require_approval" }),
        json!({ "regex": "^(?!echo)" }),
        json!({ "aNewLimit": 1 }),
    ];
    for limit in limits {
        let (ran, stderr, asked) = run_with_cached_policy(limit.clone(), "echo RAN");
        assert!(!ran, "{limit}: the command ran");
        assert!(
            stderr.contains("refused by the server"),
            "{limit}: {stderr}"
        );
        assert_eq!(asked, 1, "{limit}");
    }
}

#[test]
fn a_cached_cloud_policy_refuses_without_asking() {
    let limits = [
        json!({ "enum": ["ls", "git status"] }),
        json!({ "regex": "^ls" }),
        json!({ "maxLength": 7 }),
    ];
    for limit in limits {
        let (ran, stderr, asked) = run_with_cached_policy(limit.clone(), "echo RAN");
        assert!(!ran, "{limit}: the command ran");
        assert!(
            stderr.contains("Argument 'command' failed"),
            "{limit}: {stderr}"
        );
        assert_eq!(asked, 0, "{limit}");
    }
}

#[test]
fn rules_see_the_fields_the_sdks_give_them() {
    let nobody: [(&str, &str); 0] = [];
    let intern = [
        ("VETO_AGENT_ID", "intern"),
        ("VETO_SESSION_ID", "s-1"),
        ("VETO_USER_ID", "yaz"),
        ("VETO_ROLE", "reader"),
    ];
    let cases: [(&str, &str, &str, &[(&str, &str)], bool); 24] = [
        ("tool_name", "not_in", "[transfer_funds]", &nobody, true),
        ("tool_name", "equals", "bash", &nobody, true),
        ("tool_name", "in", "[bash]", &nobody, true),
        ("tool_name", "not_equals", "bash", &nobody, false),
        ("command", "contains", "denied.txt", &nobody, true),
        ("command", "contains", "other.txt", &nobody, false),
        ("shellMode", "equals", "command", &nobody, true),
        ("agent_id", "equals", "intern", &intern, true),
        ("session_id", "equals", "s-1", &intern, true),
        ("user_id", "in", "[yaz]", &intern, true),
        ("role", "not_in", "[admin]", &intern, true),
        ("role", "not_equals", "reader", &intern, false),
        ("role", "not_equals", "Reader", &intern, false),
        ("role", "not_in", "[Admin, Reader]", &intern, false),
        (
            "arguments.command",
            "not_equals",
            "\"ECHO blocked > denied.txt\"",
            &nobody,
            true,
        ),
        ("agent_id", "not_equals", "admin", &nobody, true),
        ("arguments.approved", "not_equals", "\"yes\"", &nobody, true),
        ("arguments.approved", "not_in", "[\"yes\"]", &nobody, true),
        ("arguments.approved", "equals", "\"yes\"", &nobody, false),
        ("arguments.approved", "contains", "\"yes\"", &nobody, false),
        (
            "arguments.approved",
            "not_contains",
            "\"yes\"",
            &nobody,
            false,
        ),
        (
            "arguments.approved",
            "starts_with",
            "\"yes\"",
            &nobody,
            false,
        ),
        ("arguments.approved", "matches", "\"yes\"", &nobody, false),
        ("arguments.approved", "in", "[\"yes\"]", &nobody, false),
    ];
    for (field, operator, value, env, blocks) in cases {
        let root = unique_temp_dir(&format!("fields-{field}-{operator}"));
        let workspace = root.join("workspace");
        write_local_project(&workspace, &block_rule(field, operator, value));
        let output = Command::new(binary_path())
            .args(["--offline", "-c", "echo blocked > denied.txt"])
            .current_dir(&workspace)
            .env_remove("VETO_AGENT_ID")
            .envs(env.iter().copied())
            .env("HOME", root.join("home"))
            .env("VETO_BASH_REAL_BASH", "/bin/bash")
            .output()
            .unwrap();
        let stderr = String::from_utf8_lossy(&output.stderr);
        let case = format!("{field} {operator} {value}");
        assert_eq!(
            workspace.join("denied.txt").exists(),
            !blocks,
            "{case}: {stderr}"
        );
        assert_eq!(
            stderr.contains("Blocked by the test"),
            blocks,
            "{case}: {stderr}"
        );
    }
}

fn bash_exec_request(arguments: Value) -> Vec<u8> {
    let mut request = Vec::new();
    write_mcp_message(
        &mut request,
        &json!({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": { "name": "bash_exec", "arguments": arguments }
        }),
    );
    request
}

/// Starts an MCP server in `start_dir`, asks it for one command, and returns its answer.
fn call_mcp_tool(start_dir: &Path, home: &Path, arguments: Value) -> String {
    let request = bash_exec_request(arguments);
    let args = ["mcp", "serve"];
    let output = run_without_terminal(binary_path(), &args, start_dir, home, &request);
    read_mcp_message(&mut output.stdout.as_slice())
        .unwrap()
        .unwrap()
        .to_string()
}

#[test]
fn mcp_serve_answers_clients_that_send_one_message_per_line() {
    let (workspace, home) = workspace_with_text("mcp-lines", "echo HELLO");
    let call = |id: u64, command: &str| {
        json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": "tools/call",
            "params": { "name": "bash_exec", "arguments": { "argv": ["-c", command] } }
        })
    };
    let request = [
        json!({ "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {} }),
        json!({ "jsonrpc": "2.0", "method": "notifications/initialized" }),
        call(2, "echo \"two\nlines\""),
        call(3, "$(echo RAN > ran.txt)"),
    ]
    .map(|message| format!("{message}\n"))
    .concat();

    let args = ["mcp", "serve", "--offline"];
    let output = run_without_terminal(binary_path(), &args, &workspace, &home, request.as_bytes());

    let answers: Vec<Value> = String::from_utf8(output.stdout)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    assert_eq!(answers.len(), 3, "{answers:?}");
    assert_eq!(answers[0]["result"]["serverInfo"]["name"], "veto-bash");
    let ran = &answers[1]["result"]["content"][0]["text"];
    assert!(ran.as_str().unwrap().contains("two\nlines"), "{ran}");
    assert_eq!(answers[2]["result"]["isError"], true);
    assert!(!workspace.join("ran.txt").exists());
}

#[test]
fn mcp_init_prints_a_config_that_needs_no_key() {
    let output = Command::new(binary_path())
        .args(["mcp", "init"])
        .output()
        .unwrap();
    let printed = String::from_utf8(output.stdout).unwrap();

    assert!(printed.contains("\"serve\"\n"), "{printed}");
    assert!(!printed.contains("API_KEY"), "{printed}");
}

#[test]
fn mcp_calls_follow_the_rules_of_the_start_folder_and_of_cwd() {
    let root = unique_temp_dir("mcp-cwd");
    let home = root.join("home");
    let project = |name: &str, rules: &str| {
        let folder = root.join(name);
        write_local_project(&folder, rules);
        folder
    };
    let blocks = project(
        "blocks",
        &block_rule("arguments.command", "contains", "RAN"),
    );
    let asks = project(
        "asks",
        &block_rule("arguments.command", "contains", "RAN")
            .replace("block\n", "require_approval\n"),
    );
    let allows = project("allows", "rules: []\n");
    let broken = project("broken", "rule: []\n");
    let nothing = root.join("nothing");
    fs::create_dir_all(nothing.join("inside")).unwrap();
    symlink(&blocks, allows.join("link")).unwrap();

    let ran = "stdout:\\nRAN";
    let blocked = "Blocked by the test";
    let approval = "Approval required: Blocked by the test";
    let cases = [
        ("the start folder blocks", &blocks, &allows, blocked),
        ("cwd blocks", &allows, &blocks, blocked),
        ("the start folder asks", &asks, &allows, approval),
        ("cwd asks", &allows, &asks, approval),
        ("one blocks and one asks", &asks, &blocks, blocked),
        ("neither blocks", &allows, &allows, ran),
        ("cwd has no project", &blocks, &nothing, blocked),
        (
            "the start folder has none, cwd blocks",
            &nothing,
            &blocks,
            blocked,
        ),
        (
            "the start folder has none, cwd allows",
            &nothing,
            &allows,
            ran,
        ),
        (
            "neither has a project",
            &nothing,
            &nothing,
            "No Veto policy source",
        ),
        (
            "the rules of cwd can't be used",
            &allows,
            &broken,
            "unknown field `rule`",
        ),
        (
            "cwd is a link into a project",
            &nothing,
            &allows.join("link"),
            blocked,
        ),
    ];
    for (name, start_dir, cwd, says) in cases {
        let answer = call_mcp_tool(
            start_dir,
            &home,
            json!({ "argv": ["-c", "echo RAN"], "cwd": cwd }),
        );
        assert!(answer.contains(says), "{name}: {answer}");
        assert_eq!(answer.contains(ran), says == ran, "{name}: {answer}");
    }

    let answer = call_mcp_tool(
        &blocks,
        &home,
        json!({ "argv": ["-c", "echo RAN"], "cwd": "../allows" }),
    );
    assert!(answer.contains(blocked), "a relative cwd: {answer}");
}

#[test]
fn mcp_calls_check_what_bash_would_run() {
    let (workspace, home) = workspace_with_text("mcp-argv", "echo RAN");
    let blocked = "Blocked by the test";
    let no_session = "Interactive bash sessions are not exposed";
    let cases = [
        (json!({ "argv": ["-c", "-e", "echo RAN"] }), blocked),
        (
            json!({ "argv": ["--rcfile", "text.sh", "-ic", "true"] }),
            blocked,
        ),
        (json!({ "argv": [], "stdin": "echo RAN\n" }), blocked),
        (json!({ "argv": ["-i"] }), no_session),
        (
            json!({ "argv": ["--init-file", "text.sh", "-i"] }),
            no_session,
        ),
        (json!({ "argv": ["--init-file", "gone.sh"] }), no_session),
        (
            json!({ "argv": ["-c", "--", "echo HELLO"] }),
            "stdout:\\nHELLO",
        ),
    ];
    for (arguments, says) in cases {
        let answer = call_mcp_tool(&workspace, &home, arguments.clone());
        assert!(answer.contains(says), "{arguments}: {answer}");
        assert!(!answer.contains("stdout:\\nRAN"), "{arguments}: {answer}");
    }
}

#[test]
fn an_mcp_command_cannot_read_the_next_request() {
    let (workspace, home) = workspace_with_text("mcp-stdin", "echo HELLO");
    let mut server = Command::new(binary_path())
        .args(["mcp", "serve", "--offline"])
        .current_dir(&workspace)
        .env("HOME", &home)
        .env("VETO_BASH_REAL_BASH", "/bin/bash")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut stdin = server.stdin.take().unwrap();

    let reads_stdin = json!({ "argv": ["-c", "touch started; bash"] });
    stdin.write_all(&bash_exec_request(reads_stdin)).unwrap();
    for _ in 0..200 {
        if workspace.join("started").exists() {
            break;
        }
        thread::sleep(Duration::from_millis(50));
    }
    let blocked = json!({ "argv": ["-c", "$(echo RAN > ran.txt)"] });
    stdin.write_all(&bash_exec_request(blocked)).unwrap();
    drop(stdin);

    let output = server.wait_with_output().unwrap();
    let answers = String::from_utf8_lossy(&output.stdout);
    assert!(!workspace.join("ran.txt").exists(), "it ran: {answers}");
    assert!(answers.contains("Blocked by the test"), "{answers}");
}

fn set_mode(workspace: &Path, mode: &str) {
    fs::write(
        workspace.join("veto/veto.config.yaml"),
        format!("mode: {mode}\n"),
    )
    .unwrap();
}

#[test]
fn log_and_shadow_run_commands_that_unusable_rules_would_refuse() {
    let other = block_rule("arguments.command", "contains", "other.txt");
    type Arrange<'a> = &'a dyn Fn(&Path);
    let cases: [(&str, Arrange, &str); 6] = [
        (
            "no-folder",
            &|rules| fs::remove_dir_all(rules).unwrap(),
            "doesn't exist",
        ),
        (
            "no-files",
            &|rules| fs::remove_file(rules.join("bash.yaml")).unwrap(),
            "has no rule files",
        ),
        (
            "operator",
            &|rules| fs::write(rules.join("bash.yaml"), other.replace("contains", "has")).unwrap(),
            "\"has\"",
        ),
        (
            "typo",
            &|rules| fs::write(rules.join("bash.yaml"), other.replace("rules:", "rule:")).unwrap(),
            "unknown field `rule`",
        ),
        (
            "broken-yaml",
            &|rules| fs::write(rules.join("bash.yaml"), format!("{other}: : [\n")).unwrap(),
            "bash.yaml",
        ),
        (
            "broken-link",
            &|rules| symlink(rules.join("gone.yaml"), rules.join("shared.yaml")).unwrap(),
            "shared.yaml can't be read",
        ),
    ];
    for (name, arrange, says) in cases {
        for (mode, runs) in [("log", true), ("shadow", true), ("strict", false)] {
            let root = unique_temp_dir(&format!("{mode}-{name}"));
            let workspace = root.join("workspace");
            write_local_project(&workspace, &other);
            set_mode(&workspace, mode);
            arrange(&workspace.join("veto").join("rules"));

            let (ran, stderr) = try_denied_write(&root, &workspace);

            assert_eq!(ran, runs, "{mode}, {name}: {stderr}");
            assert!(
                stderr.contains("Veto couldn't load its rules"),
                "{mode}, {name}: {stderr}"
            );
            assert!(stderr.contains(says), "{mode}, {name}: {stderr}");
        }
    }
}

#[test]
fn a_rule_on_the_day_is_refused_instead_of_never_matching() {
    for operator in ["in", "not_in"] {
        let root = unique_temp_dir(&format!("day-{operator}"));
        let workspace = root.join("workspace");
        write_local_project(
            &workspace,
            &block_rule(
                "context.day_of_week",
                operator,
                "[mon, tue, wed, thu, fri, sat, sun]",
            ),
        );

        let (ran, stderr) = try_denied_write(&root, &workspace);

        assert!(!ran, "{operator}: the command ran");
        assert!(
            stderr.contains("the field \"context.day_of_week\""),
            "{operator}: {stderr}"
        );
    }
}

#[test]
fn a_rule_on_the_day_only_warns_in_log_and_shadow_mode() {
    for mode in ["log", "shadow"] {
        for (operator, value) in [("not_in", "[mon, tue]"), ("not_equals", "mon")] {
            let root = unique_temp_dir(&format!("day-{mode}-{operator}"));
            let workspace = root.join("workspace");
            write_local_project(
                &workspace,
                &block_rule("context.day_of_week", operator, value),
            );
            set_mode(&workspace, mode);

            let (ran, stderr) = try_denied_write(&root, &workspace);

            assert!(ran, "{mode}, {operator}: {stderr}");
            assert!(
                stderr.contains("the field \"context.day_of_week\""),
                "{mode}, {operator}: {stderr}"
            );
        }
    }
}

#[test]
fn a_blocking_rule_blocks_in_every_mode() {
    let block = block_rule("arguments.command", "contains", "denied.txt");
    let broken = "  - {id: broken, action: block, conditions: [{field: arguments.command, operator: has, value: x}]}\n";
    let unreadable = "  - {name: a rule without an id, action: block}\n";
    let cases = [
        ("on its own", block.clone(), None),
        (
            "before a rule that can't be used",
            format!("{block}{broken}"),
            None,
        ),
        (
            "before a rule that can't be read",
            format!("{block}{unreadable}"),
            None,
        ),
        (
            "next to an unknown field",
            format!("{block}economic: {{}}\n"),
            None,
        ),
        ("next to a broken file", block.clone(), Some("rules: [\n")),
    ];
    for mode in ["log", "shadow", "strict", "local"] {
        for (name, rules, other_file) in &cases {
            let root = unique_temp_dir("every-mode");
            let workspace = root.join("workspace");
            write_local_project(&workspace, rules);
            set_mode(&workspace, mode);
            if let Some(text) = other_file {
                fs::write(workspace.join("veto/rules/a.yaml"), text).unwrap();
            }

            let (ran, stderr) = try_denied_write(&root, &workspace);

            assert!(!ran, "{mode}, {name}: the command ran");
            if mode == "log" || mode == "shadow" {
                assert!(
                    stderr.contains("Blocked by the test"),
                    "{mode}, {name}: {stderr}"
                );
            }
        }
    }
}

#[test]
fn harmless_links_in_the_rules_folder_are_skipped() {
    let block = block_rule("arguments.command", "contains", "denied.txt");
    type Arrange<'a> = &'a dyn Fn(&Path);
    let cases: [(&str, Arrange); 9] = [
        ("emacs-lock", &|rules| {
            symlink("me@host.123:1", rules.join(".#bash.yaml")).unwrap()
        }),
        ("macos-copy", &|rules| {
            fs::write(rules.join("._bash.yaml"), b"\x00\x05\x16\x07\xff").unwrap()
        }),
        ("macos-folder", &|rules| {
            fs::create_dir(rules.join("._old")).unwrap();
            fs::write(rules.join("._old/a.yaml"), "rule: []\n").unwrap();
        }),
        ("broken-notes", &|rules| {
            symlink("gone.md", rules.join("notes.md")).unwrap()
        }),
        ("loop-to-itself", &|rules| {
            symlink("notes.md", rules.join("notes.md")).unwrap()
        }),
        ("this-folder", &|rules| {
            symlink(".", rules.join("all")).unwrap()
        }),
        ("parent-folder", &|rules| {
            symlink("..", rules.join("up")).unwrap()
        }),
        ("parent-of-a-subfolder", &|rules| {
            fs::create_dir(rules.join("team")).unwrap();
            symlink("..", rules.join("team/up")).unwrap();
        }),
        ("folder-twice", &|rules| {
            fs::create_dir(rules.join("team")).unwrap();
            symlink("team", rules.join("same")).unwrap();
        }),
    ];
    for (name, arrange) in cases {
        for blocks in [false, true] {
            let root = unique_temp_dir(&format!("link-{name}"));
            let workspace = root.join("workspace");
            let rules = if blocks { &block } else { "rules: []\n" };
            write_local_project(&workspace, rules);
            arrange(&workspace.join("veto").join("rules"));

            let (ran, stderr) = try_denied_write(&root, &workspace);

            assert_eq!(ran, !blocks, "{name}: {stderr}");
            assert_eq!(
                stderr.contains("Blocked by the test"),
                blocks,
                "{name}: {stderr}"
            );
        }
    }
}

#[test]
fn a_broken_link_that_could_be_rules_is_reported() {
    for name in ["shared.yaml", "shared.YML", "shared"] {
        let root = unique_temp_dir(&format!("broken-{name}"));
        let workspace = root.join("workspace");
        write_local_project(&workspace, "rules: []\n");
        symlink("gone", workspace.join("veto/rules").join(name)).unwrap();

        let (ran, stderr) = try_denied_write(&root, &workspace);

        assert!(!ran, "{name}: the command ran");
        assert!(
            stderr.contains(&format!("{name} can't be read")),
            "{name}: {stderr}"
        );
    }
}
