# Veto

Veto checks every tool call your AI agent makes against rules you write. A call that breaks a rule never runs, and you see which rule stopped it.

It works in TypeScript and Python, inside your own code. You need no account, and nothing is sent to us.

[![veto-sdk on npm](https://img.shields.io/npm/v/veto-sdk?label=npm&color=000000)](https://www.npmjs.com/package/veto-sdk)
[![veto on PyPI](https://img.shields.io/pypi/v/veto?label=pypi&color=000000)](https://pypi.org/project/veto/)
[![License](https://img.shields.io/badge/license-Apache%202.0-000000)](LICENSE)

**[Quick start](https://docs.veto.so/docs/getting-started/quick-start)** · [Rule format](https://docs.veto.so/docs/rules/yaml-format) · [TypeScript](https://docs.veto.so/docs/sdk/typescript) · [Python](https://docs.veto.so/docs/sdk/python) · [Command line](https://docs.veto.so/docs/sdk/cli)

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

Then you put your rules in front of your tools.

### TypeScript

```bash
npm install veto-sdk
npx --package veto-cli@latest veto init
```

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

### Python

```bash
pip install veto
veto init
```

```python
# agent.py
import asyncio

from veto import ToolCallDeniedError, protect


async def issue_refund(amount: float) -> str:
    """Refund a customer."""
    return f"refunded ${amount}"


async def main():
    [refund] = await protect([issue_refund])

    print(await refund(amount=42))

    try:
        await refund(amount=280)
    except ToolCallDeniedError as error:
        print(error)


asyncio.run(main())
```

### What happens

```text
refunded $42
Tool call denied: issue_refund - Matched rule: Refunds over $200 are stopped
```

The $280 refund never ran. If Veto can't read a rule, it refuses every call and names the file.

## What a rule can do

- **Stop a call** that goes past a limit you set, such as an amount, a file path or a [time of day](https://docs.veto.so/docs/rules/time-conditions).
- **Ask a person first.** In TypeScript, the tool [waits for a yes or a no](https://docs.veto.so/docs/rules/yaml-format#human-approval-require_approval). In Python, you ask them yourself.
- **Check what comes back** and [take out what your agent shouldn't see](https://docs.veto.so/docs/guides/output-validation).
- **Only watch.** In [shadow mode](https://docs.veto.so/docs/guides/shadow-mode), calls run as usual and you see what your rules would have stopped.

## Use it with your framework

Veto takes the tools you already have. The docs show it with [OpenAI Agents](https://docs.veto.so/docs/integrations/openai-agents), [OpenAI](https://docs.veto.so/docs/integrations/openai-sdk), [Anthropic](https://docs.veto.so/docs/integrations/anthropic-sdk), [Google Gemini](https://docs.veto.so/docs/integrations/google-gemini), [Vercel AI SDK](https://docs.veto.so/docs/integrations/vercel-ai), [LangChain](https://docs.veto.so/docs/integrations/langchain), [LangGraph](https://docs.veto.so/docs/integrations/langgraph), [MCP](https://docs.veto.so/docs/integrations/mcp), [Browser Use](https://docs.veto.so/docs/integrations/browser-use), [OpenClaw](https://docs.veto.so/docs/integrations/openclaw), [CrewAI](https://docs.veto.so/docs/integrations/crewai), [PydanticAI](https://docs.veto.so/docs/integrations/pydanticai), [Playwright](https://docs.veto.so/docs/integrations/playwright) and [ten more](https://docs.veto.so/docs/integrations/other-frameworks). It can also check what [Claude Code](https://docs.veto.so/docs/sdk/cli#claude-code) does in your project.

## Packages

| Package                                       | What it's for                                                         |
| --------------------------------------------- | --------------------------------------------------------------------- |
| [`veto-sdk`](packages/sdk)                    | Your rules in front of your tools, in TypeScript or JavaScript        |
| [`veto`](packages/sdk-python) on PyPI         | The same in Python                                                    |
| [`veto-cli`](packages/cli)                    | The `veto` command: try a call, test your rules, compare two versions |
| [`create-veto-app`](packages/create-veto-app) | Starts a new TypeScript app with Veto in it                           |
| [`veto-bash`](packages/bash)                  | Checks shell commands before `bash` runs them, on Linux               |

The npm package called `veto` isn't ours. On npm, install `veto-sdk` or `veto-cli`.

Veto adds less than a millisecond to a call, even with 100 rules. [Benchmarks](BENCHMARKS.md) shows how we measured that.

## Help

- **A bug, an idea or a question:** [open an issue](https://github.com/PlawIO/veto/issues/new/choose).
- **A way past a rule:** write to [security@plaw.io](mailto:security@plaw.io) or [report it privately](https://github.com/PlawIO/veto/security/advisories/new). We reply within two business days. See [SECURITY.md](SECURITY.md).
- **A change you'd like to make:** start with [CONTRIBUTING.md](CONTRIBUTING.md).
- **You use Veto with an API key:** the hosted version closes on March 1, 2027. [Here's what to do before then](https://docs.veto.so/docs/getting-started/hosted).

## Thanks

<a href="https://neon.com"><img src=".github/assets/neon-logo.svg" alt="Neon" height="48"></a>

[Neon](https://neon.com) supports Veto through the Neon Open Source Program. [One of the examples](examples/neon-postgres) keeps a record of each decision in a Neon database.

## License

[Apache 2.0](LICENSE). Veto is made by [Plaw](https://plaw.io). We break into apps, with permission.
