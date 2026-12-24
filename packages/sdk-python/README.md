# veto

[![PyPI](https://img.shields.io/pypi/v/veto?color=000000)](https://pypi.org/project/veto)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](../../LICENSE)

Python policy runtime for AI agent tool calls. Veto wraps your tools, evaluates deterministic policy before each handler runs, and preserves the original tool interface.

## Install

```bash
pip install veto
```

This covers rule files, built-in policy packs, the `veto` command, Veto Cloud
and the proxy. Extras add a model provider's package:

```bash
pip install veto[openai]
pip install veto[anthropic]
pip install veto[gemini]
pip install veto[all]
```

## Quick start

```python
from veto import protect

safe = await protect(tools)
agent = create_agent(tools=safe)
```

`protect(tools)` is the high-level entrypoint. It loads
`./veto/veto.config.yaml` and `./veto/rules/*.yaml` when present. Without local
policy or explicit options, it enforces the built-in packs that fit your tools'
names, such as `@veto/financial` for `transfer_funds`. When none fits, it uses
`@veto/safe-defaults` in observe mode: suspicious destructive shell, file,
database, or money-movement network patterns are warned/logged, not blocked.

## TypeScript parity

```ts
import { protect } from "veto-sdk";

const safeTools = await protect(tools);
const agent = createAgent({ tools: safeTools });
```

## Local policy

For an inline policy:

```python
from veto import Veto

veto = Veto.local(
    bundle={
        "rules": [{
            "id": "limit-transfers",
            "name": "Limit large transfers",
            "enabled": True,
            "severity": "high",
            "action": "block",
            "tools": ["transfer_funds"],
            "conditions": [{
                "field": "arguments.amount",
                "operator": "greater_than",
                "value": 1000,
            }],
        }]
    },
    receipts=".veto/receipts.ndjson",
)

decision = await veto.validate("transfer_funds", {"amount": 5000})
```

For YAML policy files:

```bash
veto init
```

```yaml
# veto/rules/transfers.yaml
version: "1.0"
rules:
  - id: limit-transfers
    name: Limit large transfers
    enabled: true
    severity: high
    action: block
    tools: [transfer_funds]
    conditions:
      - field: arguments.amount
        operator: greater_than
        value: 1000
```

Actions are `block`, `allow`, `warn`, `log`, and `require_approval`.

### If Veto can't use your rules

In strict mode, the default, Veto refuses every call when a rule file is
missing, can't be read or has a mistake in it. The refusal and the startup log
name the file and say what to fix, and `veto.rules_load_error` holds the same
text. In `log` and `shadow` mode your tools keep running and the startup log
shows the problem.

The same happens when `veto.config.yaml` has a setting that looks like rules but
isn't read there, such as `packs`, or a list under `rules`. With Veto Cloud, a
rule file that can't be used only gives a warning, because the server decides
which calls run. A file with `output_rules` is the exception: those run on your
machine.

The Python SDK doesn't apply `budget` and `costs`, neither from
`veto.config.yaml` nor from `protect()`, and warns about them at startup. To stop
a large payment, write a rule that limits the amount.

A project without rules needs a rule file too. This one is enough:

```yaml
# veto/rules/none.yaml
version: "1.0"
rules: []
```

## API

### `protect(tools, **kwargs)`

```python
from veto import protect

safe = await protect(tools)
```

Explicit policy source example:

```python
safe = await protect(
    tools,
    rules=[
        {
            "id": "no-prod-deploy",
            "name": "Block direct production deploys",
            "enabled": True,
            "severity": "critical",
            "action": "block",
            "tools": ["deploy"],
            "conditions": [
                {"field": "arguments.environment", "operator": "equals", "value": "production"}
            ],
        }
    ],
    mode="strict",
)
```

TypeScript equivalent:

```ts
const safeTools = await protect(tools, {
  rules: [
    {
      id: "no-prod-deploy",
      name: "Block direct production deploys",
      enabled: true,
      severity: "critical",
      action: "block",
      tools: ["deploy"],
      conditions: [
        {
          field: "arguments.environment",
          operator: "equals",
          value: "production",
        },
      ],
    },
  ],
  mode: "strict",
});
```

Pass `validators=[...]` to check calls with your own functions as well. In strict
mode `protect()` raises `TypeError` for an option it doesn't know, so a typo
can't switch your rules off.

### Advanced: `Veto.init()` + `.wrap()`

`Veto.init()` remains supported for advanced/internal-facing integrations that need a reusable instance, direct `guard()` calls, event hooks, audit export, or explicit self-host/cloud configuration.

```python
from veto import Veto, VetoOptions

veto = await Veto.init(VetoOptions(config_dir="./veto", mode="strict"))
safe = veto.wrap(tools)
result = await veto.guard("transfer_funds", {"amount": 1500})
```

`guard()` takes the tool's name as text and its arguments as a dict. Model
providers often send arguments as JSON text, so parse them first. In strict mode
Veto refuses a call it can't check and says what to pass.

A `requires` rule doesn't count a call that `guard()` sent for approval. Once
someone approved it and your program ran the tool, record that with
`veto.log_tool_execution("transfer_funds", {"amount": 1500})`.

TypeScript equivalent:

```ts
import { Veto } from "veto-sdk";

const veto = await Veto.init({ configDir: "./veto", mode: "strict" });
const safeTools = veto.wrap(tools);
const result = await veto.guard("transfer_funds", { amount: 1500 });
```

### Decision history

```python
stats = veto.get_history_stats()
json_audit = veto.export_decisions("json")
csv_audit = veto.export_decisions("csv")
```

TypeScript equivalent:

```ts
const stats = veto.getHistoryStats();
const jsonAudit = veto.exportDecisions("json");
const csvAudit = veto.exportDecisions("csv");
```

Decision export is local to your process unless you explicitly configure a remote endpoint.

## Policy packs

Built-in packs match the TypeScript SDK: `@veto/safe-defaults`, `@veto/coding-agent`, `@veto/crypto-trading`, `@veto/financial`, `@veto/browser-automation`, `@veto/data-access`, `@veto/communication`, `@veto/deployment`, `@veto/economic-agent`, `@veto/soc2-lite`, `@veto/hipaa-lite`, and `@veto/eu-ai-act-starter`.

## MCP and pipeline-backed rules

Python now exposes the same MCP adapter and feed-backed rule helpers as TypeScript:

```python
import time

from veto import InMemoryFeedProvider, FeedSnapshot, Veto

feed = InMemoryFeedProvider()
feed.put("gambling-sites", FeedSnapshot(data=["casino.example"], refreshed_at_ms=time.time() * 1000))

veto = Veto.from_rules(
    rules=[{
        "id": "block-feed-url",
        "name": "Block feed URLs",
        "action": "block",
        "tools": ["browser_go_to_url"],
        "conditions": [{
            "field": "arguments.url",
            "operator": "in",
            "value": {
                "kind": "feed",
                "feed_id": "gambling-sites",
                "version": "latest",
                "max_staleness_sec": 3600,
                "fallback": "fail_closed",
            },
        }],
    }],
    feed_provider=feed,
)
```

`fallback` decides what happens when the list is missing or older than
`max_staleness_sec`: `fail_closed` applies the rule to every call, and
`fail_open` skips it.

TypeScript equivalent:

```ts
import { evaluateRulesLocally } from "veto-sdk";
import { InMemoryFeedProvider } from "veto-sdk/rules";

const feed = new InMemoryFeedProvider();
feed.put("gambling-sites", {
  data: ["casino.example"],
  refreshed_at_ms: Date.now(),
});

const result = evaluateRulesLocally(
  [
    {
      id: "block-feed-url",
      name: "Block feed URLs",
      enabled: true,
      severity: "high",
      action: "block",
      tools: ["browser_go_to_url"],
      conditions: [
        {
          field: "arguments.url",
          operator: "in",
          value: {
            kind: "feed",
            feed_id: "gambling-sites",
            version: "latest",
            max_staleness_sec: 3600,
            fallback: "fail_closed",
          },
        },
      ],
    },
  ],
  "browser_go_to_url",
  { arguments: { url: "casino.example" } },
  { feedProvider: feed }
);
```

## Economic, model, and extractor parity

Python also exposes the TypeScript SDK's economic authorization helpers, kernel/custom validation modes, and deterministic content extractor:

```python
from veto import Veto, extract_entities, create_x402_connector

entities = extract_entities("Salary: $150,000. Card: 4111 1111 1111 1111")
assert entities.has_sensitive_pii

veto = Veto.from_rules(
    rules=[],
    economic_policy={
        "budgets": [{"scope": "session", "limit": 50, "currency": "USD", "window": "session"}],
        "cost_extraction": {"default": "arguments.cost"},
    },
)
decision = await veto.guard("paid_tool", {"cost": 60})
assert decision.economic_denial.reason == "budget_exceeded"
```

TypeScript equivalent:

```ts
import { Veto, extractEntities } from "veto-sdk";

const entities = extractEntities("Salary: $150,000. Card: 4111 1111 1111 1111");
console.assert(entities.has_sensitive_pii);

const veto = Veto.fromRules({
  rules: [],
  economic: {
    budgets: [
      { scope: "session", limit: 50, currency: "USD", window: "session" },
    ],
    cost_extraction: { default: "arguments.cost" },
  },
});
const decision = await veto.guard("paid_tool", { cost: 60 });
console.assert(decision.economicDenial?.reason === "budget_exceeded");
```

## Self-host / BYOC boundary

The SDK can point at a self-hosted PDP with `endpoint`, but customer-plane data stays in the customer environment unless you explicitly configure outbound integrations. Customer policy, decision rows, tool args, agent IDs, user IDs, Slack content, prompts, environment variables, and secrets do not cross to Plaw.

## License

Apache-2.0
