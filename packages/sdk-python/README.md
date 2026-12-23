# veto

[![PyPI](https://img.shields.io/pypi/v/veto?color=000000)](https://pypi.org/project/veto)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](../../LICENSE)

Python policy runtime for AI agent tool calls. Veto wraps your tools, evaluates deterministic policy before each handler runs, and preserves the original tool interface.

## Install

```bash
pip install veto
```

With provider extras:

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

`protect(tools)` is the public entrypoint. It loads `./veto/veto.config.yaml` and `./veto/rules/*.yaml` when present; the config says [where calls are checked](#where-calls-are-checked). Without local policy or explicit options, it uses the built-in `@veto/safe-defaults` pack in observe mode: suspicious destructive shell, file, database, or money-movement network patterns are warned/logged, not blocked.

## TypeScript parity

```ts
import { protect } from "veto-sdk";

const safeTools = await protect(tools);
const agent = createAgent({ tools: safeTools });
```

## Local policy

`veto/veto.config.yaml`:

```yaml
version: "1.0"
mode: strict
validation:
  mode: local
```

`veto/rules/transfers.yaml`:

```yaml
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

## Where calls are checked

With `validation.mode: local`, calls are checked on your machine, even if an API key is set.

Calls are checked by a server only if you choose one:

- **Veto Cloud:** set `VETO_API_KEY`, pass `api_key`, or use `validation.mode: cloud`. Calls go to `https://api.veto.so`.
- **Your own server:** set `VETO_API_URL`, pass `base_url` in `VetoOptions` or `endpoint` to `protect()`, or set `cloud.baseUrl` in the config.

`Veto.init()`, and `protect()` when it loads a `veto/` folder, need one of these settings. Without one, strict mode refuses every call and the error says how to choose. The same happens if the config can't be read.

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

### Advanced: `Veto.init()` + `.wrap()`

`Veto.init()` remains supported for advanced/internal-facing integrations that need a reusable instance, direct `guard()` calls, event hooks, audit export, or explicit self-host/cloud configuration.

```python
from veto import Veto, VetoOptions

veto = await Veto.init(VetoOptions(config_dir="./veto", mode="strict"))
safe = veto.wrap(tools)
result = await veto.guard("transfer_funds", {"amount": 1500})
```

### Decision history

```python
stats = veto.get_history_stats()
json_audit = veto.export_decisions("json")
csv_audit = veto.export_decisions("csv")
```

Decision export is local to your process unless you explicitly configure a remote endpoint.

## Policy packs

Built-in packs include `@veto/safe-defaults`, `@veto/coding-agent`, `@veto/financial`, `@veto/browser-automation`, `@veto/data-access`, `@veto/communication`, and `@veto/deployment`.

## Self-host / BYOC boundary

The SDK can point at a self-hosted PDP with `endpoint`, but customer-plane data stays in the customer environment unless you explicitly configure outbound integrations. Customer policy, decision rows, tool args, agent IDs, user IDs, Slack content, prompts, environment variables, and secrets do not cross to Plaw.

## License

Apache-2.0
