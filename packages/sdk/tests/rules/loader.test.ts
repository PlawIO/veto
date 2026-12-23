import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { parse as parseYaml } from 'yaml';
import { ExpressionValidator } from '../../src/rules/expression-validator.js';
import { RuleLoader } from '../../src/rules/loader.js';
import { RuleValidator } from '../../src/rules/rule-validator.js';
import type { Rule } from '../../src/rules/types.js';
import type { ValidationContext } from '../../src/types/config.js';

const VALID = `version: "1.0"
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

let rulesDir = '';

function createLogger() {
  return { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() };
}

function call(toolName: string, args: Record<string, unknown> = {}): ValidationContext {
  return { toolName, arguments: args, callId: 'call_1', timestamp: new Date(), callHistory: [] };
}

function write(name: string, content: string): string {
  const path = join(rulesDir, name);
  writeFileSync(path, content);
  return path;
}

function createLoader() {
  const logger = createLogger();
  const loader = new RuleLoader({ logger });
  loader.setYamlParser(parseYaml);
  return { loader, logger };
}

const validators = {
  ExpressionValidator: (logger = createLogger()) => new ExpressionValidator({
    config: { rulesDir, yamlParser: parseYaml },
    logger,
  }),
  RuleValidator: (logger = createLogger()) => new RuleValidator({
    config: { rulesDir, yamlParser: parseYaml, api: { baseUrl: 'http://localhost:9' } },
    logger,
  }),
};

beforeEach(() => {
  rulesDir = mkdtempSync(join(tmpdir(), 'veto-loader-'));
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
    decision: 'pass',
    should_pass_weight: 1,
    should_block_weight: 0,
    reasoning: 'fine',
  }))));
});

afterEach(() => {
  rmSync(rulesDir, { recursive: true, force: true });
  vi.unstubAllGlobals();
});

describe.each(Object.entries(validators))('%s', (_name, create) => {
  it.each<[string, () => void, RegExp]>([
    ['the folder is missing', () => rmSync(rulesDir, { recursive: true }), /does not exist/],
    ['the folder is empty', () => {}, /does not contain policy YAML files/],
    ['a file has no version', () => { write('transfers.yaml', VALID.replace('version: "1.0"\n', '')); }, /transfers\.yaml.*version/s],
    ['a file is broken YAML', () => { write('transfers.yaml', '{{not yaml'); }, /transfers\.yaml/],
    ['a file is empty', () => { write('transfers.yaml', ''); }, /transfers\.yaml: There are no rules in this file/],
    ['a file has an unknown action', () => { write('transfers.yaml', VALID.replace('action: block', 'action: deny')); }, /transfers\.yaml/],
    [
      'a pack is extended by a rule without its dash',
      () => { write('transfers.yaml', 'version: "1.0"\nextends: "@veto/coding-agent"\nrules:\n  id: a\n  name: A\n  action: block\n'); },
      /transfers\.yaml: "rules" must be a list/,
    ],
    [
      'a file sets a limit Veto does not apply',
      () => { write('transfers.yaml', `${VALID}sessionConstraints:\n  maxCalls: 1\n`); },
      /transfers\.yaml: "sessionConstraints" does nothing/,
    ],
    [
      'one of two files is broken',
      () => { write('a.yaml', VALID); write('transfers.yaml', 'rules: []\n'); },
      /transfers\.yaml/,
    ],
  ])('refuses every call when %s, and logs it', async (_title, arrange, says) => {
    arrange();
    const logger = createLogger();
    const validator = create(logger);

    for (const toolName of ['transfer_funds', 'a_tool_no_rule_mentions']) {
      const result = await validator.validate(call(toolName, { amount: 12000 }));
      expect(result.decision).toBe('deny');
      expect(result.reason).toMatch(says);
    }
    expect(fetch).not.toHaveBeenCalled();
    expect(logger.error.mock.calls.flat().join('\n')).toMatch(says);
  });

  it('refuses when it has a folder and no YAML parser to read it with', async () => {
    write('transfers.yaml', VALID);
    const config = { rulesDir, api: { baseUrl: 'http://localhost:9' } };
    const validator = create === validators.RuleValidator
      ? new RuleValidator({ config, logger: createLogger() })
      : new ExpressionValidator({ config, logger: createLogger() });

    const result = await validator.validate(call('transfer_funds', { amount: 12000 }));
    expect(result.decision).toBe('deny');
    expect(result.reason).toMatch(/No YAML parser provided/);
  });

  it('works again after the file is fixed and reloaded', async () => {
    const path = write('transfers.yaml', VALID.replace('version: "1.0"\n', ''));
    const validator = create();
    expect((await validator.validate(call('get_balance'))).decision).toBe('deny');

    writeFileSync(path, VALID);
    validator.getRuleLoader().reload();

    expect((await validator.validate(call('get_balance'))).decision).toBe('allow');
  });
});

describe('ExpressionValidator', () => {
  const rule: Rule = {
    id: 'large-transfers',
    name: 'Large transfers',
    action: 'block',
    tools: ['transfer_funds'],
    conditions: [{ field: 'arguments.amount', operator: 'greater_than', value: 1000 }],
  };

  it('enforces the rule files it can use', async () => {
    write('transfers.yaml', VALID);
    const validator = validators.ExpressionValidator();

    expect((await validator.validate(call('transfer_funds', { amount: 12000 }))).decision).toBe('deny');
    expect((await validator.validate(call('transfer_funds', { amount: 10 }))).decision).toBe('allow');
    expect((await validator.validate(call('delete_file'))).decision).toBe('allow');
  });

  it('refuses every call when a rule added in code cannot be applied', async () => {
    const logger = createLogger();
    const validator = new ExpressionValidator({ config: {}, logger });
    validator.addRules([{ ...rule, conditions: [{ field: 'arguments.amount', operator: 'greater_than', value: '1000' }] }]);

    const result = await validator.validate(call('get_balance'));
    expect(result.decision).toBe('deny');
    expect(result.reason).toMatch(/large-transfers.*number/);
    expect(logger.error).toHaveBeenCalledWith(expect.stringMatching(/large-transfers.*number/));
  });

  it.each(['require_approval', 'require_payment'] as const)('refuses a call that matches a %s rule', async (action) => {
    const validator = new ExpressionValidator({ config: {}, logger: createLogger() });
    validator.addRules([{ ...rule, action }]);

    expect((await validator.validate(call('transfer_funds', { amount: 12000 }))).decision).toBe('deny');
    expect((await validator.validate(call('transfer_funds', { amount: 10 }))).decision).toBe('allow');
  });
});

describe('RuleLoader', () => {
  it('names the file when strict loading fails', () => {
    write('transfers.yaml', 'rules: []\n');

    expect(() => createLoader().loader.loadFromDirectory(rulesDir, true, true)).toThrow(/transfers\.yaml/);
  });

  it('applies the rules of a single file', () => {
    const { loader } = createLoader();
    loader.loadFromFile(write('transfers.yaml', VALID));

    expect(loader.getRulesForTool('transfer_funds')).toHaveLength(1);
  });

  it('loads a file that only has output rules', () => {
    write('outputs.yaml', `version: "1.0"
output_rules:
  - id: block-secrets
    name: Block secrets
    action: block
    output_conditions:
      - { field: output, operator: contains, value: secret }
`);
    const { loader } = createLoader();
    loader.loadFromDirectory(rulesDir);

    expect(loader.getOutputRulesForTool('read_file')).toHaveLength(1);
    expect(loader.getLoadProblems()).toEqual([]);
  });

  it('throws when a string has no rules in it', () => {
    expect(() => createLoader().loader.loadFromString('# nothing here\n')).toThrow(/no rules/);
  });

  it('warns about limits in a built-in pack', () => {
    write('defaults.yaml', 'version: "1.0"\nextends: "@veto/economic-agent"\n');
    const { loader, logger } = createLoader();
    loader.loadFromDirectory(rulesDir);

    expect(loader.getLoadProblems()).toEqual([]);
    expect(logger.warn).toHaveBeenCalledWith(expect.stringMatching(/@veto\/economic-agent: "economic" does nothing/), expect.anything());
  });

  describe('reload()', () => {
    const added: Rule = { id: 'block-deletes', name: 'Block deletes', action: 'block', tools: ['delete_file'] };

    it('reads the folder again and keeps rules that came from code', () => {
      write('transfers.yaml', VALID);
      const { loader } = createLoader();
      loader.loadFromDirectory(rulesDir);
      loader.addRules([added]);

      write('wires.yaml', VALID.replace(/transfers/g, 'wires').replace('transfer_funds', 'wire_funds'));
      loader.reload();

      for (const toolName of ['transfer_funds', 'wire_funds', 'delete_file']) {
        expect(loader.getRulesForTool(toolName)).toHaveLength(1);
      }
    });

    it('remembers a file that is still broken', () => {
      write('transfers.yaml', 'rules: []\n');
      const { loader } = createLoader();
      loader.loadFromDirectory(rulesDir);
      loader.reload();

      expect(loader.getLoadProblems()).toEqual([expect.stringMatching(/transfers\.yaml/)]);
    });

    it('keeps the current rules when a file cannot be loaded again', () => {
      const path = write('transfers.yaml', VALID);
      const { loader } = createLoader();
      loader.loadFromFile(path);
      rmSync(path);

      expect(() => loader.reload()).toThrow();
      expect(loader.getRulesForTool('transfer_funds')).toHaveLength(1);
    });
  });
});
