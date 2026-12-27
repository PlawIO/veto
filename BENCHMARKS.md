# Benchmarks

Veto checks a call in the same process as your agent, right before the tool runs. That adds less than a millisecond, even with 100 rules:

| A call through `protect()` with 100 rules | Half take less than | 99 of 100 take less than |
| ----------------------------------------- | ------------------: | -----------------------: |
| TypeScript                                |              0.3 ms |                   0.6 ms |
| Python                                    |              0.5 ms |                   0.8 ms |

Measured on December 28, 2026 on a cloud machine with four CPUs (x86-64 Linux, Node.js 24, Python 3.12), with `veto-sdk` 2.16.0 and `veto` 0.19.1. The tool itself did nothing. A rule that asks a person or a model takes as long as the answer does.

## What every pull request measures

`benchmark/run.mjs` times only the part that compares a call with your rules, once with one rule and once with 100. The 100 come from the packs `coding-agent`, `financial` and `crypto-trading`, and only the last one matches, so Veto has to look at all of them.

The run fails when the slowest 1 in 100 checks take over 10% longer than the numbers saved in `benchmark/baselines`. To try it:

```bash
pnpm install
pnpm --filter veto-sdk... build
node benchmark/run.mjs
```

`--mode=full` makes a million checks instead of 50,000.
