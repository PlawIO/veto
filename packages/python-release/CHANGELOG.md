# @veto/python-release

## 0.11.0

### Minor Changes

- [#273](https://github.com/PlawIO/veto/pull/273) [`4298603`](https://github.com/PlawIO/veto/commit/4298603c07f80f0c6769eb9e4818447b31f6f93a) Thanks [@yazcaleb](https://github.com/yazcaleb)! - The built-in rule sets now hide what they say they hide, and you may notice it without changing anything. When you have no rules of your own, `protect()` picks rule sets by the names of your tools. An agent with a tool called `query_database` gets `@veto/data-access`, so it no longer sees email addresses and social security numbers in results. With `@veto/communication` it no longer sees US phone numbers. Both sets were meant to do this, but a mistake in their patterns meant they hid nothing. To keep emails readable, extend the set in a rule file of your own and repeat the rule `data-access-redact-email` there with its name, its action and `enabled: false`. `@veto/soc2-lite` now also hides keys it knows by their first letters, such as `ghp_`, and a whole private key instead of only its first line. `@veto/hipaa-lite` also hides patient IDs, dates of birth and social security numbers that have a field of their own.

- [#273](https://github.com/PlawIO/veto/pull/273) [`4298603`](https://github.com/PlawIO/veto/commit/4298603c07f80f0c6769eb9e4818447b31f6f93a) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Rules for results now find and hide text wherever it is. In Python, a rule for the whole result only worked when a tool returned plain text. In a dict, a list, a dataclass or a Pydantic model it hid and blocked nothing, and a rule for one field only worked in a dict. In TypeScript, `contains` found nothing when a tool returned a list, and `matches` hid text only when it had the same capital letters as the pattern. In both languages a field's name now counts as the label of its value, so a pattern for `MRN: 00123456` also finds a field `mrn`, and an email address, a phone number or a key used as a field's name is found too. Python checks each field of a Pydantic model, also the ones that `model_dump()` leaves out or masks, because LangChain and the OpenAI Agents SDK show your agent the whole object. A number stays readable unless the rule names its field or the pattern names its label. What your tool returned doesn't change, only the copy your agent gets. Veto holds back a result when it can't read it, or can't hide everything a rule found in it. Before, TypeScript could return one with nothing hidden, such as a raw response from `axios`. In Python, `not_contains` now also matches a result that doesn't have the field, as in TypeScript, and `log` and `shadow` mode only warn about a result that a `block` rule would stop.

- [#273](https://github.com/PlawIO/veto/pull/273) [`4298603`](https://github.com/PlawIO/veto/commit/4298603c07f80f0c6769eb9e4818447b31f6f93a) Thanks [@yazcaleb](https://github.com/yazcaleb)! - `redact_arguments` for webhooks now works in Python. Before, Python ignored it and sent every value as it was. In both languages you can now name an argument at any depth: `number` hides every field with that name, and `card.number` only the one inside `card`. A setting that isn't true, false or a list of names, such as `redact_arguments: card`, now hides every argument and logs a warning. Before, it hid nothing.

### Patch Changes

- [#275](https://github.com/PlawIO/veto/pull/275) [`66de379`](https://github.com/PlawIO/veto/commit/66de379c5a160ec98126a421d6a8f574e5b01530) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Veto no longer offers its hosted version, which closes on March 1, 2027. `veto init` and `create-veto-app` only mention it when you pass `--cloud` or `--api-key`, the starter app has a `.env.example` only then, and error messages no longer suggest a key. A key you already have works until that day, with the same commands and options.

- [#275](https://github.com/PlawIO/veto/pull/275) [`66de379`](https://github.com/PlawIO/veto/commit/66de379c5a160ec98126a421d6a8f574e5b01530) Thanks [@yazcaleb](https://github.com/yazcaleb)! - The package's page says in plain words what it does and what it doesn't.

- [#273](https://github.com/PlawIO/veto/pull/273) [`4298603`](https://github.com/PlawIO/veto/commit/4298603c07f80f0c6769eb9e4818447b31f6f93a) Thanks [@yazcaleb](https://github.com/yazcaleb)! - The email pattern in `OUTPUT_PATTERNS` stays quick on long text. On 100 KB full of dashes it used to take seconds, which a web page could use to freeze your agent. If you copied it into a rule, copy the new one. In Python, the card number pattern now works in a rule. Before, Veto refused it as too slow, and with it every tool call.

## 0.10.1

### Patch Changes

- [#266](https://github.com/PlawIO/veto/pull/266) [`11d097c`](https://github.com/PlawIO/veto/commit/11d097c717f1222a8685dbfce2d4b4d0b6b4203a) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Point the Homepage link on PyPI directly to https://veto.so.

## 0.10.0

### Minor Changes

- The Browser Use helpers check every action, including custom ones, unless you list the ones to check. The Python helper needs `browser-use` 0.7 or later and below 1.0.

- `wrap()`, `protect()` and the framework helpers now check every tool that runs in your program with LangChain, LangGraph, OpenAI Agents, Claude Agent SDK or Google ADK in both languages, with Vercel AI SDK or Mastra in TypeScript, and with CrewAI, Pydantic AI or AutoGen in Python. Before, some of these could run a tool without asking Veto. In strict mode, wrapping a tool that Veto can't check raises an error.

- Rules now check the arguments your tool will get, including changes made by a custom validator, and a call that needs approval no longer runs without one. One case is left: in Python, with the LangChain middleware or tool node, rules see the value your validator sets, but not what the tool's schema then makes of it. In strict mode, a decision from a validator that Veto doesn't know, such as `block` instead of `deny`, refuses the call. Before, the tool ran.

- A rule with a limit, such as `greater_than`, now also checks a number sent as text, such as `"12000"`. When Veto can't read the value as a number, as with `"12,000"`, the rule applies and the reason says so. Before, both got through. This also counts in `log` and `shadow` mode, for budgets in TypeScript, and for number limits set in Veto Cloud.

- In strict mode `guard()` refuses a tool name that isn't text and arguments that aren't an object, such as JSON text, and says what to pass instead.

- In strict mode `veto intercept` now blocks answers it can't check: one over the buffer limit, one cut off before its end, or one whose tool arguments aren't valid JSON. A request with tools for an endpoint it can't check, such as OpenAI's Responses API, gets a 400 that says so. It also reads custom tools and the older `function_call` format.

- When LangChain middleware changes a call after Veto checked it, Veto now checks the call again. That includes a reviewer's edit in LangChain's human-in-the-loop middleware. Before, a reviewer could raise an amount past your limit without Veto noticing, if Veto came first in the list of middleware.

- In LangChain and LangGraph, rules now see the values a tool gets after its schema fills in defaults and converts what the model wrote, and they still see what the model wrote. Before, a rule that blocks `production` missed it when the model left out an argument with that default. When a schema turns `prod` into `env-123`, a rule that allows only some values now has to allow both, and a limit applies to both. In Python, Veto Cloud is asked about both too, so someone may have to approve one call twice, and it counts twice toward a limit there. When the model writes one argument under two names, such as a Pydantic field and its alias, rules see the value the tool gets. Dates, paths, durations and similar values are compared as the model wrote them. In TypeScript, Veto Cloud, your own validators, output rules and the earlier calls in `blocked_by` and `requires` still get only what the model wrote. Veto reads a call with the tool's schema before LangChain does, so a check in the schema that passes only once, such as using up a code, now fails.

- With Veto Cloud, every allowed call now asks the server, and is refused when it's down. 0.15.3 answered later calls to a tool from a copy of its policy, which left out some limits.

- When one rule asks for approval and another blocks the same call, `guard()` now answers `deny` instead of `require_approval`. A `requires` rule no longer counts a call that `guard()` sent for approval, until your program records that it ran with `log_tool_execution()`.

- `pip install veto` brings `aiohttp`, `jsonschema`, `pydantic`, `pyyaml` and `sse-starlette` again, so rule files, built-in packs, Veto Cloud and the proxy work without extras.

- In strict mode `protect()` raises a `TypeError` for an option it doesn't know, such as `rule` instead of `rules`. Before, it ignored the option and the rules in it.

- `protect()` now refuses when you pass an API key that is empty. Before, it let calls through.

- Veto only sends tool calls to a server you chose, with an API key, a server address or `validation.mode: cloud`. Without one, it checks calls on your machine.

- A tool runs only with the arguments Veto checked. If your program changes them while a call waits for approval, Veto refuses the call, because nobody approved what would run. If they change while Veto Cloud or a validator of your own is deciding, Veto checks the call again. Before, a transfer approved for $900 could run as $5,000. `log` and `shadow` mode still run these calls.

- [#252](https://github.com/PlawIO/veto/pull/252) [`3f34e79`](https://github.com/PlawIO/veto/commit/3f34e79473a6ba5eaa436a60d3dd8f81eb8b41f4) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add cloud client helpers for creating and waiting on iOS runtime authorization actions.

- Strict mode now refuses every tool call when Veto can't use your rules, and names the file and what to fix. This covers a missing or empty rules folder, a file that can't be read or has no `version`, a rule with a mistake in it, such as an unknown action or `"*"` as a tool name, and rules or packs written in `veto.config.yaml`, where Veto never read them. Before, Veto skipped the file and let the calls through. If you want no rules, add a file with `version: "1.0"` and `rules: []`. In `log` and `shadow` mode tools keep running and the startup log shows the problem.

### Patch Changes

- `wrap_mcp_tools()` now works with the clients of the `mcp` package. Before, every call it allowed failed with an error.

- `not_equals` and `not_in` apply again when the call leaves out an argument that has no default, and `length_greater_than` counts the addresses in a string such as `"a@example.com, b@example.com"` again instead of its letters. Both work as in 0.15.3. When the argument has a default, the rule now checks that default.

- In a Pydantic AI tool that takes one Pydantic model, a rule can now name the model's fields directly, such as `arguments.amount`. That is how the model writes them, and such a rule used to miss them.

- In a tool with a Pydantic `HttpUrl` parameter, a rule about a web address now matches with or without the slash at the end. Pydantic adds that slash, so a rule that blocks `https://bank.example` used to miss that address.

## 0.9.1

### Patch Changes

- [#253](https://github.com/PlawIO/veto/pull/253) [`5e655d5`](https://github.com/PlawIO/veto/commit/5e655d50fdef19782219f8fbe6fc4258d6f6dadd) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Pin the Python SDK's development linter and make its established rule set explicit so new Ruff defaults do not unexpectedly break contributor checks. Runtime behavior is unchanged.

## 0.9.0

### Minor Changes

- [#245](https://github.com/PlawIO/veto/pull/245) [`575531c`](https://github.com/PlawIO/veto/commit/575531ce046925dab0e2608e8086bf41acf570d8) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Split Python SDK runtime dependencies into optional extras and add dependency-free `Veto.local(...)` enforcement with receipt verification smoke coverage.

### Patch Changes

- [#243](https://github.com/PlawIO/veto/pull/243) [`7fc7d94`](https://github.com/PlawIO/veto/commit/7fc7d94a7d592ffb728c8ea265fb6a723bc88393) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add release provenance metadata and OIDC trusted publishing hardening for npm and PyPI release paths.

## 0.8.0

### Minor Changes

- [#238](https://github.com/PlawIO/veto/pull/238) [`e1b1d9d`](https://github.com/PlawIO/veto/commit/e1b1d9dea04360753c7b00c7bdd242223aeb9dd7) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add universal decision receipt export, verification, and local MCP gateway receipt flows across the SDKs.

## 0.7.0

### Minor Changes

- [#232](https://github.com/PlawIO/veto/pull/232) [`d3630ca`](https://github.com/PlawIO/veto/commit/d3630ca3af337a2b00d386a9f926763e61012601) Thanks [@anirudhp26](https://github.com/anirudhp26)! - Sync the Python SDK with the TypeScript SDK's provider adapters, feed-backed rule helpers, economic authorization, model validation, extractors, CLI, and parity docs.

## 0.6.2

### Patch Changes

- [#208](https://github.com/PlawIO/veto/pull/208) [`1723ee1`](https://github.com/PlawIO/veto/commit/1723ee1b9c1d53af62952ae2d1b705f9ead1ddfe) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Normalize first-party package metadata to Apache-2.0 and update package descriptions toward policy-runtime/tool-call governance wording.

- [#208](https://github.com/PlawIO/veto/pull/208) [`1723ee1`](https://github.com/PlawIO/veto/commit/1723ee1b9c1d53af62952ae2d1b705f9ead1ddfe) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Make `protect(tools)` the protect-first onboarding path and use the built-in `@veto/safe-defaults` observe-mode pack when no local policy or explicit policy source is configured.

## 0.6.1

### Patch Changes

- [#203](https://github.com/PlawIO/veto/pull/203) [`8ac71d8`](https://github.com/PlawIO/veto/commit/8ac71d810707cbd8c34e6fbee67567656340ce5a) Thanks [@anirudhp26](https://github.com/anirudhp26)! - Close two critical fail-open patterns surfaced by the audit.

  - **Python `protect()` no longer silently degrades to allow-all on init failure.** Previously, _any_ exception during `Veto` initialization (malformed YAML, bad rule shape, transient network error) was caught and replaced with an allow-all instance — every tool call passed with no policy enforcement, no warning, no audit trail. `protect()` now re-raises by default. The legacy degrade-to-allow-all behaviour is reachable via the explicit opt-in `protect(safe_fallback=True)`, which prints a loud `WARNING: Veto initialization failed — falling back to ALLOW-ALL` banner to stderr so it can't be missed.
  - **Local rule expression errors now propagate** instead of returning `false`. A `block` rule with a parse or eval error used to silently never match, letting the call through. Both compile and evaluate paths in `Veto.evaluateLocalExpression` now log at `error` level and re-raise; the validation engine's existing fail-closed treatment of validator exceptions turns this into a deny.
  - **`matches` operator on a rejected regex now surfaces a one-time stderr error** in both SDKs. The condition still returns `false` (preserves operator semantics — a non-matching pattern is not a hard error), but a fail-open block rule on a misconfigured pattern is no longer invisible at runtime. Pairs with the load-time scan added in #201; this catches rules added or mutated after init.

  **Behavioural notes:**

  - Existing `protect()` callers that relied on the allow-all degradation as a "soft start" need to either (a) fix their config or (b) add `safe_fallback=True` and accept that every tool call is now permitted.
  - Local rules with a broken expression now produce a deny instead of an allow. For most users this is the safer default; if the previous behaviour is needed, fix the expression.

- [#202](https://github.com/PlawIO/veto/pull/202) [`bbb69ca`](https://github.com/PlawIO/veto/commit/bbb69ca768ec1a8297acb507afba68e6edf9390e) Thanks [@anirudhp26](https://github.com/anirudhp26)! - Cross-SDK regex parity + small cleanups.

  - TS expression-DSL `matches` operator is now case-insensitive by default, matching the Python SDK. Same policy expression now produces the same decision in both SDKs. Opt back into case-sensitive matching with an inline `(?-i)` prefix at the start of the pattern.
  - Removed duplicate `len > MAX_PATTERN_LENGTH` checks in `create_safe_regex` (Python) and `createSafeRegex` (TS) — `is_safe_pattern` / `isSafePattern` already enforces the cap.

  Behaviour change: TS-only policies that depended on case-sensitive `matches` will need `(?-i)` added to the pattern.

- [#200](https://github.com/PlawIO/veto/pull/200) [`b910716`](https://github.com/PlawIO/veto/commit/b910716ba8e66a4e23d9cb82254a645426c07d65) Thanks [@anirudhp26](https://github.com/anirudhp26)! - Harden the decision-stream logger.

  - Sanitize control chars and ANSI escapes in arg values + tool names so a multi-line tool input doesn't break the one-line-per-decision invariant.
  - `\n` / `\t` are visualised as `\n` / `\t`; backslash-escape pass now runs on the original string so visualisation backslashes don't get doubled.
  - Non-finite latency (`NaN`, `±Infinity`) renders as `-` instead of throwing.
  - Honor `NO_COLOR` and `FORCE_COLOR` env-var conventions.
  - Default `HH:MM:SS` field to UTC; `VETO_LOG_LOCALTIME=1` opts back into host time.
  - New `BaseStreamLogger` base class — stream-mode detection is now `instanceof`-strict instead of duck-typed on the `streamDecision` attribute.
  - Validator's `"Tool call blocked by local rule"` warn is now filtered locally by `StreamLogger` instead of suppressed cross-layer in `Veto`. Other loggers (Console, Memory, custom) see the warn unchanged.
  - Compact-mode call portion hard-truncated to 80 chars so long calls can't push the latency column off-screen.
  - Single arg formatter shared between compact + verbose modes.

- [#201](https://github.com/PlawIO/veto/pull/201) [`959f91c`](https://github.com/PlawIO/veto/commit/959f91c4fe1b8b253c2bfa0134725587e42f50e6) Thanks [@anirudhp26](https://github.com/anirudhp26)! - Close audit findings in the validation core.

  - Python `priority=0` is no longer silently treated as priority 100 by the validator-engine sort and `normalize_validator` (was using `priority or 100`, which evaluates 0 as falsy).
  - `decision: 'modify'` audit-trail mismatch — `HistoryTracker.record(...)` now uses the _final_ arguments the tool actually saw, not the original `call.arguments`. Fixed in both SDKs.
  - Unsafe `matches` regex patterns (rejected by the ReDoS-safety heuristic) are surfaced at load time with an `error`-level log per offending rule, so misconfigured rules don't fail-open silently. Walks both `rule.conditions` (flat AND) and `rule.condition_groups` (OR-of-AND).
  - New token-based `BudgetTracker.reserveCall` / `releaseReservation` API — `releaseReservation` is idempotent so a double-release can't silently zero `spent`. The interceptor and browser veto switched to the token API. Legacy `reserve(name, args): number` / `refund(amount: number)` pair preserved for backward compatibility.
  - Interceptor now releases the budget reservation on `require_approval` decisions too (was only releasing on `deny`), so a rejected approval doesn't permanently hold budget.

## 0.6.0

### Minor Changes

- [#196](https://github.com/PlawIO/veto/pull/196) [`04e6fe3`](https://github.com/PlawIO/veto/commit/04e6fe3a7c4a36bfac92cdf4a02aa82318d05ef8) Thanks [@anirudhp26](https://github.com/anirudhp26)! - Add decision stream logging for SDK guard decisions and the Claude Code hook example.

## 0.5.1

### Patch Changes

- [#197](https://github.com/PlawIO/veto/pull/197) [`da432af`](https://github.com/PlawIO/veto/commit/da432afe7de659bad31a2686760030a5c4c76149) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add starter compliance policy packs, public built-in pack registry helpers, and clearer custom provider API-key resolution/retry errors.

  Add create-veto-app for scaffolding minimal TypeScript Veto agent projects.

## 0.5.0

### Minor Changes

- [#188](https://github.com/PlawIO/veto/pull/188) [`29c5123`](https://github.com/PlawIO/veto/commit/29c512337b7db8b7590c14f395706d9e97c11c70) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add an aiohttp-based Python proxy server with OpenAI and Anthropic SSE interception helpers.

### Patch Changes

- [#190](https://github.com/PlawIO/veto/pull/190) [`c76d142`](https://github.com/PlawIO/veto/commit/c76d142d8273a0a3ea526847c8ed71ebe29c0717) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Fix MCP connect no-op rewrites and Python admin SSE streaming behavior.

## 0.4.0

### Minor Changes

- [#185](https://github.com/PlawIO/veto/pull/185) [`bd8c579`](https://github.com/PlawIO/veto/commit/bd8c579124fc98fbac6e676b8a1886b10d8bda17) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Port `VetoAdmin` to the Python SDK with async admin management client support matching the TypeScript admin surface.

## 0.3.1

### Patch Changes

- [#165](https://github.com/PlawIO/veto/pull/165) [`f606cde`](https://github.com/PlawIO/veto/commit/f606cdef590530e989b9cdebaa0f22b632a854ac) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Fix decision stream logging in the TypeScript and Python protect helpers, preserve stream-aware cache separation, and keep operational warnings visible in stream mode.

## 0.3.0

### Minor Changes

- [#129](https://github.com/VulnZap/veto/pull/129) [`4ccb94c`](https://github.com/VulnZap/veto/commit/4ccb94cd5bcb3a873ae9656eb1a9c029eb008b82) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add true `shadow` mode to TypeScript and Python SDKs so wrapped calls never block while preserving real decisions and emitting shadow telemetry.

## 0.2.0

### Minor Changes

- [#127](https://github.com/VulnZap/veto/pull/127) [`d5e7aeb`](https://github.com/VulnZap/veto/commit/d5e7aebb192ce73ec9cc333272dd33cae976f356) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add default policy auto-apply enhancements in `protect()` with new `communication` and `deployment` policy packs, expanded tool-name heuristics, auto-apply stderr transparency, and `length_greater_than` condition support across TypeScript and Python SDKs.

## 0.1.0

### Minor Changes

- [#126](https://github.com/VulnZap/veto/pull/126) [`521d540`](https://github.com/VulnZap/veto/commit/521d540bfbc80995c94438db7ad3e83be3882f04) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add a top-level async `protect()` one-liner API to TypeScript and Python SDKs.

  Highlights:

  - Introduce `protect()` as the primary onboarding entrypoint (`protect(tools)` and `protect(tool)`).
  - Add source auto-detection (rules/api key/endpoint/config/local), heuristic pack selection, and allow-all fallback.
  - Add module-level instance caching so repeated calls reuse initialized Veto state when options match.
  - Add browser entrypoint support for `protect()` with safe allow-all fallback behavior.
  - Add Python `Veto.from_rules()` parity helper and top-level `protect` export.
