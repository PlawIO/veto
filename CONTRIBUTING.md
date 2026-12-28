# Contributing to Veto

Thanks for helping. This page takes you from an idea to a merged pull request.

For a bigger change, [open an issue](https://github.com/PlawIO/veto/issues/new/choose) first, so nobody does the work twice.

## Set up

You need Node.js 20 or later and pnpm 9.

```bash
git clone https://github.com/PlawIO/veto.git
cd veto
pnpm install
pnpm build
pnpm test
```

| Folder                                 | What's in it                                                      |
| -------------------------------------- | ----------------------------------------------------------------- |
| `packages/sdk`                         | `veto-sdk` for TypeScript, and the code behind the `veto` command |
| `packages/sdk-python`                  | `veto` for Python                                                 |
| `packages/cli`                         | `veto-cli`, which publishes the command                           |
| `packages/create-veto-app`             | The starter app                                                   |
| `packages/bash` and `crates/veto-bash` | `veto-bash`                                                       |
| `conformance`                          | Cases that TypeScript and Python have to answer the same way      |

## Make a change

1. Make a branch, such as `feat/sdk/your-feature` or `fix/cli/your-fix`.
2. Change the code. `pnpm dev:sdk` and `pnpm dev:cli` rebuild while you work.
3. Add a test that fails without your change.
4. If your change affects a published package, run `pnpm changeset`. Pick `patch` for a fix, `minor` for something new and `major` for something that breaks existing code. Write one sentence for the people who use it.
5. Run the checks:

```bash
pnpm lint
pnpm build
pnpm typecheck
pnpm test
```

For Python:

```bash
cd packages/sdk-python
pip install -e ".[dev]"
pytest
ruff check veto
mypy veto --ignore-missing-imports
```

If Veto behaves differently in one language after your change, change the other one too, or say in the pull request why not.

## Open a pull request

- Start the title with `feat:`, `fix:`, `docs:` or `chore:`.
- Name the issue it closes, as in `Fixes #123`.
- The first time, a bot asks you to sign the [Contributor License Agreement](CLA.md). You reply with one line, and only once.

After the merge, your changeset goes into a release pull request. When that's merged, npm and PyPI get the new version.

## Code style

- In TypeScript imports, write the `.js` ending.
- Give parameters and return values a type. Use `import type` for types.
- Throw an error with a type. Never call `process.exit()` in a library.

## Questions

[Open an issue](https://github.com/PlawIO/veto/issues/new/choose). If you found a way past a rule, [report it privately](SECURITY.md) instead.
