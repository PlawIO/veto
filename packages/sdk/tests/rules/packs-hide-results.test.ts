import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { parse as parseYaml } from 'yaml';
import { afterEach, describe, expect, it } from 'vitest';
import { Veto } from '../../src/core/veto.js';

const FIXTURE = join(import.meta.dirname, '..', '..', '..', '..', 'conformance', 'fixtures', 'policy-packs', 'results.yaml');

interface Case {
  pack: string;
  tool: string;
  result: unknown;
  expected: unknown;
}

const cases = parseYaml(readFileSync(FIXTURE, 'utf-8')) as Case[];
const folders: string[] = [];

async function extend(pack: string): Promise<Veto> {
  const folder = mkdtempSync(join(tmpdir(), 'veto-pack-results-'));
  folders.push(folder);
  mkdirSync(join(folder, 'rules'));
  writeFileSync(join(folder, 'veto.config.yaml'), 'version: "1.0"\nmode: strict\nvalidation:\n  mode: local\nlogging:\n  level: silent\n');
  writeFileSync(join(folder, 'rules', 'pack.yaml'), `version: "1.0"\nextends: "@veto/${pack}"\n`);
  return Veto.init({ configDir: folder });
}

describe('what a pack hides in results', () => {
  afterEach(() => {
    for (const folder of folders.splice(0)) rmSync(folder, { recursive: true, force: true });
  });

  it.each(cases)('$pack leaves $expected', async ({ pack, tool, result, expected }) => {
    const veto = await extend(pack);

    expect(veto.validateOutput(tool, result)).toMatchObject({ decision: 'allow', output: expected });
  });

  it('data-access leaves the results of tools it does not list alone', async () => {
    const veto = await extend('data-access');

    expect(veto.validateOutput('list_contacts', 'ann@example.com').output).toBe('ann@example.com');
  });

  it.each([
    ['sk-', 'proj-'],
    ['sk-', 'ant-api03-'],
    ['sk_', 'live_'],
    ['ghp', '_'],
    ['github', '_pat_'],
    ['xoxb', '-'],
    ['AIza', 'Sy'],
  ])('soc2-lite hides a key that starts with %s%s', async (...start) => {
    const veto = await extend('soc2-lite');
    const key = [...start, 'a1B2'.repeat(12)].join('');

    expect(veto.validateOutput('read_file', `Use ${key} for now.`).output).toBe('Use [REDACTED_SECRET] for now.');
  });
});
