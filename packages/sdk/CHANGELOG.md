# veto-sdk

## 2.17.0

### Minor Changes

- [#273](https://github.com/PlawIO/veto/pull/273) [`4298603`](https://github.com/PlawIO/veto/commit/4298603c07f80f0c6769eb9e4818447b31f6f93a) Thanks [@yazcaleb](https://github.com/yazcaleb)! - The built-in rule sets now hide what they say they hide, and you may notice it without changing anything. When you have no rules of your own, `protect()` picks rule sets by the names of your tools. An agent with a tool called `query_database` gets `@veto/data-access`, so it no longer sees email addresses and social security numbers in results. With `@veto/communication` it no longer sees US phone numbers. Both sets were meant to do this, but a mistake in their patterns meant they hid nothing. To keep emails readable, extend the set in a rule file of your own and repeat the rule `data-access-redact-email` there with its name, its action and `enabled: false`. `@veto/soc2-lite` now also hides keys it knows by their first letters, such as `ghp_`, and a whole private key instead of only its first line. `@veto/hipaa-lite` also hides patient IDs, dates of birth and social security numbers that have a field of their own.

- [#273](https://github.com/PlawIO/veto/pull/273) [`4298603`](https://github.com/PlawIO/veto/commit/4298603c07f80f0c6769eb9e4818447b31f6f93a) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Rules for results now find and hide text wherever it is. In Python, a rule for the whole result only worked when a tool returned plain text. In a dict, a list, a dataclass or a Pydantic model it hid and blocked nothing, and a rule for one field only worked in a dict. In TypeScript, `contains` found nothing when a tool returned a list, and `matches` hid text only when it had the same capital letters as the pattern. In both languages a field's name now counts as the label of its value, so a pattern for `MRN: 00123456` also finds a field `mrn`, and an email address, a phone number or a key used as a field's name is found too. Python checks each field of a Pydantic model, also the ones that `model_dump()` leaves out or masks, because LangChain and the OpenAI Agents SDK show your agent the whole object. A number stays readable unless the rule names its field or the pattern names its label. What your tool returned doesn't change, only the copy your agent gets. Veto holds back a result when it can't read it, or can't hide everything a rule found in it. Before, TypeScript could return one with nothing hidden, such as a raw response from `axios`. In Python, `not_contains` now also matches a result that doesn't have the field, as in TypeScript, and `log` and `shadow` mode only warn about a result that a `block` rule would stop.

- [#273](https://github.com/PlawIO/veto/pull/273) [`4298603`](https://github.com/PlawIO/veto/commit/4298603c07f80f0c6769eb9e4818447b31f6f93a) Thanks [@yazcaleb](https://github.com/yazcaleb)! - `redact_arguments` for webhooks now works in Python. Before, Python ignored it and sent every value as it was. In both languages you can now name an argument at any depth: `number` hides every field with that name, and `card.number` only the one inside `card`. A setting that isn't true, false or a list of names, such as `redact_arguments: card`, now hides every argument and logs a warning. Before, it hid nothing.

### Patch Changes

- [#275](https://github.com/PlawIO/veto/pull/275) [`66de379`](https://github.com/PlawIO/veto/commit/66de379c5a160ec98126a421d6a8f574e5b01530) Thanks [@yazcaleb](https://github.com/yazcaleb)! - The `.env.example` that `veto init` writes says how to load it. Veto doesn't read `.env` files by itself.

- [#275](https://github.com/PlawIO/veto/pull/275) [`66de379`](https://github.com/PlawIO/veto/commit/66de379c5a160ec98126a421d6a8f574e5b01530) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Veto no longer offers its hosted version, which closes on March 1, 2027. `veto init` and `create-veto-app` only mention it when you pass `--cloud` or `--api-key`, the starter app has a `.env.example` only then, and error messages no longer suggest a key. A key you already have works until that day, with the same commands and options.

- [#275](https://github.com/PlawIO/veto/pull/275) [`66de379`](https://github.com/PlawIO/veto/commit/66de379c5a160ec98126a421d6a8f574e5b01530) Thanks [@yazcaleb](https://github.com/yazcaleb)! - The package's page says in plain words what it does and what it doesn't.

- [#273](https://github.com/PlawIO/veto/pull/273) [`4298603`](https://github.com/PlawIO/veto/commit/4298603c07f80f0c6769eb9e4818447b31f6f93a) Thanks [@yazcaleb](https://github.com/yazcaleb)! - The email pattern in `OUTPUT_PATTERNS` stays quick on long text. On 100 KB full of dashes it used to take seconds, which a web page could use to freeze your agent. If you copied it into a rule, copy the new one. In Python, the card number pattern now works in a rule. Before, Veto refused it as too slow, and with it every tool call.

- [#276](https://github.com/PlawIO/veto/pull/276) [`7fdd4b0`](https://github.com/PlawIO/veto/commit/7fdd4b04d64d3f434c65b631aebc5b56cd0901be) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Installing `veto-cli` now brings 54 packages instead of 137, and 37 MB instead of 176. `npm audit` finds no known problem in them. It used to list 33, because the command came with a screen library it never drew with, and with an old version of `zod`. `--renderer opentui` is still accepted and opens the usual screen.

- Updated dependencies [[`66de379`](https://github.com/PlawIO/veto/commit/66de379c5a160ec98126a421d6a8f574e5b01530)]:
  - veto-receipt-protocol@0.2.3

## 2.16.0

### Minor Changes

- [#270](https://github.com/PlawIO/veto/pull/270) [`2298fda`](https://github.com/PlawIO/veto/commit/2298fda31d37cb33626980b69942ea6726e53918) Thanks [@yazcaleb](https://github.com/yazcaleb)! - A new rule no longer replaces an earlier one. A second `veto policy generate` for the same tool used to overwrite the first rule. Now it's saved beside it, for example as `issue-refund-2.generated.yaml`, and both apply. To replace a file, name it with `--save`. `veto compile` into a folder, Studio and `veto agent policy add` keep earlier files too. `veto policy generate`, `veto policy apply`, `veto agent policy add` and the interactive prompt now save in the folder your config names under `rules.directory`. Before, they always used `veto/rules`, where Veto might not look.

- [#270](https://github.com/PlawIO/veto/pull/270) [`2298fda`](https://github.com/PlawIO/veto/commit/2298fda31d37cb33626980b69942ea6726e53918) Thanks [@yazcaleb](https://github.com/yazcaleb)! - `veto learn` writes rules that Veto can load. Before, it used a format Veto can't read, so Veto refused every call once the file was in your rules folder. Delete a `learned.yaml` from an earlier version and run `veto learn` again. An argument that isn't always the same kind of value, such as a number in one call and text in the next, no longer gets a limit that calls like those would break.

- [#270](https://github.com/PlawIO/veto/pull/270) [`2298fda`](https://github.com/PlawIO/veto/commit/2298fda31d37cb33626980b69942ea6726e53918) Thanks [@yazcaleb](https://github.com/yazcaleb)! - `veto policy generate` now writes a rule only when it understands the whole sentence. Without a model, it used to leave out the part it didn't understand and write a rule anyway. "only allow emails to @company.com" allowed every address, "block rm -rf" blocked every command, and "allow refunds up to 100 dollars" stopped nothing. Now it saves nothing, exits with an error and names the part it doesn't understand. When it does write a rule, it says in plain words what the rule does and what it needs to work. The same goes for `veto compile`, `veto agent policy add`, Studio and the interactive prompt. If you made rules this way, try them with `veto guard check`. Put the sentence in single quotes: in double quotes, your shell turns `$500` into `00`, and our own examples got that wrong. Veto refuses an amount that arrives as `00` or `0`. `$1500` arrives as `500`, so there it saves the rule and warns you.

### Patch Changes

- [#271](https://github.com/PlawIO/veto/pull/271) [`6afedbe`](https://github.com/PlawIO/veto/commit/6afedbe7f5b8b3944ead71a24e743cb34e0a94a2) Thanks [@yazcaleb](https://github.com/yazcaleb)! - The browser version can be built again. Since 2.3.0, build tools such as Vite and esbuild stopped with an error, because it loaded code that only runs on a server. That also happened to front-end code that imports `veto-sdk`. Limits on how often a tool runs now work in the browser as well: a rule with `action: block` and `rate_limits` stopped every call there, and now stops only the calls over the limit. Two limits on one tool no longer share a count.

## 2.15.1

### Patch Changes

- [#268](https://github.com/PlawIO/veto/pull/268) [`e5503b5`](https://github.com/PlawIO/veto/commit/e5503b50fade312b4d0ad66991c9fff1b34fcc62) Thanks [@yazcaleb](https://github.com/yazcaleb)! - `veto install claude-code` no longer turns off Claude Code's permission prompts. The hook approved every call your rules didn't stop, even in a project where Veto wasn't set up, so Claude Code ran those calls without asking you. Now it approves a call only when one of your rules has `action: allow`, and Claude Code asks about the rest as it would without Veto. If you have the hook already, run `veto install claude-code --force` to replace it.

## 2.15.0

### Minor Changes

- Strict mode now refuses every tool call when Veto can't use your rules, and names the file and what to fix. This covers a missing or empty rules folder, a file that can't be read or has no `version`, a rule with a mistake in it, such as an unknown action or `"*"` as a tool name, and rules or packs written in `veto.config.yaml`, where Veto never read them. Before, Veto skipped the file and let the calls through. If you want no rules, add a file with `version: "1.0"` and `rules: []`. In `log` and `shadow` mode tools keep running and the startup log shows the problem.

- The Browser Use helpers check every action, including custom ones, unless you list the ones to check. The Python helper needs `browser-use` 0.7 or later and below 1.0.

- `wrap()`, `protect()` and the framework helpers now check every tool that runs in your program with LangChain, LangGraph, OpenAI Agents, Claude Agent SDK or Google ADK in both languages, with Vercel AI SDK or Mastra in TypeScript, and with CrewAI, Pydantic AI or AutoGen in Python. Before, some of these could run a tool without asking Veto. In strict mode, wrapping a tool that Veto can't check raises an error.

- Rules now check the arguments your tool will get, including changes made by a custom validator, and a call that needs approval no longer runs without one. One case is left: in Python, with the LangChain middleware or tool node, rules see the value your validator sets, but not what the tool's schema then makes of it. In strict mode, a decision from a validator that Veto doesn't know, such as `block` instead of `deny`, refuses the call. Before, the tool ran.

- A rule with a limit, such as `greater_than`, now also checks a number sent as text, such as `"12000"`. When Veto can't read the value as a number, as with `"12,000"`, the rule applies and the reason says so. Before, both got through. This also counts in `log` and `shadow` mode, for budgets in TypeScript, and for number limits set in Veto Cloud.

- In strict mode `guard()` refuses a tool name that isn't text and arguments that aren't an object, such as JSON text, and says what to pass instead.

- In strict mode `veto intercept` now blocks answers it can't check: one over the buffer limit, one cut off before its end, or one whose tool arguments aren't valid JSON. A request with tools for an endpoint it can't check, such as OpenAI's Responses API, gets a 400 that says so. It also reads custom tools and the older `function_call` format.

- When LangChain middleware changes a call after Veto checked it, Veto now checks the call again. That includes a reviewer's edit in LangChain's human-in-the-loop middleware. Before, a reviewer could raise an amount past your limit without Veto noticing, if Veto came first in the list of middleware.

- In LangChain and LangGraph, rules now see the values a tool gets after its schema fills in defaults and converts what the model wrote, and they still see what the model wrote. Before, a rule that blocks `production` missed it when the model left out an argument with that default. When a schema turns `prod` into `env-123`, a rule that allows only some values now has to allow both, and a limit applies to both. In Python, Veto Cloud is asked about both too, so someone may have to approve one call twice, and it counts twice toward a limit there. When the model writes one argument under two names, such as a Pydantic field and its alias, rules see the value the tool gets. Dates, paths, durations and similar values are compared as the model wrote them. In TypeScript, Veto Cloud, your own validators, output rules and the earlier calls in `blocked_by` and `requires` still get only what the model wrote. Veto reads a call with the tool's schema before LangChain does, so a check in the schema that passes only once, such as using up a code, now fails.

- `protect()` now refuses when you pass an API key that is empty, and `Veto.init()` refuses when there is neither a key nor local rules. Before, both let calls through.

- A tool runs only with the arguments Veto checked. If your program changes them while a call waits for approval, Veto refuses the call, because nobody approved what would run. If they change while Veto Cloud or a validator of your own is deciding, Veto checks the call again. Before, a transfer approved for $900 could run as $5,000. `log` and `shadow` mode still run these calls.

- [#252](https://github.com/PlawIO/veto/pull/252) [`3f34e79`](https://github.com/PlawIO/veto/commit/3f34e79473a6ba5eaa436a60d3dd8f81eb8b41f4) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add cloud client helpers for creating and waiting on iOS runtime authorization actions.

- Installing `veto-sdk` brings `ajv`, `picocolors`, `veto-receipt-protocol` and `yaml` again, so rule files, `npx veto` and `veto-sdk/cli` work without extra packages. `veto-sdk/providers` can be imported. Peer dependency ranges accept current versions of the OpenAI, Anthropic, Google, Redis, React and Ink packages.

### Patch Changes

- `veto init --cloud` writes a config that connects to Veto Cloud. Before, it pointed at `localhost:8080`.

- The OpenClaw hooks read a call's arguments from `params`, where OpenClaw puts them, and return the reason as `blockReason`. Before, a rule about an argument never matched.

- [#262](https://github.com/PlawIO/veto/pull/262) [`c69c7e9`](https://github.com/PlawIO/veto/commit/c69c7e959468968a081a69bb830ecc7ba769718e) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Allow Zod 4 alongside Zod 3 so applications using current LangChain releases can install the SDK without a peer dependency conflict.

- [#256](https://github.com/PlawIO/veto/pull/256) [`6c1565f`](https://github.com/PlawIO/veto/commit/6c1565fb9d0a7747a19f3d7db06532858a019192) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Preserve CLI command entries when publishing with npm 11.

## 2.14.0

### Minor Changes

- [#231](https://github.com/PlawIO/veto/pull/231) [`3f6d2c9`](https://github.com/PlawIO/veto/commit/3f6d2c9382ffb9a5443f8866482c977ebf9262e5) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add conditional output rule lifts with custom context and pre-fetched feed evidence.

### Patch Changes

- [#230](https://github.com/PlawIO/veto/pull/230) [`4c73852`](https://github.com/PlawIO/veto/commit/4c73852d6fc80861d3e96792379b178a257b9cb8) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Redact environment variable secrets with token vault placeholders before custom and kernel LLM validation requests, then restore placeholders in parsed responses.

## 2.13.0

### Minor Changes

- [#246](https://github.com/PlawIO/veto/pull/246) [`a9cd6c6`](https://github.com/PlawIO/veto/commit/a9cd6c6b8e86b9835791476b240cb1f4cda998fc) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Split the TypeScript SDK base install away from CLI/YAML/schema/runtime extras and add `Veto.local(...)` with `validate`/`enforce` aliases for dependency-free local enforcement.

- [#247](https://github.com/PlawIO/veto/pull/247) [`b156da6`](https://github.com/PlawIO/veto/commit/b156da62eb8d7a2acb895d69e6dd5e891c9c2d67) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add canonical CLI aliases for local validation, cloud auth, MCP start/restore, stable `version --json`, opaque receipt export cursors, and receipt lookup with `veto receipts show`.

### Patch Changes

- [#248](https://github.com/PlawIO/veto/pull/248) [`6a89858`](https://github.com/PlawIO/veto/commit/6a89858ce5ec41d1e586cc487465e7f4826ff683) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add a local AP/procurement/refund finance demo with allow, deny, approval-required decisions and offline-verifiable decision receipts.

- [#243](https://github.com/PlawIO/veto/pull/243) [`7fc7d94`](https://github.com/PlawIO/veto/commit/7fc7d94a7d592ffb728c8ea265fb6a723bc88393) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add release provenance metadata and OIDC trusted publishing hardening for npm and PyPI release paths.

## 2.12.1

### Patch Changes

- Updated dependencies [[`379213b`](https://github.com/PlawIO/veto/commit/379213bdca091b0c302e82f430952011a288d31c)]:
  - veto-receipt-protocol@0.2.1

## 2.12.0

### Minor Changes

- [#238](https://github.com/PlawIO/veto/pull/238) [`e1b1d9d`](https://github.com/PlawIO/veto/commit/e1b1d9dea04360753c7b00c7bdd242223aeb9dd7) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add universal decision receipt export, verification, and local MCP gateway receipt flows across the SDKs.

### Patch Changes

- Updated dependencies [[`e1b1d9d`](https://github.com/PlawIO/veto/commit/e1b1d9dea04360753c7b00c7bdd242223aeb9dd7)]:
  - veto-receipt-protocol@0.2.0

## 2.11.0

### Minor Changes

- [#236](https://github.com/PlawIO/veto/pull/236) [`77d832e`](https://github.com/PlawIO/veto/commit/77d832e1e844840e076cd2e5378cc27eb388874f) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add SPIFFE JWT-SVID agent identity verification and signed-identity enforcement for protected tool calls.

## 2.10.0

### Minor Changes

- [#234](https://github.com/PlawIO/veto/pull/234) [`3807c5a`](https://github.com/PlawIO/veto/commit/3807c5a2b27087ce5fdb6d2b24b239a8519ed590) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add path-aware local rule evaluation and the built-in logistics authority policy pack.

## 2.9.3

### Patch Changes

- [#228](https://github.com/PlawIO/veto/pull/228) [`40f37e9`](https://github.com/PlawIO/veto/commit/40f37e9cb724832c5fd6cf94253a5c72913ea400) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Harden CLI policy loading and validation, secret redaction, MCP policy response validation and SSE behavior, cloud session file permissions, and symlink-safe policy discovery.

## 2.9.2

### Patch Changes

- [#226](https://github.com/PlawIO/veto/pull/226) [`4d835c3`](https://github.com/PlawIO/veto/commit/4d835c34f1046b9d5ee3118257a55422d99e005a) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Harden SDK fail-closed behavior: core and browser `protect()` now fail closed on initialization errors by default, while retaining the explicit unsafe `allowAllOnInitError` opt-in; Claude Code hooks now fail closed for configured projects on malformed payloads or guard failures, with `VETO_HOOK_FAIL_OPEN=1` as the explicit unsafe legacy opt-in.

## 2.9.1

### Patch Changes

- [#224](https://github.com/PlawIO/veto/pull/224) [`c2acd1f`](https://github.com/PlawIO/veto/commit/c2acd1f1f198439bc51827ce3f1c0c4679913d47) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add dependency-free runtime adapter helpers for Claude SDK, Google ADK, Mastra, AutoGen, and CrewAI.

## 2.9.0

### Minor Changes

- [#221](https://github.com/PlawIO/veto/pull/221) [`3e46d8b`](https://github.com/PlawIO/veto/commit/3e46d8bfd7f8c61e96779490d037d08ba89463a9) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add optional NVIDIA GLiNER PII semantic output detection for async output validation and wrapped-tool redaction while preserving synchronous output validation behavior.

## 2.8.6

### Patch Changes

- [#220](https://github.com/PlawIO/veto/pull/220) [`b758b06`](https://github.com/PlawIO/veto/commit/b758b06b71f051f7cca1429c01179d898fef88d7) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Update CLI and SDK docs to use the owned `veto-cli` package form while the unscoped `veto` npm name is externally owned.

## 2.8.5

### Patch Changes

- [#218](https://github.com/PlawIO/veto/pull/218) [`2568739`](https://github.com/PlawIO/veto/commit/2568739c10cb71caca2a222bb1092ec1acc53242) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Make policy-as-prose generation keyless by default with local deterministic fallback warnings, and route `veto compile` through the shared generation stack unless legacy providers are explicitly configured.

## 2.8.4

### Patch Changes

- [#216](https://github.com/PlawIO/veto/pull/216) [`61fdae9`](https://github.com/PlawIO/veto/commit/61fdae9c27cd676187e40dcfcc384725220a850e) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add installer commands for Claude Code, Cursor, and Codex integrations, plus the standalone `veto-mcp-proxy` binary for MCP clients.

## 2.8.3

### Patch Changes

- [#214](https://github.com/PlawIO/veto/pull/214) [`d8994fb`](https://github.com/PlawIO/veto/commit/d8994fb1f11a03a2917c7943be6570409abba273) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add the canonical `veto` npm CLI package for `npx veto init`, keep existing CLI bins as compatibility paths, and update public local-only docs and reviewer compose defaults.

## 2.8.2

### Patch Changes

- [#208](https://github.com/PlawIO/veto/pull/208) [`1723ee1`](https://github.com/PlawIO/veto/commit/1723ee1b9c1d53af62952ae2d1b705f9ead1ddfe) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Normalize first-party package metadata to Apache-2.0 and update package descriptions toward policy-runtime/tool-call governance wording.

- [#208](https://github.com/PlawIO/veto/pull/208) [`1723ee1`](https://github.com/PlawIO/veto/commit/1723ee1b9c1d53af62952ae2d1b705f9ead1ddfe) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Make `protect(tools)` the protect-first onboarding path and use the built-in `@veto/safe-defaults` observe-mode pack when no local policy or explicit policy source is configured.

## 2.8.1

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

- [#206](https://github.com/PlawIO/veto/pull/206) [`0f84e26`](https://github.com/PlawIO/veto/commit/0f84e2631a28f8dd4b25db90602fd5635bef6d1a) Thanks [@anirudhp26](https://github.com/anirudhp26)! - Improve CLI policy generation and clean-build reliability.

  - make local `veto policy generate --tool ...` consistently target the requested tool
  - make `veto guard check --mode local` report real SDK approval decisions
  - honor `veto init --directory ...`
  - harden optional-provider and LangChain imports so clean-container builds succeed without extra packages installed

- [#205](https://github.com/PlawIO/veto/pull/205) [`ac02f5d`](https://github.com/PlawIO/veto/commit/ac02f5d6ba716742d0f503b326469e304a702259) Thanks [@anirudhp26](https://github.com/anirudhp26)! - Harden SDK cache reuse and internal snapshot behavior.

  - prevent `protect()` from reusing stale default/cached instances across incompatible policy and approval-callback contexts
  - stop invalidated cloud policy cache entries from being repopulated by stale background refreshes
  - return immutable history snapshots so callers cannot mutate internal Veto history state
  - align browser-side protect caching with the Node runtime behavior

- [#207](https://github.com/PlawIO/veto/pull/207) [`e248124`](https://github.com/PlawIO/veto/commit/e248124b0f358797e1b10f5d9f1cedbf0db9206c) Thanks [@anirudhp26](https://github.com/anirudhp26)! - Harden proxy streaming and benchmark dataset parsing.

  - stop OpenAI streaming proxy responses after a synthetic blocked event so clients receive only one terminal `[DONE]`
  - preserve `tools: []` as an empty tool list when loading benchmark dataset rules
  - add focused proxy and benchmark regression coverage for these runtime paths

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

## 2.8.0

### Minor Changes

- [#196](https://github.com/PlawIO/veto/pull/196) [`04e6fe3`](https://github.com/PlawIO/veto/commit/04e6fe3a7c4a36bfac92cdf4a02aa82318d05ef8) Thanks [@anirudhp26](https://github.com/anirudhp26)! - Add decision stream logging for SDK guard decisions and the Claude Code hook example.

## 2.7.0

### Minor Changes

- [#197](https://github.com/PlawIO/veto/pull/197) [`da432af`](https://github.com/PlawIO/veto/commit/da432afe7de659bad31a2686760030a5c4c76149) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add starter compliance policy packs, public built-in pack registry helpers, and clearer custom provider API-key resolution/retry errors.

  Add create-veto-app for scaffolding minimal TypeScript Veto agent projects.

## 2.6.0

### Minor Changes

- [`be3a38b`](https://github.com/PlawIO/veto/commit/be3a38b874ba3664d83157d5a64ebe1414b63e99) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add typed FeedRef / PipelineRef condition values and the content-addressable Pipeline DSL.

  - `RuleCondition.value` now accepts tagged references (`{ kind: "feed" | "pipeline", ... }`) in addition to bare literals. Set-membership operators (`in`, `not_in`, `contains`, `not_contains`) resolve the reference against an injected `FeedProvider` at evaluation time, with `fail_open` / `fail_closed` / `last_known_good` fallback when the snapshot is missing or stale. Backward compatible — existing literal comparands are unchanged.
  - New `pipeline-dsl` module exposes a Zod schema for declarative, content-addressable pipeline specs (`PipelineSpec`, `parsePipelineSpec`, `computePipelineId`, `verifyPipelineId`). The id is the sha256 of the canonicalized spec, so equivalent specs share one pipeline identity. Import via the dedicated subpath: `import { ... } from "veto-sdk/rules/pipeline-dsl"`. It is intentionally NOT re-exported from `veto-sdk/rules` so the rules barrel stays free of the optional `zod` peer dep.
  - New `feed-provider` module exposes the `FeedProvider` interface and `InMemoryFeedProvider` reference implementation for tests and SDK-side use.
  - `evaluateCondition` and `evaluateRulesLocally` take an optional `LocalEvalOptions { feedProvider?, now_ms? }`.
  - `canonicalizeJson` (used internally by `computePipelineId`) now throws on non-plain objects (Date, Map, Set, RegExp, class instances) and on unserializable primitives (BigInt, Symbol, function) to prevent silent hash collisions. Pipeline specs validated by `PipelineSpecSchema` never contain such values; the guard hardens callers that bypass Zod.

## 2.5.1

### Patch Changes

- [#190](https://github.com/PlawIO/veto/pull/190) [`c76d142`](https://github.com/PlawIO/veto/commit/c76d142d8273a0a3ea526847c8ed71ebe29c0717) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Fix MCP connect no-op rewrites and Python admin SSE streaming behavior.

- [#189](https://github.com/PlawIO/veto/pull/189) [`95c6f1e`](https://github.com/PlawIO/veto/commit/95c6f1eab3e203343a51731ada996c1140cc1bb1) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add `veto init --cloud` and `--api-key` flags so cloud validation mode and credentials can be scaffolded in one command for PLW-201 / GH #263.

## 2.5.0

### Minor Changes

- [#187](https://github.com/PlawIO/veto/pull/187) [`15843f1`](https://github.com/PlawIO/veto/commit/15843f13d29fab6eee27353637b369049632e497) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add `veto mcp connect` command for persisting MCP client configuration, supporting both local gateway and hosted API endpoints.

### Patch Changes

- [#186](https://github.com/PlawIO/veto/pull/186) [`3d9c1ec`](https://github.com/PlawIO/veto/commit/3d9c1ec2381d7fb201d636a0715eeb5337d2a162) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Remove the misleading deprecation warning from `veto agent` compatibility commands, which remain the primary entry point for agent workflows.

- [#182](https://github.com/PlawIO/veto/pull/182) [`dfa6240`](https://github.com/PlawIO/veto/commit/dfa6240f8d932473bc9c5e4d2c748811c4f6881d) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add the missing changeset for the already-merged `@veto/crypto-trading` policy pack so the follow-up CI fix passes for PR #179 / SCO-004.

## 2.4.0

### Minor Changes

- [#179](https://github.com/PlawIO/veto/pull/179) [`c38f704`](https://github.com/PlawIO/veto/commit/c38f70449c598efab837964b9a084a1993788c8c) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add @veto/crypto-trading policy pack with consumer-grade trading guardrails

- [#180](https://github.com/PlawIO/veto/pull/180) [`82549f9`](https://github.com/PlawIO/veto/commit/82549f98f8765e9fb16ddbbc4fdf87ba9cb8d2f7) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add OpenClaw integration hooks to Veto SDK and publishable openclaw-veto plugin

## 2.3.0

### Minor Changes

- [#173](https://github.com/PlawIO/veto/pull/173) [`0e102a8`](https://github.com/PlawIO/veto/commit/0e102a8e1deae477aed8ba78476f486a806959e6) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add rate limiting (in-memory + Redis), audit chain, OTEL tracing, SSE proxy for OpenAI/Anthropic, VetoAdmin client, and YAML test runner. Port rate limiting, audit, OTEL, and test runner to Python SDK. Align cross-SDK behavior for case-insensitive conditions and fail-closed malformed conditions.

### Patch Changes

- [#171](https://github.com/PlawIO/veto/pull/171) [`8c5e643`](https://github.com/PlawIO/veto/commit/8c5e643f7090edeb387ac1d50156d9cac044f20e) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Harden SDK security: fix ReDoS in regex evaluator, fail-closed malformed conditions, prototype chain traversal guards, bounded caches, evaluator consistency alignment, and eliminate all npm audit vulnerabilities

## 2.2.1

### Patch Changes

- [#169](https://github.com/PlawIO/veto/pull/169) [`daa2464`](https://github.com/PlawIO/veto/commit/daa2464ca26481ffc2d7bd98864385f75d428286) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Harden SDK security: fix ReDoS in regex evaluator, fail-closed malformed conditions, prototype chain traversal guards, bounded caches, evaluator consistency alignment, and eliminate all npm audit vulnerabilities

## 2.2.0

### Minor Changes

- [#168](https://github.com/PlawIO/veto/pull/168) [`f2d8948`](https://github.com/PlawIO/veto/commit/f2d89482af05ee0da186d0a4eaa527a4b9f4f0d0) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add content extractor, local rule evaluator, and policy generator utilities upstreamed from the browser extension. New entry points: veto-sdk/extractors, veto-sdk/policy. Add onDecisionMade callback to VetoOptions and VetoBrowserOptions.

## 2.1.1

### Patch Changes

- [#165](https://github.com/PlawIO/veto/pull/165) [`f606cde`](https://github.com/PlawIO/veto/commit/f606cdef590530e989b9cdebaa0f22b632a854ac) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Fix decision stream logging in the TypeScript and Python protect helpers, preserve stream-aware cache separation, and keep operational warnings visible in stream mode.

## 2.1.0

### Minor Changes

- [#161](https://github.com/PlawIO/veto/pull/161) [`7207342`](https://github.com/PlawIO/veto/commit/720734208c5b8a783e461a253691aded148dcba6) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add economic authorization module with x402, Stripe MPP, and Google AP2 protocol support.

  - Protocol connectors with `extract()` and `wrapFetch()` for automatic HTTP interception
  - `EconomicEvaluator` with payer validation, currency matching, budget enforcement, and approval thresholds
  - `LocalBudgetEngine` for in-memory session budget tracking
  - `guard()` integration: economic evaluation runs before behavioral rules, auto-reserves budget on allow
  - `getEconomicBudgetStatus()` and `resetEconomicBudget()` public API
  - MCP economic context extraction via `extractMCPEconomicContext()`
  - Policy IR schema validation for economic config sections
  - Denial reason template rendering with `{variable}` interpolation
  - AP2 spending cap enforcement and category documentation
  - Economic webhook events: `budget_warning`, `approval_triggered`, `spend_committed`, `protocol_detected`
  - `@veto/economic-agent` built-in policy pack

## 2.0.0

### Major Changes

- [#157](https://github.com/PlawIO/veto/pull/157) [`0a2873e`](https://github.com/PlawIO/veto/commit/0a2873e4e89c9ca3bd910341dd50657154fedaa3) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add local runtime policy reload support, richer local guard evaluation context,
  more-restrictive local rule precedence, and `percent_of` budget conditions for
  generated trading policies.

### Minor Changes

- [#152](https://github.com/PlawIO/veto/pull/152) [`d2f4c12`](https://github.com/PlawIO/veto/commit/d2f4c121ebd8e1839087f05464f7ce9972fbd577) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add deterministic output redaction policies, including compiled `output_rules`,
  cloud-delivered output rule enforcement, and redaction trace logging for tool
  results.

## 1.17.0

### Minor Changes

- [#146](https://github.com/VulnZap/veto/pull/146) [`69af93e`](https://github.com/VulnZap/veto/commit/69af93e47886394a92f6000a1ab4585b00d0fd94) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add MCP gateway CLI commands (`veto mcp serve`, `veto mcp doctor`, `veto mcp init`) and harden transport, URL, and API key validation for safer defaults.

## 1.16.1

### Patch Changes

- [#144](https://github.com/VulnZap/veto/pull/144) [`1f4eca1`](https://github.com/VulnZap/veto/commit/1f4eca107a62d7fe1a2490e149d45c1ab8a95513) Thanks [@yazcaleb](https://github.com/yazcaleb)! - fix(cli): lazy-load Studio renderers so Ink import failures fall back to ANSI instead of crashing on startup (for example on Node 22.12).

## 1.16.0

### Minor Changes

- [#142](https://github.com/VulnZap/veto/pull/142) [`e0b1fdc`](https://github.com/VulnZap/veto/commit/e0b1fdc1a26c627cf8736b79ca8d83a60dfdead0) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Launch unified CLI foundations with a new canonical `veto-cli` package, Ink-first Studio runtime on Node, and first-class headless commands.

  Highlights:

  - add shared CLI runner used by both `veto-cli` and `veto-sdk` compatibility path
  - make Studio default for `veto`, `veto studio`, `veto repl`, with `--legacy` support
  - add headless command suite (`policy generate|apply`, `guard check`, `cloud *`, `doctor`)
  - add renderer preference support for `ink` and improved fallback behavior
  - tighten generation behavior (no silent template fallback by default)

## 1.15.1

### Patch Changes

- [#140](https://github.com/VulnZap/veto/pull/140) [`d9e05b5`](https://github.com/VulnZap/veto/commit/d9e05b516eaedb902c6d20c9071bc41a874e4ed5) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Fix Studio runtime behavior by shipping `@opentui/core` as a runtime dependency and correcting CLI version detection under `npx`.

## 1.15.0

### Minor Changes

- [#138](https://github.com/VulnZap/veto/pull/138) [`489c4e8`](https://github.com/VulnZap/veto/commit/489c4e8bd07b1e9ee1aeb5033e7c085042183cb5) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Launch Veto Studio as the default interactive experience for `veto repl` and `veto --repl`, while preserving legacy line REPL compatibility behind `--legacy`.

  ### Added

  - New full-screen Studio workflow with keyboard-first navigation, command palette, policy wizard, simulation, and review/save flow.
  - Renderer selection with `--renderer <auto|opentui|ansi>` and automatic OpenTUI -> ANSI runtime fallback.
  - Workspace and scan scope controls:
    - `--directory <path>`
    - `--include-examples`
    - `--include-tests`
  - Studio configuration support in `veto.config.yaml` under `studio.workspace`, `studio.generation`, and `studio.renderer`.
  - Generation connectivity checks and explicit fallback gate (`--demo-template` / `studio.generation.allowTemplateFallback`).

  ### Changed

  - `veto repl` and `veto --repl` now default to Studio.
  - `veto scan` now correctly honors `--directory` and include/exclude scope flags.
  - Natural-language intent handling for negated approval prompts now defaults to `block` (e.g. `"do not approve invoices above 50"`).
  - CLI version banner/help now use runtime package version (no hardcoded `0.1.0`).

## 1.14.0

### Minor Changes

- [#135](https://github.com/VulnZap/veto/pull/135) [`d48c9dd`](https://github.com/VulnZap/veto/commit/d48c9dd2fb156192fa794dfc4fa4cc7a42a34e65) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Fix the CLI agent init typings and add the missing `picocolors` dependency for the new CLI color utilities.

## 1.13.0

### Minor Changes

- [#131](https://github.com/VulnZap/veto/pull/131) [`40b7552`](https://github.com/VulnZap/veto/commit/40b7552935d1a72894114b098a1630181b016257) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add a new `npx veto scan` CLI command to audit discovered tool coverage against loaded rules, with optional CI fail gating (`--fail-uncovered`), inline YAML suggestions (`--suggest`), and `text|json` output formats.

- [#134](https://github.com/VulnZap/veto/pull/134) [`b499d76`](https://github.com/VulnZap/veto/commit/b499d763697e4839eac534352d0df1a843aeb321) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add an interactive REPL for `npx veto` with natural-language policy generation, local `/test` and simulation flows, rule explain/export/load/clear commands, and persistent shell history.

- [#133](https://github.com/VulnZap/veto/pull/133) [`eb23217`](https://github.com/VulnZap/veto/commit/eb23217fd1e99efbe0fbd4acdcf667cbea10c204) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add `npx veto diff` for structural policy diffs and deterministic replay impact analysis from JSONL call logs.

## 1.12.0

### Minor Changes

- [#129](https://github.com/VulnZap/veto/pull/129) [`4ccb94c`](https://github.com/VulnZap/veto/commit/4ccb94cd5bcb3a873ae9656eb1a9c029eb008b82) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add true `shadow` mode to TypeScript and Python SDKs so wrapped calls never block while preserving real decisions and emitting shadow telemetry.

## 1.11.0

### Minor Changes

- [#127](https://github.com/VulnZap/veto/pull/127) [`d5e7aeb`](https://github.com/VulnZap/veto/commit/d5e7aebb192ce73ec9cc333272dd33cae976f356) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add default policy auto-apply enhancements in `protect()` with new `communication` and `deployment` policy packs, expanded tool-name heuristics, auto-apply stderr transparency, and `length_greater_than` condition support across TypeScript and Python SDKs.

## 1.10.0

### Minor Changes

- [#126](https://github.com/VulnZap/veto/pull/126) [`521d540`](https://github.com/VulnZap/veto/commit/521d540bfbc80995c94438db7ad3e83be3882f04) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add a top-level async `protect()` one-liner API to TypeScript and Python SDKs.

  Highlights:

  - Introduce `protect()` as the primary onboarding entrypoint (`protect(tools)` and `protect(tool)`).
  - Add source auto-detection (rules/api key/endpoint/config/local), heuristic pack selection, and allow-all fallback.
  - Add module-level instance caching so repeated calls reuse initialized Veto state when options match.
  - Add browser entrypoint support for `protect()` with safe allow-all fallback behavior.
  - Add Python `Veto.from_rules()` parity helper and top-level `protect` export.

- [#124](https://github.com/VulnZap/veto/pull/124) [`ec528d8`](https://github.com/VulnZap/veto/commit/ec528d80461fb23ae2779717d307f572c9157981) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add a browser-compatible SDK path for Chrome extensions, web workers, and MV3 service workers.

  Highlights:

  - Add `Veto.fromRules()` and `Veto.fromCloud()` factories for browser-safe initialization.
  - Add `veto-sdk/browser` entrypoint with browser-safe exports and action wrappers.
  - Add browser-specific tests and cloud reporting support without filesystem dependencies.
  - Add lifecycle cleanup for cloud refresh intervals and resilient decision logging retries.

## 1.9.0

### Minor Changes

- [#121](https://github.com/VulnZap/veto/pull/121) [`574e741`](https://github.com/VulnZap/veto/commit/574e74141d4fe48de50c09e900c29784adb3e158) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Coordinated cross-SDK release train alignment while publishing Python SDK v0.9.0 integrations for CrewAI and PydanticAI. JavaScript APIs remain backward-compatible.

## 1.8.1

### Patch Changes

- [#119](https://github.com/VulnZap/veto/pull/119) [`1639043`](https://github.com/VulnZap/veto/commit/163904315749abf9e1c6788b05af27711138add1) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Replace hardcoded api.veto.dev with api.runveto.com in SDK defaults and test fixtures

## 1.8.0

### Minor Changes

- [#117](https://github.com/VulnZap/veto/pull/117) [`220e7f1`](https://github.com/VulnZap/veto/commit/220e7f102bee5e57f073584dba38076849277877) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add a new standalone `guard()` API to TypeScript and Python SDKs that runs the existing validation pipeline without wrapping or executing tools.

  Highlights:

  - return typed `GuardResult` with `allow`, `deny`, or `require_approval`
  - preserve real deny/require_approval outcomes in log mode for `guard()` callers
  - include `ruleId`, `severity`, and `approvalId` when metadata is available
  - support per-call `sessionId`/`agentId` overrides for standalone checks
  - export `GuardResult` from both SDK package roots

## 1.7.0

### Minor Changes

- [#98](https://github.com/VulnZap/veto/pull/98) [`0a45454`](https://github.com/VulnZap/veto/commit/0a45454a2e778a53809ebce00a6c4781f94e4ab2) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add deep Vercel AI SDK and LangChain integrations with middleware-level tool call interception, streaming support, and LangGraph ToolNode wrapping for both TypeScript and Python SDKs.

## 1.6.0

### Minor Changes

- [#89](https://github.com/VulnZap/veto/pull/89) [`b13f6a9`](https://github.com/VulnZap/veto/commit/b13f6a9cfb7677f73ee69ec888d0da456f16c4d0) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add local human-in-the-loop approval support with `action: require_approval`, including webhook callback routing, configurable timeout behavior, and approval response mapping.

  Add decision history export in JSON and CSV (`exportDecisions` / `export_decisions`) with normalized audit fields (`timestamp`, `tool_name`, `arguments`, `policy_version`, `rule_id`, `decision`, `reason`) and update schema/docs coverage for `require_approval` across TypeScript and Python SDKs.

## 1.5.0

### Minor Changes

- **Three-mode SDK** — Local (default), Cloud, and Self-Hosted runtime modes with auto-detection at init. Fresh installs now default to local mode with zero network calls. Set `VETO_API_KEY` or `options.apiKey` for cloud mode, `options.endpoint` for self-hosted. ([#86](https://github.com/VulnZap/veto/pull/86))

- **`veto compile`** — Compile natural language policy descriptions into deterministic YAML rules using an LLM at build time. Supports `--input`, `--file`, `--output`, and `--provider` flags. ([#83](https://github.com/VulnZap/veto/pull/83))

- **`veto learn`** — Observe tool calls and auto-generate tight allowlist policies from observations. Supports `--runs`, `--duration`, `--output`, and `--margin` flags. ([#82](https://github.com/VulnZap/veto/pull/82))

- **`veto test`** — Adversarial policy gap finder. Static analysis that detects uncovered tools, argument splitting, regex bypasses, and type coercion gaps. CI-friendly with exit code 1 on critical gaps. ([#84](https://github.com/VulnZap/veto/pull/84))

- **Budget constraints** — Per-session cost circuit breaker. Configure `budget.max` and per-tool costs in YAML. Throws `BudgetExceededError` with `spent`, `limit`, `remaining` fields when the budget is exhausted. ([#80](https://github.com/VulnZap/veto/pull/80))

- **MCP tool support** — `veto.wrap()` now auto-detects MCP tool format via `isMCPTool()` and converts `inputSchema` to `parameters` transparently. Manual adapters available at `veto-sdk/providers`. ([#81](https://github.com/VulnZap/veto/pull/81))

- **Expanded constraint operators** — YAML rule conditions now support: `matches`, `in`, `not_in`, `contains`, `not_contains`, `starts_with`, `ends_with`, `equals`, `not_equals`. All operators work in both local and cloud evaluation modes. ([#78](https://github.com/VulnZap/veto/pull/78))

### Patch Changes

- Fixed package name references to use `veto-sdk` consistently across all docs and exports. ([#79](https://github.com/VulnZap/veto/pull/79))

## 1.4.0

### Minor Changes

- [#62](https://github.com/VulnZap/veto/pull/62) [`188a543`](https://github.com/VulnZap/veto/commit/188a5431e293a6beada02d6dbcd029e87e0f5f12) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add client-side deterministic validation with cloud policy sync

  **Local deterministic validation** -- SDK now evaluates deterministic constraints locally before falling back to the server, eliminating network round-trips for simple checks (number ranges, string enums, regex patterns, required fields).

  **Policy cache with stale-while-revalidate** -- Policies fetched from the cloud are cached locally with configurable freshness and max-age windows. Stale policies serve immediately while a background refresh runs, ensuring zero-latency validation on cache hits.

  **Client-side decision logging** -- Validation decisions made locally are logged back to the server via fire-and-forget POST to `/v1/decisions`, keeping the dashboard audit trail complete without blocking the agent.

  **Python SDK parity** -- All features above are implemented identically in the Python SDK (`veto` on PyPI), including `PolicyCache` with background refresh, `VetoCloudClient.log_decision()`, and `VetoCloudClient.fetch_policy()`.

## 1.3.0

### Minor Changes

- [#53](https://github.com/VulnZap/veto/pull/53) [`7dc81c5`](https://github.com/VulnZap/veto/commit/7dc81c54aa544582ced4add8d651c2ffea3a16d3) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add require_approval flow with human-in-the-loop approval for tool calls

  **Cloud validation mode** -- New `cloud` validation mode routes tool calls through the Veto Cloud API for policy-managed validation. Supports `allow`, `deny`, and `require_approval` decisions.

  **Approval polling** -- When the cloud returns `require_approval`, the SDK automatically polls `GET /v1/approvals/:id` until a human approves or denies the call (or timeout). Configurable poll interval and timeout via config YAML or init options.

  **Approval preference cache** -- `setApprovalPreference(toolName, 'approve_all' | 'deny_all')` lets integrators cache a per-tool preference that skips server polling on subsequent calls. Clear with `clearApprovalPreferences()`.

  **onApprovalRequired hook** -- Fires when a tool call needs human review, enabling integrators (e.g. Sidekick) to present approve/deny UI. Receives full `ValidationContext` and `approvalId`.

  **VetoCloudClient** -- New standalone client with `validate()`, `pollApproval()`, `registerTools()`, retry logic, and typed `ApprovalTimeoutError`.

  **Python SDK parity** -- All features above are implemented identically in the Python SDK (`veto` on PyPI), including typed `ApprovalData`, `ApprovalPollOptions`, `ApprovalTimeoutError`, and the same hook/preference APIs.

- [#7](https://github.com/VulnZap/veto/pull/7) [`c90063d`](https://github.com/VulnZap/veto/commit/c90063d23460cee131cf3e4a4c57b18bf644445a) Thanks [@anirudhp26](https://github.com/anirudhp26)! - added browser-use plugin
