# veto-cli

The `veto` command. With it you write rules for your AI agent's tool calls, try a call against them, and test them before they go live.

[Veto](https://github.com/PlawIO/veto) checks every tool call your agent makes against those rules. A call that breaks one never runs. Everything here runs on your own machine. You need no account.

## Install

```bash
npm install --global veto-cli
```

It needs Node.js 20 or later. To run a command without installing it, write `npx --package veto-cli@latest` in front. Keep `--package`, because the package and its command have different names:

```bash
npx --package veto-cli@latest veto init
```

## Make a folder for your rules

```bash
veto init
```

This writes your settings to `veto/veto.config.yaml` and four starter rules to `veto/rules/defaults.yaml`. `veto init --pack coding-agent` starts from [rules for one kind of agent](https://docs.veto.so/docs/rules/policy-packs) instead.

The examples below use one rule, which stops refunds over $200:

```yaml
# veto/rules/refunds.yaml
version: "1.0"
rules:
  - id: refund-limit
    name: Refunds over $200 are stopped
    enabled: true
    severity: high
    action: block
    tools: [issue_refund]
    conditions:
      - field: arguments.amount
        operator: greater_than
        value: 200
```

## Try one call

```bash
veto validate --tool issue_refund --args '{"amount": 280}'
```

```json
{
  "mode": "local",
  "toolName": "issue_refund",
  "decision": "deny",
  "reason": "Matched rule: Refunds over $200 are stopped",
  "ruleId": "refund-limit",
  "severity": "high"
}
```

Nothing runs, you only see what Veto would decide.

## Test your rules

Write down what each rule should do:

```yaml
# veto/tests/refunds.yaml
suite: Refunds
tests:
  - id: small-refund-runs
    description: A $42 refund runs
    tool: issue_refund
    arguments: { amount: 42 }
    expect: { decision: allow }
  - id: large-refund-is-stopped
    description: A $280 refund is stopped
    tool: issue_refund
    arguments: { amount: 280 }
    expect: { decision: deny, rule_id: refund-limit }
```

```bash
veto test
```

It exits with 1 when a test fails, so you can run it before you merge a change to your rules.

## Write a rule from a sentence

```bash
veto policy generate --tool issue_refund --prompt 'ask me about refunds over $100'
```

Keep the single quotes. In double quotes, your terminal reads `$1` as a variable and drops it.

The rule is saved in `veto/rules/` and applies at once. If there's a word Veto doesn't understand, it saves nothing and names it.

## Check what Claude Code does

```bash
veto install claude-code
```

Run it in your project. From then on, Claude Code asks Veto before each tool it uses. The rules have to use Claude Code's names for its tools, such as `Bash` and `Edit`. [The docs](https://docs.veto.so/docs/sdk/cli#claude-code) have two to start with.

## Read more

[The command line page](https://docs.veto.so/docs/sdk/cli) also shows how to compare two versions of your rules, write rules from past calls, find tools without a rule, and put Veto in front of an app you can't change. `veto help` lists every command and option.

To check calls in your own code, use [`veto-sdk`](https://www.npmjs.com/package/veto-sdk) or the [Python package](https://pypi.org/project/veto/).

## If you use an API key

The hosted version of Veto closes on March 1, 2027. After that, every call that's checked with a key is refused. [Here's what to do before then](https://docs.veto.so/docs/getting-started/hosted).

## License

[Apache 2.0](https://github.com/PlawIO/veto/blob/master/LICENSE). Veto is made by [Plaw](https://plaw.io).
