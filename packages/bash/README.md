# veto-bash

Checks shell commands against your [Veto](https://github.com/PlawIO/veto) rules before `bash` runs them. A command that breaks a rule doesn't run.

It works on Linux with an x86-64 processor. There's no build for macOS, Windows or ARM. It runs on your own machine, and you need no account.

## Install

```bash
npm install --global veto-bash
```

If your project has no `veto/` folder yet, make one with `npx --package veto-cli@latest veto init`.

## Write a rule

```yaml
# veto/rules/shell.yaml
version: "1.0"
rules:
  - id: no-recursive-deletes
    name: No recursive deletes
    enabled: true
    severity: high
    action: block
    tools: [bash]
    conditions:
      - field: arguments.command
        operator: matches
        value: '\brm\s+-[a-z]*r'
```

## Put it in front of bash

```bash
mkdir -p ~/.veto/bin
ln -sf "$(veto-bash native-path)" ~/.veto/bin/bash
export PATH="$HOME/.veto/bin:$PATH"
```

A program you start from this terminal now gets the check whenever it runs `bash`:

```bash
bash -c 'rm -r build'
```

```text
[veto-bash] No recursive deletes
```

The command exits with 1, and nothing was deleted.

## Give it to an agent as a tool

An agent that uses MCP can run its commands through `veto-bash`. Turn off the agent's own shell, and add this to its MCP settings:

```json
{
  "mcpServers": {
    "veto-bash": {
      "command": "veto-bash",
      "args": ["mcp", "serve"]
    }
  }
}
```

The agent gets one tool, `bash_exec`. Start the server in the folder with your rules, because the agent picks the folder for each command. Your rules then apply in every folder. Without rules where it starts, only the ones in the folder the agent picks count.

## What it checks

- **It checks** a command after `-c`, the text of a script file, and commands piped into `bash`.
- **It doesn't check** what you type into an open shell, or a program that starts `/bin/bash` or `sh` directly.
- **A rule reads the command as text.** The same thing can be written another way, so treat it as a guard against mistakes, not against someone who wants to get past it.
- **If it can't read your rules, it refuses every command** and says which file to fix.
- **`require_approval` refuses the command** and says so. It has no way to ask someone.

Your rules can use `block`, `allow` and `require_approval`, with the operators `equals`, `not_equals`, `contains`, `not_contains`, `starts_with`, `ends_with`, `matches`, `in` and `not_in`. It can't use `extends`, so copy a pack's rules into your file. It ignores rules for results.

## If you use an API key

The hosted version of Veto closes on March 1, 2027. After that, every call that's checked with a key is refused. [Here's what to do before then](https://docs.veto.so/docs/getting-started/hosted).

## License

[Apache 2.0](https://github.com/PlawIO/veto/blob/master/LICENSE). Veto is made by [Plaw](https://plaw.io).
