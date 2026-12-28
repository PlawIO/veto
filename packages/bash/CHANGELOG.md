# veto-bash

## 0.2.4

### Patch Changes

- [#274](https://github.com/PlawIO/veto/pull/274) [`fbd1cb8`](https://github.com/PlawIO/veto/commit/fbd1cb8aa999d6f13bfaf78973626ab2918c6839) Thanks [@yazcaleb](https://github.com/yazcaleb)! - `veto-bash mcp serve` now works with MCP clients. They send one message per line, but the server waited for a `Content-Length` header and never answered. `veto-bash mcp init` now prints a config that uses the rules in your project and needs no API key.

- [#275](https://github.com/PlawIO/veto/pull/275) [`66de379`](https://github.com/PlawIO/veto/commit/66de379c5a160ec98126a421d6a8f574e5b01530) Thanks [@yazcaleb](https://github.com/yazcaleb)! - The package's page says in plain words what it does and what it doesn't.

## 0.2.3

### Patch Changes

- `veto-bash` applies a changed local rule to the next command. Before, a command it had just allowed or blocked kept that answer for up to a minute.

- `veto-bash` checks the command that bash really runs, in whatever order its options come, and a startup file passed with `--rcfile` or `--init-file`. Before, `bash -c -e "COMMAND"` got a blocked command past it. A rule that blocks the scripts in a folder now also matches one started as `./jobs/run.sh`. With an API key it now asks Veto Cloud about every command, so limits on repeated calls and an emergency stop take effect right away. To reuse cloud's answers as before, pass `--cache-ttl 60`.

- `veto-bash` runs after `npm install`. Before, its native program was packed without permission to run, so every command failed with `EACCES`.

- `veto-bash` now refuses every command when it can't use your local rules, and says which file to fix. This covers a missing or empty rules folder, a file it can't read, and a rule for `bash` with an action, operator, pattern or field it doesn't support. Before, it often ran the command. If you want no local rules, add a file with `version: "1.0"` and `rules: []`.

  With `mode: log` or `mode: shadow` it prints the problem and runs the command. A file it couldn't read used to stop every command there. Rules it can use still stop commands in every mode, as before, and now catch more: it reads rule files behind a link, ignores capitals like the SDKs do, and applies `not_equals` and `not_in` when the field is missing.

- [#256](https://github.com/PlawIO/veto/pull/256) [`6c1565f`](https://github.com/PlawIO/veto/commit/6c1565fb9d0a7747a19f3d7db06532858a019192) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Preserve CLI command entries when publishing with npm 11.

## 0.2.2

### Patch Changes

- [#243](https://github.com/PlawIO/veto/pull/243) [`7fc7d94`](https://github.com/PlawIO/veto/commit/7fc7d94a7d592ffb728c8ea265fb6a723bc88393) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Add release provenance metadata and OIDC trusted publishing hardening for npm and PyPI release paths.

## 0.2.1

### Patch Changes

- [#208](https://github.com/PlawIO/veto/pull/208) [`1723ee1`](https://github.com/PlawIO/veto/commit/1723ee1b9c1d53af62952ae2d1b705f9ead1ddfe) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Normalize first-party package metadata to Apache-2.0 and update package descriptions toward policy-runtime/tool-call governance wording.

## 0.2.0

### Minor Changes

- [#178](https://github.com/PlawIO/veto/pull/178) [`00cfb5e`](https://github.com/PlawIO/veto/commit/00cfb5e76465b05c7627ea260ff0641497bd0d24) Thanks [@yazcaleb](https://github.com/yazcaleb)! - Re-scope `veto-bash` to a Rust-first guarded bash runtime with native hot-path bash shadowing, local deterministic policy evaluation, SWR cloud policy cache refresh, approval polling, audit spooling, and MCP `serve` / `init` support.
