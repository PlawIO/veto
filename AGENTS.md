# AGENTS.md

Veto checks every tool call an AI agent makes against rules the user writes. It runs in the user's own code, in TypeScript and Python, without an account. It's free and open source. Say it in those words, and don't promise what the code doesn't do.

## Where things are

| Folder                                         | What's in it                                                                                  |
| ---------------------------------------------- | --------------------------------------------------------------------------------------------- |
| [`packages/sdk`](./packages/sdk)               | `veto-sdk` for TypeScript, and the code behind the `veto` command                             |
| [`packages/sdk-python`](./packages/sdk-python) | `veto` for Python                                                                             |
| [`packages/cli`](./packages/cli)               | `veto-cli`, a thin package around that command. See its [AGENTS.md](./packages/cli/AGENTS.md) |
| [`conformance`](./conformance)                 | Cases that both languages have to answer the same way                                         |

The docs at https://docs.veto.so are in another repository.

## Commands

```bash
pnpm install
pnpm build
pnpm test
pnpm typecheck
pnpm lint
pnpm dev:sdk          # rebuild the SDK while you work
pnpm dev:cli          # the same for the CLI
pnpm changeset        # needed for every change to a published package
```

## Code style

- **TypeScript ESM**: use `.js` extensions in imports (`import { x } from './foo.js'`)
- **Types**: explicit parameter and return types, `import type` for types
- **Names**: camelCase for functions and variables, PascalCase for types and classes, UPPER_SNAKE for constants
- **Errors**: throw typed errors, such as `ToolCallDeniedError` or `RuleSchemaError`. Never call `process.exit()` in a library
- **Tests**: Vitest with `describe`, `it` and `expect` for TypeScript, pytest for Python
- **When Veto can't check a call, it refuses it.** Don't add a path that lets a call through because something failed

## Releases

1. Add a changeset with `pnpm changeset`.
2. After the merge to `master`, a bot opens or updates the pull request "chore: release packages".
3. Merging that one publishes to npm and PyPI.

[Release supply chain](./docs/release-supply-chain.md) has the details.
