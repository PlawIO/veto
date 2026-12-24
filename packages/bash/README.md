# veto-bash

![npm](https://img.shields.io/npm/v/veto-bash?color=000000)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](../../LICENSE)

`veto-bash` is a Rust-first policy runtime for bash tool calls with MCP support. The npm package in @packages/bash ships the native runtime plus a small Node helper command; the hot path lives in the native crate at @crates/veto-bash.

## First integration path

For application tools, start with the SDK public entrypoint:

```ts
import { protect } from "veto-sdk";

const safeTools = await protect(tools);
```

Use `veto-bash` when the tool being governed is a shell command or a bash MCP server. `Veto.init()` and `.wrap()` are advanced SDK APIs.

## Architecture

- native runtime owns bash argv parsing, local deterministic evaluation, real bash handoff, approval polling, decision caching, policy SWR refresh, audit spooling, and MCP stdio mode
- npm package ships the current-platform native binary produced during `pnpm --filter veto-bash build`
- the `veto-bash` command is a setup/helper entrypoint; shadowed `bash` should point at the packaged native binary path, not the JS helper
- inspectable executions fail closed by default

Without an API key, or with `--offline`, the rules of your local project decide in-process. With a key, Veto Cloud decides about every command, repeated ones included:

1. cached cloud policy for tool `bash` forbids the command → refuse in-process
2. everything else → call cloud `POST /v1/validate`
3. cloud network failure + local project present → local project fallback
4. cloud network failure + no local project → fail closed

A cached policy never allows a command, because the server also checks what a cached policy can't hold, such as an emergency stop. The policy is refreshed in the background after a minute and ignored after five.

In a test on a Linux server, the runtime added about 4 ms to a command with local rules. With an API key it added about half a second, and about a second when it also had to refresh the cached policy. Almost all of that is `scrypt` deriving the name of the cache entries from the key. The time cloud takes to answer comes on top.

`--cache-ttl 60` remembers cloud's answer for 60 seconds and uses it again for the same command from the same folder, agent, session, user and role. Cloud doesn't see those repeats. A limit on calls counts them as one, and an emergency stop can take up to 60 seconds to reach them. It saves only the time cloud takes to answer, so it's off by default.

## Install

```bash
npm install --global veto-bash
```

This PR intentionally does not fake a universal native distribution pipeline. Today the supported story is:

- build from this repo with Cargo available, or
- install a package artifact built on the same platform/arch as the target machine

There are no cross-platform prebuilt binaries in this PR yet.

## Shadow `bash` in `PATH`

```bash
mkdir -p "$HOME/.veto/bin"
VETO_BASH_NATIVE="$(veto-bash native-path)"
ln -sf "$VETO_BASH_NATIVE" "$HOME/.veto/bin/bash"
export PATH="$HOME/.veto/bin:$PATH"
export VETO_BASH_REAL_BASH=/bin/bash
```

`veto-bash native-path` is a one-time helper for setup. After that, intercepted `bash` launches hit the native binary directly with no Node process in front of the hot path.

The runtime resolves the real shell in this order:

1. `VETO_BASH_REAL_BASH`
2. `/bin/bash`
3. `/usr/bin/bash`

If none exist, execution fails clearly instead of recursing into the wrapper.

## Direct wrapper usage

Wrapper flags must appear before the bash argv. Use `--` to stop wrapper parsing.

```bash
bash --veto-api-key "$VETO_API_KEY" -c 'echo hello'
bash --veto-api-key "$VETO_API_KEY" -lc 'npm publish --dry-run'
bash --veto-api-key "$VETO_API_KEY" ./scripts/deploy.sh staging
printf 'echo from stdin\n' | bash --veto-api-key "$VETO_API_KEY" -s
bash --offline -c 'pnpm test'
```

If you invoke `veto-bash` directly, it still forwards into the native runtime, but the recommended bash-shadowing setup is the native binary path above so warm command interception stays fully native.

Supported inspectable modes:

- `bash -c 'echo hello'`
- bundled short flags like `bash -lc 'echo hello'`, and options in any order bash accepts, like `bash -euo pipefail -c 'echo hello'`
- script-file execution by reading the script contents before exec
- `bash -s`, or commands piped into `bash`, with buffered stdin validation
- a file after `--rcfile` or `--init-file`, checked together with the command. Without a command it's checked too, unless `bash` runs in a terminal

If bash would reject an option, or the runtime doesn't know it, the command is refused and the option is named.

Interactive shells without an inspectable command source (`bash`, `bash -l`, `bash -i`) pass through to the real shell in direct wrapper mode. What's typed in a terminal isn't checked, and neither is the file an editor such as VS Code starts it with. Interactive shells are rejected in MCP mode.

## MCP

`veto-bash` can run as a generic stdio MCP server so an external agent can disable its built-in shell tool and delegate to the guarded runtime instead.

Start the server inside your project:

```bash
veto-bash mcp serve --veto-api-key "$VETO_API_KEY"
```

With an API key, Veto Cloud decides about every call. Without one, or with `--offline`, your local rules do. Those of the folder it starts in always apply. If a call's `cwd` belongs to another project with local rules, those apply too: the command runs only when neither project blocks it or asks for approval. If the start folder has no project, only the project of `cwd` counts, so the caller chooses which rules apply.

Emit ready-to-paste config:

```bash
veto-bash mcp init
veto-bash mcp init --output ./veto-bash-mcp-snippets.txt
```

Current MCP surface:

- `bash_exec` — execute guarded bash argv with optional `cwd` and `stdin`. Bash reads its commands from `stdin` when `argv` has none; a `-c` command or a script file gets an empty stdin

Example generic MCP config:

```json
{
  "mcpServers": {
    "veto-bash": {
      "command": "veto-bash",
      "args": ["mcp", "serve", "--veto-api-key", "${VETO_API_KEY}"],
      "env": {
        "VETO_BASH_REAL_BASH": "/bin/bash"
      }
    }
  }
}
```

## Validation contract

Cloud validation uses tool name `bash` and `POST /v1/validate` with camelCase payloads. `arguments.command` remains the canonical field so existing policy packs keep working.

```json
{
  "toolName": "bash",
  "arguments": {
    "command": "rm -rf /tmp/demo",
    "cwd": "/workspace/app",
    "argv": ["-c", "rm -rf /tmp/demo"],
    "shellMode": "command"
  }
}
```

## Deterministic local evaluation

Two local deterministic sources exist:

- nearby local project rules discovered from `./veto/veto.config.yaml`
- cached cloud `bash` policy fetched from `GET /v1/policies/bash`

The native evaluator handles the bash policy subset needed for fast command interception:

- `arguments.command` string checks
- regex checks
- enum / inclusion checks
- presence / length / numeric bounds

A cached cloud policy can only refuse. The runtime leaves the decision to cloud when a policy has session constraints or rate limits, when a limit has `action: require_approval`, and when a limit is one it can't check itself, such as `notRegex`, `notEnum`, `mustBe`, `caseInsensitive` or a dynamic limit.

For nearby local project rules, keep the current Rust subset in mind:

- the runtime discovers plain rule files from `veto/veto.config.yaml` and `veto/rules/**`
- local rule evaluation currently understands `allow`, `block`, and `require_approval`, with the operators `equals`, `not_equals`, `contains`, `not_contains`, `starts_with`, `ends_with`, `matches`, `in`, and `not_in`
- rule-file `extends` is not supported in the native local path yet; use flattened local rules or cloud validation instead
- a condition can use `tool_name`, `agent_id`, `session_id`, `user_id`, `role`, and each argument with or without `arguments.` in front, such as `arguments.command` or `command`. If the field isn't there, `not_equals` and `not_in` match and the other operators don't. Capitals don't matter, except when `not_equals` or `not_in` compares an argument
- `context.time` and `context.day_of_week` work only in the SDKs
- output rules are not applied

If the runtime can't use your rules, it refuses every command and says which file to fix. This covers a missing or empty rules folder, a file it can't read, and a rule for `bash` with an action, operator, pattern, or field it doesn't support. If you want no local rules, add a file with `version: "1.0"` and `rules: []`.

With `mode: log` or `mode: shadow`, it prints that problem on stderr and runs the command. The rules it can read still apply: a rule with `block` or `require_approval` stops a command in every mode, `log` and `shadow` included.

## Cache layout

- decision cache, used only with `--cache-ttl`: `$HOME/.veto/cache/veto-bash-decisions.json`
- cloud policy cache: `$HOME/.veto/cache/veto-bash-policies.json`
- audit spool: `$HOME/.veto/audit/veto-bash-spool.jsonl`

Decision-cache key fields are:

- requested mode
- API URL
- API-key namespace derived with `scrypt` from the API key
- command text
- cwd
- original bash argv
- shell mode
- script path
- discovered local Veto directory
- agent, session, user and role, from `VETO_AGENT_ID`, `VETO_SESSION_ID`, `VETO_USER_ID` and `VETO_ROLE`

Raw API keys are never written to cache files. Decisions from your local rules aren't cached, so a changed rule applies to the next command.

## Approval flow

When cloud returns `require_approval`, the runtime polls `GET /v1/approvals/:id` until a terminal state.

- approved → executes
- denied / expired / timeout → exits non-zero with a compact stderr reason
- non-retriable approval HTTP errors such as `403` / `404` fail fast
- only network errors, `429`, and `5xx` are retried

## Auditing

Every guarded decision appends a JSONL event to the local spool. Deterministic local decisions can be forwarded asynchronously to cloud without blocking execution.
