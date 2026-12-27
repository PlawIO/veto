# Headless Command Recipes

Use these commands for non-interactive agent workflows.

## Create Policy (Deterministic First)

```bash
npx -y --package veto-cli@latest veto policy generate \
  --tool <tool_name> \
  --prompt '<policy_intent>' \
  --mode-hint deterministic \
  --save ./veto/rules/<tool_name>-<intent>.generated.yaml \
  --json
```

Keep the single quotes, or the shell turns `$500` into `00`. Without a configured generation endpoint, Veto reads the sentence itself and no data leaves the machine. When it doesn't understand every word, it saves nothing, exits with code 1 and says which part. Add `--no-template-fallback` for endpoint-only strict mode.

## Create Policy (LLM-Assisted)

```bash
npx -y --package veto-cli@latest veto policy generate \
  --tool <tool_name> \
  --prompt '<policy_intent>' \
  --mode-hint llm \
  --no-template-fallback \
  --save ./veto/rules/<tool_name>-<intent>.generated.yaml \
  --json
```

## Apply Policy Locally

```bash
npx -y --package veto-cli@latest veto policy apply \
  --file ./veto/rules/<tool_name>-<intent>.generated.yaml \
  --target local \
  --json
```

## Apply Policy To Cloud Drafts

```bash
npx -y --package veto-cli@latest veto policy apply \
  --file ./veto/rules/<tool_name>-<intent>.generated.yaml \
  --target cloud \
  --json
```

## Validate a Tool Call

```bash
npx -y --package veto-cli@latest veto guard check \
  --tool <tool_name> \
  --args '{"key":"value"}' \
  --mode local \
  --json
```

## Validate With stdin JSON

```bash
echo '{"key":"value"}' | npx -y --package veto-cli@latest veto guard check \
  --tool <tool_name> \
  --mode local \
  --json
```

## Cloud Session Setup

```bash
npx -y --package veto-cli@latest veto cloud login
npx -y --package veto-cli@latest veto cloud whoami
```

## Diagnostics

```bash
npx -y --package veto-cli@latest veto doctor --json
```

## Non-Destructive Policy Rule

- Allowed: `policy generate`, `policy apply`, `guard check`.
- Not allowed: deleting or editing existing policy files, or invoking policy delete/update APIs.
