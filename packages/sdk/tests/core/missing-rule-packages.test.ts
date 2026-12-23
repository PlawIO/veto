import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { parse as parseYaml } from 'yaml';

const CONFIG = 'version: "1.0"\nmode: strict\nvalidation:\n  mode: local\nlogging:\n  level: silent\n';
const RULES = `version: "1.0"
rules:
  - id: block-large-transfers
    name: Block transfers over $1,000
    action: block
    tools: [transfer_funds]
    conditions:
      - field: arguments.amount
        operator: greater_than
        value: 1000
`;

let root = '';
let previousCwd = '';

function writeProject(): void {
  const rulesDir = join(root, 'veto', 'rules');
  mkdirSync(rulesDir, { recursive: true });
  writeFileSync(join(root, 'veto', 'veto.config.yaml'), CONFIG);
  writeFileSync(join(rulesDir, 'transfers.yaml'), RULES);
  writeFileSync(join(rulesDir, 'more-transfers.yaml'), RULES);
}

describe('packages Veto needs to read rule files', () => {
  beforeEach(() => {
    root = mkdtempSync(join(tmpdir(), 'veto-missing-packages-'));
    previousCwd = process.cwd();
    process.chdir(root);
    vi.resetModules();
  });

  afterEach(() => {
    process.chdir(previousCwd);
    rmSync(root, { recursive: true, force: true });
    vi.doUnmock('yaml');
    vi.doUnmock('node:module');
    vi.resetModules();
  });

  function hideAjv(): void {
    vi.doMock('node:module', async (importOriginal) => {
      const original = await importOriginal<typeof import('node:module')>();
      return {
        ...original,
        createRequire: (from: string | URL) => {
          const load = original.createRequire(from);
          return (id: string) => {
            if (id.startsWith('ajv')) {
              throw Object.assign(new Error(`Cannot find module '${id}'`), { code: 'MODULE_NOT_FOUND' });
            }
            return load(id);
          };
        },
      };
    });
  }

  it('does not need ajv to check and enforce rule files', async () => {
    writeProject();
    hideAjv();
    const { Veto } = await import('../../src/core/veto.js');

    const veto = await Veto.init();

    expect((await veto.guard('transfer_funds', { amount: 12000 })).ruleId).toBe('block-large-transfers');
    expect((await veto.guard('transfer_funds', { amount: 1 })).decision).toBe('allow');
  });

  it('makes the validators in veto-sdk/rules refuse and name ajv when it is not installed', async () => {
    writeProject();
    hideAjv();
    const { ExpressionValidator } = await import('../../src/rules/index.js');
    const validator = new ExpressionValidator({
      config: { rulesDir: join(root, 'veto', 'rules'), yamlParser: parseYaml },
      logger: { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() },
    });

    const result = await validator.validate({
      toolName: 'transfer_funds',
      arguments: { amount: 1 },
      callId: 'call_1',
      timestamp: new Date(),
      callHistory: [],
    });

    expect(result.decision).toBe('deny');
    expect(result.reason).toMatch(/npm install ajv/);
  });

  it('fails at startup and names yaml when it is not installed', async () => {
    writeProject();
    vi.doMock('yaml', () => { throw new Error("Cannot find package 'yaml'"); });
    const { Veto } = await import('../../src/core/veto.js');

    await expect(Veto.init()).rejects.toThrow(/npm install yaml/);
  });

  it('does not need yaml when there is nothing to read', async () => {
    vi.doMock('yaml', () => { throw new Error("Cannot find package 'yaml'"); });
    const { Veto } = await import('../../src/core/veto.js');

    await expect(Veto.init({ apiKey: 'veto_test', logLevel: 'silent' })).resolves.toBeInstanceOf(Veto);
  });
});
