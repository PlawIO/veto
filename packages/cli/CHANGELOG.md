# veto-cli

## 1.18.1

### Patch Changes

- [#275](https://github.com/PlawIO/veto/pull/275) [`66de379`](https://github.com/PlawIO/veto/commit/66de379c5a160ec98126a421d6a8f574e5b01530) Thanks [@yazcaleb](https://github.com/yazcaleb)! - The `.env.example` that `veto init` writes says how to load it. Veto doesn't read `.env` files by itself.

- [#275](https://github.com/PlawIO/veto/pull/275) [`66de379`](https://github.com/PlawIO/veto/commit/66de379c5a160ec98126a421d6a8f574e5b01530) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Veto no longer offers its hosted version, which closes on March 1, 2027. `veto init` and `create-veto-app` only mention it when you pass `--cloud` or `--api-key`, the starter app has a `.env.example` only then, and error messages no longer suggest a key. A key you already have works until that day, with the same commands and options.

- [#275](https://github.com/PlawIO/veto/pull/275) [`66de379`](https://github.com/PlawIO/veto/commit/66de379c5a160ec98126a421d6a8f574e5b01530) Thanks [@yazcaleb](https://github.com/yazcaleb)! - The package's page says in plain words what it does and what it doesn't.

- [#276](https://github.com/PlawIO/veto/pull/276) [`7fdd4b0`](https://github.com/PlawIO/veto/commit/7fdd4b04d64d3f434c65b631aebc5b56cd0901be) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Installing `veto-cli` now brings 54 packages instead of 137, and 37 MB instead of 176. `npm audit` finds no known problem in them. It used to list 33, because the command came with a screen library it never drew with, and with an old version of `zod`. `--renderer opentui` is still accepted and opens the usual screen.

- Updated dependencies [[`66de379`](https://github.com/PlawIO/veto/commit/66de379c5a160ec98126a421d6a8f574e5b01530), [`66de379`](https://github.com/PlawIO/veto/commit/66de379c5a160ec98126a421d6a8f574e5b01530), [`4298603`](https://github.com/PlawIO/veto/commit/4298603c07f80f0c6769eb9e4818447b31f6f93a), [`66de379`](https://github.com/PlawIO/veto/commit/66de379c5a160ec98126a421d6a8f574e5b01530), [`4298603`](https://github.com/PlawIO/veto/commit/4298603c07f80f0c6769eb9e4818447b31f6f93a), [`4298603`](https://github.com/PlawIO/veto/commit/4298603c07f80f0c6769eb9e4818447b31f6f93a), [`7fdd4b0`](https://github.com/PlawIO/veto/commit/7fdd4b04d64d3f434c65b631aebc5b56cd0901be), [`4298603`](https://github.com/PlawIO/veto/commit/4298603c07f80f0c6769eb9e4818447b31f6f93a)]:
  - veto-sdk@2.17.0
  - veto-receipt-protocol@0.2.3

## 1.18.0

### Minor Changes

- [#270](https://github.com/PlawIO/veto/pull/270) [`2298fda`](https://github.com/PlawIO/veto/commit/2298fda31d37cb33626980b69942ea6726e53918) Thanks [@yazcaleb](https://github.com/yazcaleb)! - A new rule no longer replaces an earlier one. A second `veto policy generate` for the same tool used to overwrite the first rule. Now it's saved beside it, for example as `issue-refund-2.generated.yaml`, and both apply. To replace a file, name it with `--save`. `veto compile` into a folder, Studio and `veto agent policy add` keep earlier files too. `veto policy generate`, `veto policy apply`, `veto agent policy add` and the interactive prompt now save in the folder your config names under `rules.directory`. Before, they always used `veto/rules`, where Veto might not look.

- [#270](https://github.com/PlawIO/veto/pull/270) [`2298fda`](https://github.com/PlawIO/veto/commit/2298fda31d37cb33626980b69942ea6726e53918) Thanks [@yazcaleb](https://github.com/yazcaleb)! - `veto learn` writes rules that Veto can load. Before, it used a format Veto can't read, so Veto refused every call once the file was in your rules folder. Delete a `learned.yaml` from an earlier version and run `veto learn` again. An argument that isn't always the same kind of value, such as a number in one call and text in the next, no longer gets a limit that calls like those would break.

- [#270](https://github.com/PlawIO/veto/pull/270) [`2298fda`](https://github.com/PlawIO/veto/commit/2298fda31d37cb33626980b69942ea6726e53918) Thanks [@yazcaleb](https://github.com/yazcaleb)! - `veto policy generate` now writes a rule only when it understands the whole sentence. Without a model, it used to leave out the part it didn't understand and write a rule anyway. "only allow emails to @company.com" allowed every address, "block rm -rf" blocked every command, and "allow refunds up to 100 dollars" stopped nothing. Now it saves nothing, exits with an error and names the part it doesn't understand. When it does write a rule, it says in plain words what the rule does and what it needs to work. The same goes for `veto compile`, `veto agent policy add`, Studio and the interactive prompt. If you made rules this way, try them with `veto guard check`. Put the sentence in single quotes: in double quotes, your shell turns `$500` into `00`, and our own examples got that wrong. Veto refuses an amount that arrives as `00` or `0`. `$1500` arrives as `500`, so there it saves the rule and warns you.

### Patch Changes

- Updated dependencies [[`6afedbe`](https://github.com/PlawIO/veto/commit/6afedbe7f5b8b3944ead71a24e743cb34e0a94a2), [`2298fda`](https://github.com/PlawIO/veto/commit/2298fda31d37cb33626980b69942ea6726e53918), [`2298fda`](https://github.com/PlawIO/veto/commit/2298fda31d37cb33626980b69942ea6726e53918), [`2298fda`](https://github.com/PlawIO/veto/commit/2298fda31d37cb33626980b69942ea6726e53918)]:
  - veto-sdk@2.16.0

## 1.17.5

### Patch Changes

- [#268](https://github.com/PlawIO/veto/pull/268) [`e5503b5`](https://github.com/PlawIO/veto/commit/e5503b50fade312b4d0ad66991c9fff1b34fcc62) Thanks [@yazcaleb](https://github.com/yazcaleb)! - `veto install claude-code` no longer turns off Claude Code's permission prompts. The hook approved every call your rules didn't stop, even in a project where Veto wasn't set up, so Claude Code ran those calls without asking you. Now it approves a call only when one of your rules has `action: allow`, and Claude Code asks about the rest as it would without Veto. If you have the hook already, run `veto install claude-code --force` to replace it.

- Updated dependencies [[`e5503b5`](https://github.com/PlawIO/veto/commit/e5503b50fade312b4d0ad66991c9fff1b34fcc62)]:
  - veto-sdk@2.15.1

## 1.17.4

### Patch Changes

- [#263](https://github.com/PlawIO/veto/pull/263) [`77e958a`](https://github.com/PlawIO/veto/commit/77e958a2f748a93bffe0af85a91368ccc5dadc0e) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Correct the `npx` commands in the readme.

- `veto init --cloud` writes a config that connects to Veto Cloud. Before, it pointed at `localhost:8080`.

- In strict mode `veto intercept` now blocks answers it can't check: one over the buffer limit, one cut off before its end, or one whose tool arguments aren't valid JSON. A request with tools for an endpoint it can't check, such as OpenAI's Responses API, gets a 400 that says so. It also reads custom tools and the older `function_call` format.

- [#256](https://github.com/PlawIO/veto/pull/256) [`6c1565f`](https://github.com/PlawIO/veto/commit/6c1565fb9d0a7747a19f3d7db06532858a019192) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Preserve CLI command entries when publishing with npm 11.

- Updated dependencies [[`c69c7e9`](https://github.com/PlawIO/veto/commit/c69c7e959468968a081a69bb830ecc7ba769718e), [`3f34e79`](https://github.com/PlawIO/veto/commit/3f34e79473a6ba5eaa436a60d3dd8f81eb8b41f4), [`6c1565f`](https://github.com/PlawIO/veto/commit/6c1565fb9d0a7747a19f3d7db06532858a019192)]:
  - veto-sdk@2.15.0

## 1.17.3

### Patch Changes

- Updated dependencies [[`4c73852`](https://github.com/PlawIO/veto/commit/4c73852d6fc80861d3e96792379b178a257b9cb8), [`3f6d2c9`](https://github.com/PlawIO/veto/commit/3f6d2c9382ffb9a5443f8866482c977ebf9262e5)]:
  - veto-sdk@2.14.0

## 1.17.2

### Patch Changes

- [#243](https://github.com/PlawIO/veto/pull/243) [`7fc7d94`](https://github.com/PlawIO/veto/commit/7fc7d94a7d592ffb728c8ea265fb6a723bc88393) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add release provenance metadata and OIDC trusted publishing hardening for npm and PyPI release paths.

- Updated dependencies [[`6a89858`](https://github.com/PlawIO/veto/commit/6a89858ce5ec41d1e586cc487465e7f4826ff683), [`a9cd6c6`](https://github.com/PlawIO/veto/commit/a9cd6c6b8e86b9835791476b240cb1f4cda998fc), [`b156da6`](https://github.com/PlawIO/veto/commit/b156da62eb8d7a2acb895d69e6dd5e891c9c2d67), [`7fc7d94`](https://github.com/PlawIO/veto/commit/7fc7d94a7d592ffb728c8ea265fb6a723bc88393)]:
  - veto-sdk@2.13.0
  - veto-receipt-protocol@0.2.2

## 1.17.1

### Patch Changes

- Updated dependencies []:
  - veto-sdk@2.12.1

## 1.17.0

### Minor Changes

- [#238](https://github.com/PlawIO/veto/pull/238) [`e1b1d9d`](https://github.com/PlawIO/veto/commit/e1b1d9dea04360753c7b00c7bdd242223aeb9dd7) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add universal decision receipt export, verification, and local MCP gateway receipt flows across the SDKs.

### Patch Changes

- Updated dependencies [[`e1b1d9d`](https://github.com/PlawIO/veto/commit/e1b1d9dea04360753c7b00c7bdd242223aeb9dd7)]:
  - veto-sdk@2.12.0

## 1.16.26

### Patch Changes

- Updated dependencies [[`77d832e`](https://github.com/PlawIO/veto/commit/77d832e1e844840e076cd2e5378cc27eb388874f)]:
  - veto-sdk@2.11.0

## 1.16.25

### Patch Changes

- Updated dependencies [[`3807c5a`](https://github.com/PlawIO/veto/commit/3807c5a2b27087ce5fdb6d2b24b239a8519ed590)]:
  - veto-sdk@2.10.0

## 1.16.24

### Patch Changes

- Updated dependencies [[`40f37e9`](https://github.com/PlawIO/veto/commit/40f37e9cb724832c5fd6cf94253a5c72913ea400)]:
  - veto-sdk@2.9.3

## 1.16.23

### Patch Changes

- Updated dependencies [[`4d835c3`](https://github.com/PlawIO/veto/commit/4d835c34f1046b9d5ee3118257a55422d99e005a)]:
  - veto-sdk@2.9.2

## 1.16.22

### Patch Changes

- Updated dependencies [[`c2acd1f`](https://github.com/PlawIO/veto/commit/c2acd1f1f198439bc51827ce3f1c0c4679913d47)]:
  - veto-sdk@2.9.1

## 1.16.21

### Patch Changes

- Updated dependencies [[`3e46d8b`](https://github.com/PlawIO/veto/commit/3e46d8bfd7f8c61e96779490d037d08ba89463a9)]:
  - veto-sdk@2.9.0

## 1.16.20

### Patch Changes

- [#220](https://github.com/PlawIO/veto/pull/220) [`b758b06`](https://github.com/PlawIO/veto/commit/b758b06b71f051f7cca1429c01179d898fef88d7) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Update CLI and SDK docs to use the owned `veto-cli` package form while the unscoped `veto` npm name is externally owned.

- Updated dependencies [[`b758b06`](https://github.com/PlawIO/veto/commit/b758b06b71f051f7cca1429c01179d898fef88d7)]:
  - veto-sdk@2.8.6

## 1.16.19

### Patch Changes

- [#218](https://github.com/PlawIO/veto/pull/218) [`2568739`](https://github.com/PlawIO/veto/commit/2568739c10cb71caca2a222bb1092ec1acc53242) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Make policy-as-prose generation keyless by default with local deterministic fallback warnings, and route `veto compile` through the shared generation stack unless legacy providers are explicitly configured.

- Updated dependencies [[`2568739`](https://github.com/PlawIO/veto/commit/2568739c10cb71caca2a222bb1092ec1acc53242)]:
  - veto-sdk@2.8.5

## 1.16.18

### Patch Changes

- [#216](https://github.com/PlawIO/veto/pull/216) [`61fdae9`](https://github.com/PlawIO/veto/commit/61fdae9c27cd676187e40dcfcc384725220a850e) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add installer commands for Claude Code, Cursor, and Codex integrations, plus the standalone `veto-mcp-proxy` binary for MCP clients.

- Updated dependencies [[`61fdae9`](https://github.com/PlawIO/veto/commit/61fdae9c27cd676187e40dcfcc384725220a850e)]:
  - veto-sdk@2.8.4

## 1.16.17

### Patch Changes

- [#214](https://github.com/PlawIO/veto/pull/214) [`d8994fb`](https://github.com/PlawIO/veto/commit/d8994fb1f11a03a2917c7943be6570409abba273) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add the canonical `veto` npm CLI package for `npx veto init`, keep existing CLI bins as compatibility paths, and update public local-only docs and reviewer compose defaults.

- Updated dependencies [[`d8994fb`](https://github.com/PlawIO/veto/commit/d8994fb1f11a03a2917c7943be6570409abba273)]:
  - veto-sdk@2.8.3

## 1.16.16

### Patch Changes

- [#208](https://github.com/PlawIO/veto/pull/208) [`1723ee1`](https://github.com/PlawIO/veto/commit/1723ee1b9c1d53af62952ae2d1b705f9ead1ddfe) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Normalize first-party package metadata to Apache-2.0 and update package descriptions toward policy-runtime/tool-call governance wording.

- Updated dependencies [[`1723ee1`](https://github.com/PlawIO/veto/commit/1723ee1b9c1d53af62952ae2d1b705f9ead1ddfe), [`1723ee1`](https://github.com/PlawIO/veto/commit/1723ee1b9c1d53af62952ae2d1b705f9ead1ddfe)]:
  - veto-sdk@2.8.2

## 1.16.15

### Patch Changes

- Updated dependencies [[`8ac71d8`](https://github.com/PlawIO/veto/commit/8ac71d810707cbd8c34e6fbee67567656340ce5a), [`bbb69ca`](https://github.com/PlawIO/veto/commit/bbb69ca768ec1a8297acb507afba68e6edf9390e), [`0f84e26`](https://github.com/PlawIO/veto/commit/0f84e2631a28f8dd4b25db90602fd5635bef6d1a), [`ac02f5d`](https://github.com/PlawIO/veto/commit/ac02f5d6ba716742d0f503b326469e304a702259), [`e248124`](https://github.com/PlawIO/veto/commit/e248124b0f358797e1b10f5d9f1cedbf0db9206c), [`b910716`](https://github.com/PlawIO/veto/commit/b910716ba8e66a4e23d9cb82254a645426c07d65), [`959f91c`](https://github.com/PlawIO/veto/commit/959f91c4fe1b8b253c2bfa0134725587e42f50e6)]:
  - veto-sdk@2.8.1

## 1.16.14

### Patch Changes

- Updated dependencies [[`04e6fe3`](https://github.com/PlawIO/veto/commit/04e6fe3a7c4a36bfac92cdf4a02aa82318d05ef8)]:
  - veto-sdk@2.8.0

## 1.16.13

### Patch Changes

- Updated dependencies [[`da432af`](https://github.com/PlawIO/veto/commit/da432afe7de659bad31a2686760030a5c4c76149)]:
  - veto-sdk@2.7.0

## 1.16.12

### Patch Changes

- Updated dependencies [[`be3a38b`](https://github.com/PlawIO/veto/commit/be3a38b874ba3664d83157d5a64ebe1414b63e99)]:
  - veto-sdk@2.6.0

## 1.16.11

### Patch Changes

- Updated dependencies [[`c76d142`](https://github.com/PlawIO/veto/commit/c76d142d8273a0a3ea526847c8ed71ebe29c0717), [`95c6f1e`](https://github.com/PlawIO/veto/commit/95c6f1eab3e203343a51731ada996c1140cc1bb1)]:
  - veto-sdk@2.5.1

## 1.16.10

### Patch Changes

- Updated dependencies [[`3d9c1ec`](https://github.com/PlawIO/veto/commit/3d9c1ec2381d7fb201d636a0715eeb5337d2a162), [`dfa6240`](https://github.com/PlawIO/veto/commit/dfa6240f8d932473bc9c5e4d2c748811c4f6881d), [`15843f1`](https://github.com/PlawIO/veto/commit/15843f13d29fab6eee27353637b369049632e497)]:
  - veto-sdk@2.5.0

## 1.16.9

### Patch Changes

- Updated dependencies [[`c38f704`](https://github.com/PlawIO/veto/commit/c38f70449c598efab837964b9a084a1993788c8c), [`82549f9`](https://github.com/PlawIO/veto/commit/82549f98f8765e9fb16ddbbc4fdf87ba9cb8d2f7)]:
  - veto-sdk@2.4.0

## 1.16.8

### Patch Changes

- Updated dependencies [[`8c5e643`](https://github.com/PlawIO/veto/commit/8c5e643f7090edeb387ac1d50156d9cac044f20e), [`0e102a8`](https://github.com/PlawIO/veto/commit/0e102a8e1deae477aed8ba78476f486a806959e6)]:
  - veto-sdk@2.3.0

## 1.16.7

### Patch Changes

- Updated dependencies [[`daa2464`](https://github.com/PlawIO/veto/commit/daa2464ca26481ffc2d7bd98864385f75d428286)]:
  - veto-sdk@2.2.1

## 1.16.6

### Patch Changes

- Updated dependencies [[`f2d8948`](https://github.com/PlawIO/veto/commit/f2d89482af05ee0da186d0a4eaa527a4b9f4f0d0)]:
  - veto-sdk@2.2.0

## 1.16.5

### Patch Changes

- Updated dependencies [[`f606cde`](https://github.com/PlawIO/veto/commit/f606cdef590530e989b9cdebaa0f22b632a854ac)]:
  - veto-sdk@2.1.1

## 1.16.4

### Patch Changes

- Updated dependencies [[`7207342`](https://github.com/PlawIO/veto/commit/720734208c5b8a783e461a253691aded148dcba6)]:
  - veto-sdk@2.1.0

## 1.16.3

### Patch Changes

- Updated dependencies [[`0a2873e`](https://github.com/PlawIO/veto/commit/0a2873e4e89c9ca3bd910341dd50657154fedaa3), [`d2f4c12`](https://github.com/PlawIO/veto/commit/d2f4c121ebd8e1839087f05464f7ce9972fbd577)]:
  - veto-sdk@2.0.0

## 1.16.2

### Patch Changes

- [#146](https://github.com/VulnZap/veto/pull/146) [`69af93e`](https://github.com/VulnZap/veto/commit/69af93e47886394a92f6000a1ab4585b00d0fd94) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add MCP gateway CLI commands (`veto mcp serve`, `veto mcp doctor`, `veto mcp init`) and harden transport, URL, and API key validation for safer defaults.

- Updated dependencies [[`69af93e`](https://github.com/VulnZap/veto/commit/69af93e47886394a92f6000a1ab4585b00d0fd94)]:
  - veto-sdk@1.17.0

## 1.16.1

### Patch Changes

- [#144](https://github.com/VulnZap/veto/pull/144) [`1f4eca1`](https://github.com/VulnZap/veto/commit/1f4eca107a62d7fe1a2490e149d45c1ab8a95513) Thanks [@yazcaleb](https://github.com/yazcaleb)! - fix(cli): lazy-load Studio renderers so Ink import failures fall back to ANSI instead of crashing on startup (for example on Node 22.12).

- Updated dependencies [[`1f4eca1`](https://github.com/VulnZap/veto/commit/1f4eca107a62d7fe1a2490e149d45c1ab8a95513)]:
  - veto-sdk@1.16.1

## 1.16.0

### Minor Changes

- [#142](https://github.com/VulnZap/veto/pull/142) [`e0b1fdc`](https://github.com/VulnZap/veto/commit/e0b1fdc1a26c627cf8736b79ca8d83a60dfdead0) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Launch unified CLI foundations with a new canonical `veto-cli` package, Ink-first Studio runtime on Node, and first-class headless commands.

  Highlights:

  - add shared CLI runner used by both `veto-cli` and `veto-sdk` compatibility path
  - make Studio default for `veto`, `veto studio`, `veto repl`, with `--legacy` support
  - add headless command suite (`policy generate|apply`, `guard check`, `cloud *`, `doctor`)
  - add renderer preference support for `ink` and improved fallback behavior
  - tighten generation behavior (no silent template fallback by default)

### Patch Changes

- Updated dependencies [[`e0b1fdc`](https://github.com/VulnZap/veto/commit/e0b1fdc1a26c627cf8736b79ca8d83a60dfdead0)]:
  - veto-sdk@1.16.0
