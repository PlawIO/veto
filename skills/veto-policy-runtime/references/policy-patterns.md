# Policy Patterns

Use deterministic policies by default when constraints are structurally expressible.

## Block High-Risk Amounts

Prompt:

`do not approve invoices above $50`

Expected action:

- `block`
- Tool: `approve_invoice`
- Condition: `arguments.amount > 50`

## Require Approval Above Threshold

Prompt:

`require approval for transfer_funds above $1000`

Expected action:

- `require_approval`
- Tool: `transfer_funds`
- Condition: `arguments.amount > 1000`

## Domain Allowlist

Without a model, `policy generate` doesn't write this one. Write the YAML yourself:

```yaml
version: "1.0"
name: outbound-email
rules:
  - id: outbound-email-known-domains
    name: Email only company.com and partner.org
    enabled: true
    severity: high
    action: block
    tools: [outbound_email]
    condition_groups:
      # Anything but one address at an allowed domain.
      - - field: arguments.to
          operator: matches
          value: '^(?![^@\s,;<>]+@(company\.com|partner\.org)$)'
      # A list of addresses, which the pattern above can't check.
      - - field: arguments.to
          operator: not_contains
          value: "@"
      - - field: arguments.to
          operator: length_greater_than
          value: 1
```

Check the argument's name and shape first. A rule on `arguments.to` never matches a tool that calls it `recipient`, and this one doesn't stop an object such as `{ "address": "x@evil.example" }`.

## Time Window Restriction

Without a model, `policy generate` doesn't write this one either. With an endpoint, the prompt can be:

`deny deployment actions outside business hours`

Expected deterministic strategy:

- `block`
- Tool: deployment tool names
- Time-based condition using `within_hours` / `outside_hours`

## Escalation vs Blocking

- Use `block` when action must never proceed automatically.
- Use `require_approval` when action can proceed with human sign-off.
- Use `warn` or `log` for rollout and observation phases.

## Mode Selection

- Choose `deterministic` for thresholds, enums, range checks, and structured conditions.
- Choose `llm` only for semantic checks not safely captured by deterministic rules.
