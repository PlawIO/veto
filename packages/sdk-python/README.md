# veto

Veto checks every tool call your AI agent makes against rules you write. A call that breaks a rule never runs, and you see which rule stopped it.

This is the package for Python. It runs in your own code. You need no account, and nothing is sent to us. For TypeScript, there's [`veto-sdk` on npm](https://www.npmjs.com/package/veto-sdk).

## Install

```bash
pip install veto
veto init
```

You need Python 3.10 or later. The second command makes a `veto/` folder with your settings and a few starter rules.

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

```text
refunded $42
Tool call denied: issue_refund - Matched rule: Refunds over $200 are stopped
```

The $280 refund never ran. Give the reason to your agent, so it can explain it or try something else.

A rule can also [hide private details in what a tool returns](https://docs.veto.so/docs/guides/output-validation), before your agent sees it.

## What to know

- **`protect()` takes the tools you already have:** functions, objects with a `name` and a function called `handler`, `func`, `run`, `execute` or `call`, and tools made with AutoGen, CrewAI, LangChain or PydanticAI. You use what you get back the same way.
- **If Veto can't read a rule, it refuses every call** and names the file. To watch your rules first without stopping anything, use [shadow mode](https://docs.veto.so/docs/guides/shadow-mode).
- **Without a `veto/` folder, it picks rules by the names of your tools** and prints which ones. A tool called `query_database` gets rules for databases, for example. [Policy packs](https://docs.veto.so/docs/rules/policy-packs) lists them.

## Check a call yourself

When something else runs the tool, ask Veto first. `guard()` only answers. It never runs the tool:

```python
import asyncio

from veto import Veto


async def main():
    veto = await Veto.init()
    check = await veto.guard("issue_refund", {"amount": 280})

    print(check.decision, check.reason)
    # deny Matched rule: Refunds over $200 are stopped


asyncio.run(main())
```

## What Python doesn't do yet

| Setting                                                                                           | In TypeScript                               | In Python                                               |
| ------------------------------------------------------------------------------------------------- | ------------------------------------------- | ------------------------------------------------------- |
| [`require_approval`](https://docs.veto.so/docs/rules/yaml-format#human-approval-require_approval) | The tool waits while Veto asks someone      | The call is refused. Use `guard()` and ask yourself     |
| [`rate_limits`](https://docs.veto.so/docs/rules/yaml-format#rate-limits)                          | Allows so many calls in a minute or an hour | The rule file can't be loaded, so every call is refused |
| [`budget` and `costs`](https://docs.veto.so/docs/rules/budget-constraints)                        | Keep a running total                        | No effect                                               |

## Read more

- **With your framework:** [CrewAI](https://docs.veto.so/docs/integrations/crewai), [PydanticAI](https://docs.veto.so/docs/integrations/pydanticai), [LangChain](https://docs.veto.so/docs/integrations/langchain#python), [LangGraph](https://docs.veto.so/docs/integrations/langgraph#python), [OpenAI Agents](https://docs.veto.so/docs/integrations/openai-agents#python), [Browser Use](https://docs.veto.so/docs/integrations/browser-use#python), [AutoGen, DSPy, Haystack and more](https://docs.veto.so/docs/integrations/other-frameworks)
- **Reference:** [the rule format](https://docs.veto.so/docs/rules/yaml-format) and [this package](https://docs.veto.so/docs/sdk/python)

## If you use an API key

The hosted version of Veto closes on March 1, 2027. After that, every call that's checked with a key is refused. [Here's what to do before then](https://docs.veto.so/docs/getting-started/hosted).

## License

[Apache 2.0](https://github.com/PlawIO/veto/blob/master/LICENSE). Veto is made by [Plaw](https://plaw.io).
