# veto-sdk

Veto checks every tool call your AI agent makes against rules you write. A call that breaks a rule never runs, and you see which rule stopped it.

This is the package for TypeScript and JavaScript. It runs in your own code. You need no account, and nothing is sent to us. For Python, there's [`veto` on PyPI](https://pypi.org/project/veto/).

## Install

```bash
npm install veto-sdk
npx --package veto-cli@latest veto init
```

The second command makes a `veto/` folder with your settings and a few starter rules.

## One rule at work

An agent may refund a customer, but never more than $200. You write that down once:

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

Then you put your tools behind it:

```js
// agent.mjs
import { protect } from "veto-sdk";

const tools = [
  {
    name: "issue_refund",
    description: "Refund a customer",
    handler: async ({ amount }) => `refunded $${amount}`,
  },
];

const [refund] = await protect(tools);

console.log(await refund.handler({ amount: 42 }));

try {
  await refund.handler({ amount: 280 });
} catch (error) {
  console.log(error.message);
}
```

```text
refunded $42
Tool call denied: issue_refund - Matched rule: Refunds over $200 are stopped
```

The $280 refund never ran. Give the reason to your agent, so it can explain it or try something else.

A rule can also [ask a person first](https://docs.veto.so/docs/rules/yaml-format#human-approval-require_approval), [limit how often a tool runs](https://docs.veto.so/docs/rules/yaml-format#rate-limits), or [hide private details in what a tool returns](https://docs.veto.so/docs/guides/output-validation).

## What to know

- **`protect()` takes the tools you already have.** Each needs a name and a function called `execute`, `handler`, `run`, `call` or `func`. You get the same tools back, with your rules in front of them.
- **If Veto can't read a rule, it refuses every call** and names the file. To watch your rules first without stopping anything, use [shadow mode](https://docs.veto.so/docs/guides/shadow-mode).
- **Without a `veto/` folder, it picks rules by the names of your tools** and prints which ones. A tool called `query_database` gets rules for databases, for example. [Policy packs](https://docs.veto.so/docs/rules/policy-packs) lists them.

## Check a call yourself

When something else runs the tool, ask Veto first. `guard()` only answers. It never runs the tool:

```js
import { Veto } from "veto-sdk";

const veto = await Veto.init();
const check = await veto.guard("issue_refund", { amount: 280 });

console.log(check.decision, check.reason);
// deny Matched rule: Refunds over $200 are stopped
```

## Read more

- **With your framework:** [OpenAI Agents](https://docs.veto.so/docs/integrations/openai-agents), [OpenAI](https://docs.veto.so/docs/integrations/openai-sdk), [Anthropic](https://docs.veto.so/docs/integrations/anthropic-sdk), [Google Gemini](https://docs.veto.so/docs/integrations/google-gemini), [Vercel AI SDK](https://docs.veto.so/docs/integrations/vercel-ai), [LangChain](https://docs.veto.so/docs/integrations/langchain), [LangGraph](https://docs.veto.so/docs/integrations/langgraph), [MCP](https://docs.veto.so/docs/integrations/mcp), [Browser Use](https://docs.veto.so/docs/integrations/browser-use), [OpenClaw](https://docs.veto.so/docs/integrations/openclaw), [Playwright](https://docs.veto.so/docs/integrations/playwright) and [Mastra](https://docs.veto.so/docs/integrations/other-frameworks)
- **Reference:** [the rule format](https://docs.veto.so/docs/rules/yaml-format), [everything this package exports](https://docs.veto.so/docs/sdk/typescript) and [the `veto` command](https://docs.veto.so/docs/sdk/cli)
- **In a browser extension:** [`veto-sdk/browser`](https://docs.veto.so/docs/guides/browser-agents)

## If you use an API key

The hosted version of Veto closes on March 1, 2027. After that, every call that's checked with a key is refused. [Here's what to do before then](https://docs.veto.so/docs/getting-started/hosted).

## License

[Apache 2.0](https://github.com/PlawIO/veto/blob/master/LICENSE). Veto is made by [Plaw](https://plaw.io).
