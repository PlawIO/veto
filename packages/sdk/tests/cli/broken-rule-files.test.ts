import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { diff } from '../../src/cli/diff.js';
import { createReplSessionContext, executeReplInput } from '../../src/cli/index.js';
import { formatStartupBanner } from '../../src/cli/repl.js';
import { replay } from '../../src/cli/replay.js';
import { runTests } from '../../src/testing/runner.js';

const TRANSFERS = `version: "1.0"
rules:
  - id: block-large-transfers
    name: Block transfers over $1,000
    action: block
    tools: [transfer_funds]
    conditions:
      - { field: arguments.amount, operator: greater_than, value: 1000 }
`;

const DELETES = `version: "1.0"
rules:
  - { id: block-deletes, name: Block deletes, action: block, tools: [delete_file] }
`;

let root = '';

function write(relativePath: string, content: string): string {
  const path = join(root, relativePath);
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, content);
  return path;
}

beforeEach(() => {
  root = mkdtempSync(join(tmpdir(), 'veto-broken-files-'));
  write('veto/rules/deletes.yaml', DELETES);
  write('tests.yaml', `suite: transfers
tests:
  - id: large-transfer
    tool: transfer_funds
    arguments: { amount: 12000 }
    expect: { decision: allow }
`);
  write('calls.jsonl', '{"tool":"transfer_funds","arguments":{"amount":12000},"timestamp":"2026-12-23T10:00:00Z"}\n');
});

afterEach(() => {
  rmSync(root, { recursive: true, force: true });
  vi.restoreAllMocks();
});

const testPolicy = (policyPath: string) =>
  runTests({ fixturesPath: join(root, 'tests.yaml'), policyPath, quiet: true });

describe.each<[string, string, RegExp]>([
  ['has no version', TRANSFERS.replace('version: "1.0"\n', ''), /transfers\.yaml.*version/s],
  ['has a limit in quotes', TRANSFERS.replace('value: 1000', 'value: "1000"'), /"block-large-transfers".*must be a number/],
  ['sets a budget Veto does not apply', `${TRANSFERS}sessionConstraints:\n  maxCalls: 1\n`, /transfers\.yaml: "sessionConstraints" does nothing/],
])('one of two rule files %s', (_title, content, says) => {
  let vetoDir = '';

  beforeEach(() => {
    write('veto/rules/transfers.yaml', content);
    vetoDir = join(root, 'veto');
  });

  it.each(['veto', 'veto/rules', 'veto/rules/transfers.yaml'])('veto test stops, given %s', async (path) => {
    const result = await testPolicy(join(root, path));

    expect(result.total).toBe(0);
    expect(result.loadErrors).toEqual([expect.stringMatching(path.endsWith('.yaml') ? /version|number|does nothing/ : says)]);
  });

  it('veto replay stops', async () => {
    const result = await replay({ policy: vetoDir, log: join(root, 'calls.jsonl'), quiet: true });

    expect(result.success).toBe(false);
    expect(result.errors).toEqual([expect.stringMatching(says)]);
  });

  it.each(['old', 'new'])('veto diff stops when it is the %s version', async (side) => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    write('fixed/transfers.yaml', TRANSFERS);
    const fixed = join(root, 'fixed');
    const broken = join(vetoDir, 'rules');
    const result = await diff({
      directory: root,
      quiet: true,
      ...(side === 'old' ? { old: broken, new: fixed } : { old: fixed, new: broken }),
    });

    expect(result.success).toBe(false);
    expect(result.errors).toEqual([expect.stringMatching(says)]);
  });

  it('veto repl says so at startup and refuses calls until the file is fixed', async () => {
    const context = await createReplSessionContext(root);
    const banner = formatStartupBanner('1.0.0', context).join('\n');
    expect(banner).toMatch(says);
    expect(banner).toMatch(/refuses every tool call until this is fixed/);

    for (const call of ['transfer_funds({"amount":12000})', 'get_balance({})']) {
      const refused = await executeReplInput(`/test ${call}`, context);
      expect(refused.lines.join('\n')).toMatch(/DENIED/);
      expect(refused.lines.join('\n')).toMatch(says);
    }
    expect((await executeReplInput('/test-suite', context)).ok).toBe(false);

    write('veto/rules/transfers.yaml', TRANSFERS);
    await executeReplInput('/clear', context);
    expect((await executeReplInput('/test get_balance({})', context)).ok).toBe(true);
    expect((await executeReplInput('/test transfer_funds({"amount":12000})', context)).ok).toBe(false);
  });
});

describe('rule files that work', () => {
  it.each(['veto', 'veto/rules', 'veto/rules/transfers.yaml'])('veto test uses them, given %s', async (path) => {
    write('veto/rules/transfers.yaml', TRANSFERS);
    const result = await testPolicy(join(root, path));

    expect(result.loadErrors ?? []).toEqual([]);
    expect(result.results).toEqual([expect.objectContaining({ passed: false, actual: expect.objectContaining({ decision: 'deny' }) })]);
  });

  it('veto test finds the rules folder the config names', async () => {
    write('veto/veto.config.yaml', 'version: "1.0"\nrules:\n  directory: ./policies\n');
    write('veto/policies/transfers.yaml', TRANSFERS);
    const result = await testPolicy(join(root, 'veto'));

    expect(result.results).toEqual([expect.objectContaining({ passed: false, actual: expect.objectContaining({ decision: 'deny' }) })]);
  });

  it('veto test stops when the config cannot be read', async () => {
    write('veto/veto.config.yaml', 'mode: strict\n   bad: [\n');
    const result = await testPolicy(join(root, 'veto'));

    expect(result.loadErrors).toEqual([expect.stringMatching(/veto\.config\.yaml/)]);
  });
});
