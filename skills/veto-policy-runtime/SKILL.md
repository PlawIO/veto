---
name: veto-policy-runtime
description: >
  Put Veto in front of a project's agent tools, and write, try and test its
  rules. Use this when someone asks to limit, block or approve what an AI agent
  may do in their project.
license: Apache-2.0
compatibility: Needs Node.js 20 or later for the veto command. The project can be TypeScript or Python.
---

# Veto

Veto checks every tool call an AI agent makes against rules in the project's `veto/` folder. A call that breaks a rule never runs. Everything runs on this machine, without an account or an API key.

## Rules for you

1. Ask before you change or delete a rule that's already there. Put new rules in a new file under `veto/rules/`.
2. Never loosen a rule to make a call go through. Show the person which rule stopped it.
3. Never run a tool another way after Veto stopped it.
4. Try every new rule with one call it should stop and one it should let through.

## 1. Set it up

For TypeScript:

```bash
npm install veto-sdk
npx -y --package veto-cli@latest veto init
```

For Python:

```bash
pip install veto
veto init
```

If there's a `veto/` folder already, skip `init`.

## 2. Find out what the agent may do

List the tools the project gives its agent. For each one that can spend money, change or delete data, run commands or contact people, ask what it may do and what a person should approve.

## 3. Write the rules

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
  - id: refund-approval
    name: Refunds over $100 need a yes
    enabled: true
    severity: medium
    action: require_approval
    tools: [issue_refund]
    conditions:
      - field: arguments.amount
        operator: greater_than
        value: 100
```

- Use the exact names of the tool and its arguments. A rule on `arguments.to` never matches a tool that calls it `recipient`.
- When several rules match, `block` wins over `require_approval`, and that wins over `allow`.
- All conditions in a rule have to match. For "or", use `condition_groups`.
- `version`, `id`, `name` and `action` are required. A file with a mistake in it makes Veto refuse every call, and the error names the file.

Every operator and field is at https://docs.veto.so/docs/rules/yaml-format

For a simple limit, Veto can also write the rule from a sentence:

```bash
npx -y --package veto-cli@latest veto policy generate --tool issue_refund --prompt 'block refunds over $500' --json
```

Keep the single quotes, or the shell turns `$500` into `00`. If Veto doesn't understand a word, it saves nothing and names it. Write that rule yourself. Don't leave the word out.

## 4. Put the tools behind the rules

TypeScript:

```ts
import { protect } from "veto-sdk";

const safeTools = await protect(tools);
```

Python:

```python
from veto import protect

safe_tools = await protect(tools)
```

Give the agent `safeTools` or `safe_tools`, never the originals. A stopped call fails with `ToolCallDeniedError`. Pass its message on to the agent, so it can explain it or try something else.

In Python, a call that needs approval is refused, and a rule file with `rate_limits` can't be loaded. Check `guard()` first and ask the person yourself.

If something else runs the tools, there's nothing to wrap. Call `veto.guard(name, arguments)` before each one.

## 5. Try it

```bash
npx -y --package veto-cli@latest veto validate --tool issue_refund --args '{"amount": 280}' --json
npx -y --package veto-cli@latest veto validate --tool issue_refund --args '{"amount": 42}' --json
```

Read `decision` in the answer. The command exits with 0 whatever it decides.

Then write down what each rule should do in `veto/tests/`, so a later change can't break it unnoticed:

```yaml
# veto/tests/refunds.yaml
suite: Refunds
tests:
  - id: large-refund-is-stopped
    description: A $280 refund is stopped
    tool: issue_refund
    arguments: { amount: 280 }
    expect: { decision: deny, rule_id: refund-limit }
```

```bash
npx -y --package veto-cli@latest veto test
```

## When you're done, tell the person

- which files you added,
- which tools now have rules, and which don't,
- one call that was stopped and one that went through, with what Veto answered.
