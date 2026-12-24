import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  chmodSync,
  mkdirSync,
  mkdtempSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { protect, __resetProtectCacheForTests } from '../../src/core/protect.js';
import { Veto, type VetoMode } from '../../src/core/veto.js';
import { Veto as BrowserVeto } from '../../src/browser/veto.js';
import { guardCrewAIToolCall } from '../../src/integrations/crewai/index.js';
import { createVetoToolGuardrails } from '../../src/integrations/openai-agents/index.js';
import { createVetoBeforeToolCallHook } from '../../src/integrations/openclaw/index.js';
import { getBuiltInPolicyPackNames } from '../../src/rules/policy-packs.js';
import type { OutputRule, Rule } from '../../src/rules/types.js';

const RULE = `
  - id: block-large-transfers
    name: Block transfers over $1,000
    action: block
    tools: [transfer_funds]
    conditions:
      - field: arguments.amount
        operator: greater_than
        value: 1000
`;
const VALID = `version: "1.0"\nrules:${RULE}`;
const OTHER_TOOL = `version: "1.0"
rules:
  - id: block-deletes
    name: Block deletes
    action: block
    tools: [delete_file]
`;
const LARGE_TRANSFER = { amount: 12000, memo: 'aaaa' };

function withCondition(operator: string, value: string, field = 'arguments.memo'): string {
  return `version: "1.0"
rules:
  - id: block-large-transfers
    name: Block transfers over $1,000
    action: block
    tools: [transfer_funds]
    conditions:
      - field: ${field}
        operator: ${operator}
        value: ${value}
`;
}

let root = '';
let vetoDir = '';
let previousCwd = '';

function writeRules(files: Record<string, string>): void {
  for (const [name, content] of Object.entries(files)) {
    const path = join(vetoDir, 'rules', name);
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, content);
  }
}

function writeConfig(content: string): void {
  mkdirSync(vetoDir, { recursive: true });
  writeFileSync(join(vetoDir, 'veto.config.yaml'), content);
}

function localConfig(mode: VetoMode, extra = ''): string {
  return `version: "1.0"\nmode: ${mode}\nvalidation:\n  mode: local\nlogging:\n  level: silent\n${extra}`;
}

function transferTool(): { name: string; handler: ReturnType<typeof vi.fn> } {
  return { name: 'transfer_funds', handler: vi.fn(async () => 'sent') };
}

beforeEach(() => {
  root = mkdtempSync(join(tmpdir(), 'veto-load-failure-'));
  vetoDir = join(root, 'veto');
  previousCwd = process.cwd();
  process.chdir(root);
  __resetProtectCacheForTests();
});

afterEach(() => {
  process.chdir(previousCwd);
  rmSync(root, { recursive: true, force: true });
  __resetProtectCacheForTests();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

interface Setup {
  title: string;
  arrange: () => void;
  /** What the refusal has to tell the reader. */
  says: RegExp[];
}

const UNUSABLE_SETUPS: Setup[] = [
  {
    title: 'a rule file without a version',
    arrange: () => writeRules({ 'transfers.yaml': `rules:${RULE}` }),
    says: [/veto\/rules\/transfers\.yaml/, /"version" is missing/, /version: "1\.0"/],
  },
  {
    title: 'a version Veto does not know',
    arrange: () => writeRules({ 'transfers.yaml': `version: "2.0"\nrules:${RULE}` }),
    says: [/veto\/rules\/transfers\.yaml/, /"2\.0"/, /version: "1\.0"/],
  },
  {
    title: 'a version written without quotes',
    arrange: () => writeRules({ 'transfers.yaml': `version: 1.0\nrules:${RULE}` }),
    says: [/veto\/rules\/transfers\.yaml/, /quotes/, /version: "1\.0"/],
  },
  {
    title: 'broken YAML',
    arrange: () => writeRules({ 'transfers.yaml': 'version: "1.0"\nrules:\n  - id: a\n   name: "b\n' }),
    says: [/veto\/rules\/transfers\.yaml/, /line \d+/],
  },
  {
    title: 'an empty rule file',
    arrange: () => writeRules({ 'transfers.yaml': '' }),
    says: [/veto\/rules\/transfers\.yaml/, /empty/, /rules: \[\]/],
  },
  {
    title: 'a rule file with every line commented out',
    arrange: () => writeRules({ 'transfers.yaml': VALID.replace(/^/gm, '# ') }),
    says: [/veto\/rules\/transfers\.yaml/, /empty/, /rules: \[\]/],
  },
  {
    title: 'a rule file that is plain text',
    arrange: () => writeRules({ 'transfers.yaml': 'block transfers over 1000\n' }),
    says: [/veto\/rules\/transfers\.yaml/, /list of rules/],
  },
  {
    title: 'a misspelled top-level field',
    arrange: () => writeRules({ 'transfers.yaml': `version: "1.0"\nrule:${RULE}` }),
    says: [/veto\/rules\/transfers\.yaml/, /"rule"/],
  },
  {
    title: '"rules" with nothing under it',
    arrange: () => writeRules({ 'transfers.yaml': 'version: "1.0"\nrules:\n' }),
    says: [/veto\/rules\/transfers\.yaml/, /"rules"/, /rules: \[\]/],
  },
  {
    title: 'a misspelled field in a rule',
    arrange: () => writeRules({ 'transfers.yaml': VALID.replace('tools:', 'tool:') }),
    says: [/veto\/rules\/transfers\.yaml/, /block-large-transfers/, /"tool"/],
  },
  {
    title: 'an action Veto does not know',
    arrange: () => writeRules({ 'transfers.yaml': VALID.replace('action: block', 'action: deny') }),
    says: [/veto\/rules\/transfers\.yaml/, /block-large-transfers/, /"deny"/, /block/],
  },
  {
    title: 'an operator Veto does not know',
    arrange: () => writeRules({ 'transfers.yaml': VALID.replace('greater_than', 'gt') }),
    says: [/veto\/rules\/transfers\.yaml/, /block-large-transfers/, /"gt"/, /greater_than/],
  },
  {
    title: 'a bare list of rules with an action Veto does not know',
    arrange: () => writeRules({
      'transfers.yaml': '- id: block-large-transfers\n  name: Block\n  action: deny\n  tools: [transfer_funds]\n',
    }),
    says: [/veto\/rules\/transfers\.yaml/, /block-large-transfers/, /"deny"/],
  },
  {
    title: 'a single rule with an operator Veto does not know',
    arrange: () => writeRules({
      'transfers.yaml': 'id: block-large-transfers\nname: Block\naction: block\ntools: [transfer_funds]\n'
        + 'conditions:\n  - field: arguments.amount\n    operator: gt\n    value: 1000\n',
    }),
    says: [/veto\/rules\/transfers\.yaml/, /block-large-transfers/, /"gt"/],
  },
  {
    title: 'an expression in a rule file',
    arrange: () => writeRules({
      'transfers.yaml': VALID.replace(
        'field: arguments.amount\n        operator: greater_than\n        value: 1000',
        'expression: "amount > 1000"'
      ),
    }),
    says: [/veto\/rules\/transfers\.yaml/, /block-large-transfers/, /expression" doesn't work in a rule file/],
  },
  {
    title: 'a policy pack that does not exist',
    arrange: () => writeRules({ 'transfers.yaml': 'version: "1.0"\nextends: "@veto/finance"\n' }),
    says: [/veto\/rules\/transfers\.yaml/, /@veto\/finance/, /@veto\/financial/],
  },
  {
    title: 'a policy pack plus a rule written without its dash',
    arrange: () => writeRules({
      'transfers.yaml': 'version: "1.0"\nextends: "@veto/coding-agent"\nrules:\n  id: block-large-transfers\n'
        + '  name: Block\n  action: block\n  tools: [transfer_funds]\n',
    }),
    says: [/veto\/rules\/transfers\.yaml/, /"rules"/, /list/],
  },
  {
    title: 'a pattern Veto rejects as unsafe',
    arrange: () => writeRules({ 'transfers.yaml': withCondition('matches', "'(a+)+$'") }),
    says: [/veto\/rules\/transfers\.yaml/, /block-large-transfers/, /\(a\+\)\+\$/],
  },
  {
    title: 'a pattern with a syntax error',
    arrange: () => writeRules({ 'transfers.yaml': withCondition('matches', "'(aaa'") }),
    says: [/veto\/rules\/transfers\.yaml/, /block-large-transfers/, /\(aaa/],
  },
  {
    title: 'a limit written in quotes',
    arrange: () => writeRules({
      'transfers.yaml': withCondition('greater_than', '"1000"', 'arguments.amount'),
    }),
    says: [/veto\/rules\/transfers\.yaml/, /block-large-transfers/, /number/],
  },
  {
    title: 'a star in place of a tool name',
    arrange: () => writeRules({ 'transfers.yaml': VALID.replace('tools: [transfer_funds]', 'tools: ["*"]') }),
    says: [/veto\/rules\/transfers\.yaml/, /block-large-transfers/, /"tools\[0\]" is "\*"/, /leave tools out/],
  },
  {
    title: 'a pattern in place of an agent name',
    arrange: () => writeRules({
      'transfers.yaml': VALID.replace('tools: [transfer_funds]', 'tools: [transfer_funds]\n    agents: ["billing-*"]'),
    }),
    says: [/veto\/rules\/transfers\.yaml/, /block-large-transfers/, /"billing-\*"/, /leave agents out/],
  },
  {
    title: 'text where "in" needs a list',
    arrange: () => writeRules({ 'transfers.yaml': withCondition('in', 'aaaa') }),
    says: [/veto\/rules\/transfers\.yaml/, /block-large-transfers/, /list/],
  },
  {
    title: 'a misspelled timezone',
    arrange: () => writeRules({
      'transfers.yaml': withCondition(
        'within_hours',
        '{ start: "00:00", end: "00:00", timezone: "Europe/Istambul" }',
        'context.time',
      ),
    }),
    says: [/veto\/rules\/transfers\.yaml/, /block-large-transfers/, /Europe\/Istambul/],
  },
  {
    title: 'a budget, which Veto does not apply from a rule file',
    arrange: () => writeRules({
      'transfers.yaml': `${VALID}economic:\n  budgets:\n    - { scope: session, limit: 100, currency: USD, window: session }\n`,
    }),
    says: [/veto\/rules\/transfers\.yaml/, /"economic" does nothing in a rule file/, /budget and costs in veto\.config\.yaml/],
  },
  {
    title: 'session limits, which Veto does not apply from a rule file',
    arrange: () => writeRules({ 'transfers.yaml': `${VALID}sessionConstraints:\n  maxCalls: 1\n` }),
    says: [/veto\/rules\/transfers\.yaml/, /"sessionConstraints" does nothing in a rule file/, /rate_limits/],
  },
  {
    title: 'a default action of block, which Veto does not apply',
    arrange: () => writeRules({ 'transfers.yaml': `${VALID}settings:\n  default_action: block\n` }),
    says: [/veto\/rules\/transfers\.yaml/, /"settings\.default_action" does nothing in a rule file/, /tool_name, operator: not_in/],
  },
  {
    title: 'one usable file and one broken file',
    arrange: () => writeRules({ 'a-deletes.yaml': OTHER_TOOL, 'transfers.yaml': `rules:${RULE}` }),
    says: [/veto\/rules\/transfers\.yaml/, /"version" is missing/],
  },
  {
    title: 'no rules folder',
    arrange: () => {},
    says: [/veto\/rules/, /doesn't exist/, /rules: \[\]/],
  },
  {
    title: 'an empty rules folder',
    arrange: () => mkdirSync(join(vetoDir, 'rules'), { recursive: true }),
    says: [/veto\/rules/, /\.yaml/, /rules: \[\]/],
  },
  {
    title: 'a rule file with another extension',
    arrange: () => writeRules({ 'transfers.yaml.txt': VALID }),
    says: [/veto\/rules/, /transfers\.yaml\.txt/],
  },
  {
    title: 'a link to a rule file that is not there',
    arrange: () => {
      writeRules({ 'transfers.yaml': VALID });
      symlinkSync(join(root, 'missing.yaml'), join(vetoDir, 'rules', 'a-shared.yaml'));
    },
    says: [/veto\/rules\/a-shared\.yaml/],
  },
  {
    title: 'a link to a rules folder that is not there',
    arrange: () => {
      writeRules({ 'a-deletes.yaml': OTHER_TOOL });
      symlinkSync(join(root, 'missing'), join(vetoDir, 'rules', 'shared'));
    },
    says: [/veto\/rules\/shared/],
  },
];

function arrangeWithConfig(setup: Setup, mode: VetoMode): void {
  writeConfig(localConfig(mode));
  setup.arrange();
}

describe.each(UNUSABLE_SETUPS)('rules that fail to load: $title', (setup) => {
  it('strict refuses every call and says why', async () => {
    arrangeWithConfig(setup, 'strict');
    const veto = await Veto.init();

    for (const toolName of ['transfer_funds', 'a_tool_no_rule_mentions']) {
      const result = await veto.guard(toolName, LARGE_TRANSFER);
      expect(result.decision).toBe('deny');
      for (const phrase of setup.says) expect(result.reason).toMatch(phrase);
    }

    const tool = transferTool();
    const [wrapped] = veto.wrap([tool]);
    const refusal = await wrapped.handler(LARGE_TRANSFER).catch((error: Error) => error);
    expect(refusal).toBeInstanceOf(Error);
    for (const phrase of setup.says) expect((refusal as Error).message).toMatch(phrase);
    expect(tool.handler).not.toHaveBeenCalled();
  });

  it('protect() refuses too', async () => {
    arrangeWithConfig(setup, 'strict');
    const tool = transferTool();
    const [safeTool] = await protect([tool], { configDir: vetoDir, logLevel: 'silent' });

    await expect(safeTool.handler(LARGE_TRANSFER)).rejects.toThrow(setup.says[0]);
    expect(tool.handler).not.toHaveBeenCalled();
  });

  it.each(['log', 'shadow'] as const)('%s mode runs the tool and records the refusal', async (mode) => {
    arrangeWithConfig(setup, mode);
    const veto = await Veto.init();
    const tool = transferTool();
    const [wrapped] = veto.wrap([tool]);

    await expect(wrapped.handler(LARGE_TRANSFER)).resolves.toBe('sent');

    const [record] = JSON.parse(veto.exportDecisions('json')) as Array<{ reason?: string }>;
    for (const phrase of setup.says) expect(record.reason).toMatch(phrase);

    const result = await veto.guard('a_tool_no_rule_mentions', LARGE_TRANSFER);
    expect(result.decision).toBe('allow');
    expect(result.shadowDecision).toBe(mode === 'shadow' ? 'deny' : undefined);
    for (const phrase of setup.says) expect(result.reason).toMatch(phrase);
  });
});

describe.each(['log', 'shadow'] as const)('%s mode with a rule that works and one that Veto can\'t use', (mode) => {
  const PATTERN_IN_TOOLS = OTHER_TOOL.replace('version: "1.0"\nrules:\n', '').replace('delete_file', '"delete_*"');
  const inFiles = (files: Record<string, string>) => async (): Promise<Veto> => {
    writeConfig(localConfig(mode));
    writeRules(files);
    return await Veto.init();
  };
  const rules = [codeRule(), codeRule({ id: 'refunds', tools: ['refund'], action: 'deny' })];

  it.each<[string, () => Veto | Promise<Veto>]>([
    ['in two files', inFiles({ 'transfers.yaml': VALID, 'deletes.yaml': 'rules: []\n' })],
    ['in one file', inFiles({ 'transfers.yaml': `${VALID}${PATTERN_IN_TOOLS}` })],
    ['from code', () => Veto.fromRules({ rules, mode, logLevel: 'silent' })],
    ['in the browser', () => BrowserVeto.fromRules({ rules, mode, logLevel: 'silent' }) as unknown as Veto],
  ])('guard() still goes by the rule that works, %s', async (_title, create) => {
    const veto = await create();

    expect(await veto.guard('transfer_funds', LARGE_TRANSFER)).toMatchObject({
      decision: 'deny', ruleId: 'block-large-transfers',
    });
    const small = await veto.guard('transfer_funds', { amount: 10 });
    expect(small.decision).toBe('allow');
    expect(small.reason).toMatch(/Veto couldn't load its rules/);
  });

  const outputRule = (change: Record<string, unknown>): OutputRule => ({
    id: 'hide-keys', name: 'Hide keys', action: 'redact', tools: ['read_file'], ...change,
    output_conditions: [{ field: 'output', operator: 'matches', value: 'KEY-[0-9]+', ...change.condition as object }],
  } as unknown as OutputRule);
  const outputRules = [
    outputRule({}),
    outputRule({ id: 'block-secrets', action: 'block', condition: { operator: 'contains', value: 'SECRET' } }),
    outputRule({ id: 'unsafe', condition: { value: '(a+)+$' } }),
  ];

  it.each<[string, () => Veto | Promise<Veto>]>([
    ['in one file', inFiles({ 'outputs.yaml': JSON.stringify({
      version: '1.0', rules: [], output_rules: outputRules.map(({ condition: _, ...rule }: OutputRule & { condition?: unknown }) => rule),
    }) })],
    ['from code', () => Veto.fromRules({ rules: [], outputRules, mode, logLevel: 'silent' })],
    ['in the browser', () => BrowserVeto.fromRules({ rules: [], outputRules, mode, logLevel: 'silent' }) as unknown as Veto],
  ])('outputs are still redacted and blocked, %s', async (_title, create) => {
    const veto = await create();

    expect(veto.validateOutput('read_file', 'my KEY-42').output).toBe('my [REDACTED]');
    expect(veto.validateOutput('read_file', 'a SECRET').decision).toBe('block');
  });
});

describe.each(['log', 'shadow'] as const)('ready-made helpers in %s mode without a rules folder', (mode) => {
  it.each<[string, (veto: Veto) => Promise<unknown>]>([
    ['CrewAI', async (veto) => (await guardCrewAIToolCall(veto, { name: 'transfer_funds', input: { amount: 10 } })).allowed],
    ['OpenAI Agents', async (veto) => {
      const [guardrail] = createVetoToolGuardrails(veto);
      const { behavior } = await guardrail.guardrailFunction({ context: { toolName: 'transfer_funds', toolArguments: '{"amount":10}' } });
      return behavior.type === 'allow';
    }],
    ['OpenClaw', async (veto) => (
      await createVetoBeforeToolCallHook(veto)({ toolName: 'transfer_funds', toolArgs: { amount: 10 } }) === undefined
    )],
  ])('%s lets the call run', async (_title, runs) => {
    writeConfig(localConfig(mode));

    expect(await runs(await Veto.init())).toBe(true);
  });
});

describe.runIf(process.getuid?.() !== 0)('rules Veto has no permission to read', () => {
  it('names the file', async () => {
    writeConfig(localConfig('strict'));
    writeRules({ 'transfers.yaml': VALID });
    chmodSync(join(vetoDir, 'rules', 'transfers.yaml'), 0o000);

    const result = await (await Veto.init()).guard('transfer_funds', LARGE_TRANSFER);

    expect(result.decision).toBe('deny');
    expect(result.reason).toMatch(/veto\/rules\/transfers\.yaml/);
    expect(result.reason).toMatch(/permission/);
  });

  it('names the folder', async () => {
    writeConfig(localConfig('strict'));
    writeRules({ 'transfers.yaml': VALID });
    chmodSync(join(vetoDir, 'rules'), 0o000);

    try {
      const result = await (await Veto.init()).guard('transfer_funds', LARGE_TRANSFER);
      expect(result.decision).toBe('deny');
      expect(result.reason).toMatch(/veto\/rules/);
      expect(result.reason).toMatch(/permission/);
    } finally {
      chmodSync(join(vetoDir, 'rules'), 0o755);
    }
  });
});

describe('where the reason shows up', () => {
  it('prints it at startup at the default log level', async () => {
    const errors: string[] = [];
    vi.spyOn(console, 'error').mockImplementation((line: unknown) => { errors.push(String(line)); });
    vi.spyOn(console, 'info').mockImplementation(() => {});
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    writeConfig('version: "1.0"\nmode: strict\nvalidation:\n  mode: local\n');
    writeRules({ 'transfers.yaml': `rules:${RULE}`, 'deletes.yaml': OTHER_TOOL.replace('action: block', 'action: stop') });

    await Veto.init();

    expect(errors.join('\n')).toMatch(/veto\/rules\/transfers\.yaml.*"version" is missing/);
    expect(errors.join('\n')).toMatch(/veto\/rules\/deletes\.yaml.*"stop"/);
    expect(errors.join('\n')).toMatch(/refuse every tool call/);
  });

  it('says in log mode that calls run unchecked', async () => {
    const errors: string[] = [];
    vi.spyOn(console, 'error').mockImplementation((line: unknown) => { errors.push(String(line)); });
    vi.spyOn(console, 'info').mockImplementation(() => {});
    writeConfig('version: "1.0"\nmode: log\nvalidation:\n  mode: local\n');
    writeRules({ 'transfers.yaml': `rules:${RULE}` });

    await Veto.init();

    expect(errors.join('\n')).toMatch(/run unchecked/);
    expect(errors.join('\n')).not.toMatch(/refuse every tool call/);
  });

  it('counts the other files that need fixing', async () => {
    writeConfig(localConfig('strict'));
    writeRules({ 'a.yaml': 'rules: []\n', 'b.yaml': 'rules: []\n', 'c.yaml': 'rules: []\n' });

    const result = await (await Veto.init()).guard('transfer_funds', LARGE_TRANSFER);

    expect(result.reason).toMatch(/veto\/rules\/a\.yaml/);
    expect(result.reason).toMatch(/2 more/);
  });

  it('is available to the app through getRuntimeInfo()', async () => {
    writeConfig(localConfig('strict'));
    writeRules({ 'transfers.yaml': `rules:${RULE}` });
    const broken = await Veto.init();
    expect(broken.getRuntimeInfo().rulesLoadError).toMatch(/transfers\.yaml/);

    writeRules({ 'transfers.yaml': VALID });
    const working = await Veto.init();
    expect(working.getRuntimeInfo().rulesLoadError).toBeUndefined();
  });

  it('blocks output checks, which can run without a guard call', async () => {
    writeConfig(localConfig('strict'));
    writeRules({ 'transfers.yaml': `rules:${RULE}` });
    const veto = await Veto.init();

    for (const result of [
      veto.validateOutput('agent_output', 'card 4111 1111 1111 1111'),
      await veto.validateOutputAsync('agent_output', 'card 4111 1111 1111 1111'),
    ]) {
      expect(result.decision).toBe('block');
      expect(result.output).toBeNull();
      expect(result.reason).toMatch(/veto\/rules\/transfers\.yaml/);
    }
  });
});

describe('rules that are off on purpose', () => {
  it.each([
    ['an explicit empty list', 'version: "1.0"\nrules: []\n'],
    ['only disabled rules', VALID.replace('action: block', 'enabled: false\n    action: block')],
    [
      'a disabled rule that would not work',
      withCondition('matches', "'(a+)+$'").replace('action: block', 'enabled: false\n    action: block'),
    ],
  ])('%s allows calls and warns at startup', async (_title, content) => {
    const warnings: string[] = [];
    vi.spyOn(console, 'warn').mockImplementation((line: unknown) => { warnings.push(String(line)); });
    writeConfig(localConfig('strict').replace('level: silent', 'level: warn'));
    writeRules({ 'transfers.yaml': content });

    const veto = await Veto.init();

    expect((await veto.guard('transfer_funds', LARGE_TRANSFER)).decision).toBe('allow');
    expect(warnings.join('\n')).toMatch(/no active rules/);
  });
});

describe('rule files that keep working', () => {
  it.each([
    ['a rule set', VALID],
    ['a bare list of rules', `${RULE.trimEnd().replace(/^ {2}/gm, '').trimStart()}\n  owner: finance\n`],
    [
      'a single rule',
      'id: block-large-transfers\nname: Block\naction: block\ntools: [transfer_funds]\n'
        + 'conditions:\n  - field: arguments.amount\n    operator: greater_than\n    value: 1000\n',
    ],
  ])('%s is enforced', async (_title, content) => {
    writeConfig(localConfig('strict'));
    writeRules({ 'transfers.yaml': content });
    const veto = await Veto.init();

    const large = await veto.guard('transfer_funds', { amount: 12000 });
    expect(large.decision).toBe('deny');
    expect(large.ruleId).toBe('block-large-transfers');
    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('allow');
    expect((await veto.guard('delete_file', {})).decision).toBe('allow');
  });

  it('a default action of allow, which is what Veto does', async () => {
    writeConfig(localConfig('strict'));
    writeRules({ 'transfers.yaml': `${VALID}settings:\n  default_action: allow\n` });
    const veto = await Veto.init();

    expect((await veto.guard('transfer_funds', { amount: 12000 })).ruleId).toBe('block-large-transfers');
    expect((await veto.guard('delete_file', {})).decision).toBe('allow');
  });

  it('the rule Veto suggests in place of a default action of block', async () => {
    writeConfig(localConfig('strict'));
    writeRules({
      'allowed-tools.yaml': `version: "1.0"
rules:
  - id: only-allowed-tools
    name: Only the tools on this list
    action: block
    conditions:
      - { field: tool_name, operator: not_in, value: [get_balance] }
`,
    });
    const veto = await Veto.init();

    expect((await veto.guard('get_balance', {})).decision).toBe('allow');
    expect((await veto.guard('delete_user', {})).ruleId).toBe('only-allowed-tools');
  });

  it('a policy pack with an empty "rules:" next to it, as "veto init --pack" writes it', async () => {
    writeConfig(localConfig('strict'));
    writeRules({
      'defaults.yaml': 'version: "1.0"\nextends: "@veto/coding-agent"\nrules:\n  # add your own rules here\n',
    });
    const veto = await Veto.init();

    expect(veto.getRuntimeInfo().rulesLoadError).toBeUndefined();
    expect((await veto.guard('a_tool_no_rule_mentions', {})).decision).toBe('allow');
  });

  it('a folder link that points back into the rules folder', async () => {
    writeConfig(localConfig('strict'));
    writeRules({ 'transfers.yaml': VALID });
    symlinkSync('..', join(vetoDir, 'rules', 'loop'));
    const veto = await Veto.init();

    expect((await veto.guard('transfer_funds', { amount: 12000 })).ruleId).toBe('block-large-transfers');
    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('allow');
  });

  it('policy tests and the gateway settings next to the rules', async () => {
    writeConfig(localConfig('strict', 'rules:\n  directory: "."\n'));
    writeFileSync(join(vetoDir, 'transfers.yaml'), VALID);
    writeFileSync(join(vetoDir, 'transfers.test.yaml'), 'suite: Transfers\ntests:\n  - name: blocks a large one\n');
    writeFileSync(join(vetoDir, 'mcp.config.yaml'), 'listen:\n  port: 8800\nupstreams: []\n');
    const veto = await Veto.init();

    expect(veto.getRuntimeInfo().rulesLoadError).toBeUndefined();
    expect((await veto.guard('transfer_funds', { amount: 12000 })).ruleId).toBe('block-large-transfers');
  });

  it('but not a file with policy tests and rules in one, because its rules would be dropped', async () => {
    writeConfig(localConfig('strict'));
    writeRules({ 'transfers.yaml': `${VALID}\nsuite: Transfers\ntests:\n  - name: blocks a large one\n` });
    const veto = await Veto.init();

    expect(veto.getRuntimeInfo().rulesLoadError).toContain('"suite" isn\'t a field Veto knows');
    expect((await veto.guard('transfer_funds', { amount: 12000 })).decision).toBe('deny');
  });

  it.each(['transfers.yaml.txt', 'transfers.json'])('the other files, with a warning that %s is ignored', async (name) => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    writeConfig(localConfig('strict').replace('level: silent', 'level: warn'));
    writeRules({ [name]: VALID, 'deletes.yaml': OTHER_TOOL });
    const veto = await Veto.init();

    expect((await veto.guard('delete_file', {})).ruleId).toBe('block-deletes');
    expect(warn).toHaveBeenCalledWith(expect.stringContaining(`so it ignores ${name}`));
  });

  it('a lock file Emacs leaves while a rule file is being edited', async () => {
    writeConfig(localConfig('strict'));
    writeRules({ 'transfers.yaml': VALID });
    symlinkSync('caleb@host.1234:1700000000', join(vetoDir, 'rules', '.#transfers.yaml'));
    const veto = await Veto.init();

    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('allow');
  });
});

describe.each(getBuiltInPolicyPackNames())('the built-in pack %s', (name) => {
  it('loads without problems', async () => {
    writeConfig(localConfig('strict'));
    writeRules({ 'defaults.yaml': `version: "1.0"\nextends: "${name}"\n` });
    const veto = await Veto.init();

    expect(veto.getRuntimeInfo().rulesLoadError).toBeUndefined();
  });
});

describe('built-in packs with limits Veto does not apply', () => {
  const pack = 'version: "1.0"\nextends: "@veto/crypto-trading"\nrules:\n';

  it('warns at startup and keeps working when a rule file extends one', async () => {
    const warnings: string[] = [];
    vi.spyOn(console, 'warn').mockImplementation((line: unknown) => { warnings.push(String(line)); });
    writeConfig(localConfig('strict').replace('level: silent', 'level: warn'));
    writeRules({ 'defaults.yaml': pack });
    const veto = await Veto.init();

    expect(warnings.join('\n')).toMatch(/@veto\/crypto-trading: "economic" does nothing in a rule file/);
    expect(warnings.join('\n')).toMatch(/@veto\/crypto-trading: "sessionConstraints" does nothing in a rule file/);
    expect(veto.getRuntimeInfo().rulesLoadError).toBeUndefined();
    expect((await veto.guard('get_price', {})).decision).toBe('allow');
  });

  it('refuses when the project sets a limit of its own next to the pack', async () => {
    writeConfig(localConfig('strict'));
    writeRules({ 'defaults.yaml': `${pack}sessionConstraints:\n  maxCalls: 1\n` });
    const result = await (await Veto.init()).guard('get_price', {});

    expect(result.decision).toBe('deny');
    expect(result.reason).toMatch(/defaults\.yaml: "sessionConstraints" does nothing in a rule file, so remove it/);
  });

  it.each([
    ['passed by name', 'buy_ticket', { pack: 'economic-agent' }, /@veto\/economic-agent: "economic" does nothing/],
    ['picked from the tool names', 'get_positions', {}, /@veto\/crypto-trading: "economic" does nothing/],
  ])('protect() warns about a pack %s', async (_title, name, options, says) => {
    vi.spyOn(process.stderr, 'write').mockImplementation(() => true);
    const logger = { warn: vi.fn() };
    const [tool] = await protect([{ name, handler: async () => 'done' }], { ...options, logger });

    await expect(tool.handler({})).resolves.toBe('done');
    expect(logger.warn).toHaveBeenCalledWith(expect.stringMatching(says));
  });
});

describe('reloadLocalRules()', () => {
  it('refuses after a bad edit and recovers once the file is fixed', async () => {
    writeConfig(localConfig('strict'));
    writeRules({ 'transfers.yaml': VALID });
    const veto = await Veto.init();
    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('allow');

    writeRules({ 'transfers.yaml': VALID.replace('action: block', 'action: deny') });
    await veto.reloadLocalRules();
    const refused = await veto.guard('transfer_funds', { amount: 10 });
    expect(refused.decision).toBe('deny');
    expect(refused.reason).toMatch(/"deny"/);

    writeRules({ 'transfers.yaml': VALID });
    await veto.reloadLocalRules();
    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('allow');
  });
});

describe('modes that send calls elsewhere', () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    fetchMock.mockReset();
    fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ decision: 'pass', should_pass_weight: 1, should_block_weight: 0, reasoning: 'ok' }),
      text: async () => '',
    });
    vi.stubGlobal('fetch', fetchMock);
  });

  it.each(['api', 'kernel', 'custom'])('%s refuses without sending the call', async (mode) => {
    writeConfig(`version: "1.0"\nmode: strict\nvalidation:\n  mode: ${mode}\nlogging:\n  level: silent\n`);
    writeRules({ 'transfers.yaml': `rules:${RULE}` });

    const result = await (await Veto.init()).guard('transfer_funds', LARGE_TRANSFER);

    expect(result.decision).toBe('deny');
    expect(result.reason).toMatch(/veto\/rules\/transfers\.yaml/);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('cloud asks the server when there are no local rules', async () => {
    fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ decision: 'allow', reason: 'Allowed by the server' }),
      text: async () => '',
    });
    const veto = await Veto.init({ apiKey: 'veto_test', logLevel: 'silent' });

    const result = await veto.guard('transfer_funds', LARGE_TRANSFER);

    expect(result.decision).toBe('allow');
    expect(result.reason).toBe('Allowed by the server');
  });

  it('cloud asks the server when an old rule file for calls can no longer be used, and warns', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    fetchMock.mockResolvedValue({ ok: true, json: async () => ({ decision: 'allow' }), text: async () => '' });
    writeRules({ 'transfers.yaml': `rules:${RULE}` });
    const veto = await Veto.init({ apiKey: 'veto_test', logLevel: 'warn' });

    expect((await veto.guard('transfer_funds', LARGE_TRANSFER)).decision).toBe('allow');
    expect(warn).toHaveBeenCalledWith(expect.stringMatching(/Some rules on this machine can't be used.*transfers\.yaml/));
  });

  it.each([
    ['extends a pack that does not exist', 'version: "1.0"\nextends: "@veto/nothing"\nrules: []\n'],
    ['is not valid YAML and mentions output rules', 'version: "1.0"\noutput_rules:\n  - id: a\n   name: "b\n'],
  ])('cloud refuses when a local file %s', async (_title, content) => {
    writeRules({ 'output.yaml': content });
    const veto = await Veto.init({ apiKey: 'veto_test', logLevel: 'silent' });

    expect((await veto.guard('transfer_funds', LARGE_TRANSFER)).reason).toMatch(/veto\/rules\/output\.yaml/);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('cloud refuses when a local file is broken, because it may hold output rules', async () => {
    writeRules({ 'output.yaml': 'output_rules: []\n' });
    const veto = await Veto.init({ apiKey: 'veto_test', logLevel: 'silent' });

    const result = await veto.guard('transfer_funds', LARGE_TRANSFER);

    expect(result.decision).toBe('deny');
    expect(result.reason).toMatch(/veto\/rules\/output\.yaml/);
  });
});

describe.each([
  ['a list of rules', `rules:${RULE}`, /"rules" can't be a list here/],
  ['text in place of the rules settings', 'rules: ./policies\n', /"rules" has to be a group of settings/],
  ['a rules setting that does not exist', 'rules:\n  folder: ./policies\n', /"rules\.folder" isn't a setting/],
  ['packs', 'packs: ["@veto/financial"]\n', /"packs" isn't read here/],
  ['extends', 'extends: "@veto/financial"\n', /"extends" isn't read here/],
])('veto.config.yaml with %s, which Veto reads from rule files', (_title, setting, says) => {
  it('refuses every call in strict mode and says where rules go', async () => {
    writeConfig(localConfig('strict', setting));
    writeRules({ 'deletes.yaml': OTHER_TOOL });

    const result = await (await Veto.init()).guard('transfer_funds', LARGE_TRANSFER);

    expect(result.decision).toBe('deny');
    expect(result.reason).toMatch(/veto\/veto\.config\.yaml/);
    expect(result.reason).toMatch(says);
  });

  it.each(['log', 'shadow'] as const)('runs the tool in %s mode', async (mode) => {
    writeConfig(localConfig(mode, setting));
    writeRules({ 'deletes.yaml': OTHER_TOOL });
    const [wrapped] = (await Veto.init()).wrap([transferTool()]);

    await expect(wrapped.handler(LARGE_TRANSFER)).resolves.toBe('sent');
  });
});

describe('veto.config.yaml', () => {
  it.each([
    ['broken YAML', 'mode: strict\nvalidation:\n  mode: local\n   bad: [\n'],
    ['a list instead of settings', '- mode: strict\n'],
    ['plain text', 'strict\n'],
  ])('%s stops Veto at startup and names the file', async (_title, content) => {
    writeConfig(content);
    writeRules({ 'transfers.yaml': VALID });

    await expect(Veto.init()).rejects.toThrow(/veto\/veto\.config\.yaml/);
  });

  it('a link to a config that is not there stops Veto at startup', async () => {
    writeRules({ 'transfers.yaml': VALID });
    symlinkSync(join(root, 'missing.yaml'), join(vetoDir, 'veto.config.yaml'));

    await expect(Veto.init()).rejects.toThrow(/veto\/veto\.config\.yaml/);
  });

  it('an empty config uses the defaults, which are strict and local', async () => {
    writeConfig('');
    writeRules({ 'transfers.yaml': VALID });
    const veto = await Veto.init({ logLevel: 'silent' });

    expect((await veto.guard('transfer_funds', { amount: 12000 })).ruleId).toBe('block-large-transfers');
    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('allow');
  });
});

describe('a project with nothing set up', () => {
  beforeEach(() => {
    vi.stubEnv('VETO_API_KEY', undefined);
    vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    vi.spyOn(console, 'info').mockImplementation(() => {});
  });

  it('Veto.init() refuses guard() calls and wrapped tools', async () => {
    const veto = await Veto.init();
    const tool = transferTool();

    const result = await veto.guard('issue_refund', { amount_usd: 900 });
    expect(result.decision).toBe('deny');
    expect(result.reason).toMatch(/veto\/rules doesn't exist/);
    await expect(veto.wrap([tool])[0].handler(LARGE_TRANSFER)).rejects.toThrow(/veto\/rules doesn't exist/);
    expect(tool.handler).not.toHaveBeenCalled();
  });

  it.each([undefined, '', '  '])('Veto.init() says the apiKey is empty when it is %j', async (apiKey) => {
    const result = await (await Veto.init({ apiKey })).guard('issue_refund', { amount_usd: 900 });

    expect(result.decision).toBe('deny');
    expect(result.reason).toMatch(/apiKey was passed, but it's empty/);
  });

  it.each([undefined, '', '  '])('protect() refuses when apiKey is %j', async (apiKey) => {
    const tool = transferTool();
    const [safeTool] = await protect([tool], { apiKey });

    await expect(safeTool.handler(LARGE_TRANSFER)).rejects.toThrow(/apiKey was passed, but it's empty/);
    expect(tool.handler).not.toHaveBeenCalled();
  });
});

describe('an empty apiKey next to other options', () => {
  beforeEach(() => vi.stubEnv('VETO_API_KEY', undefined));

  it('protect() refuses even when the project has its own rules', async () => {
    writeConfig(localConfig('strict'));
    writeRules({ 'transfers.yaml': VALID });
    const [safeTool] = await protect([transferTool()], { apiKey: undefined, logLevel: 'silent' });

    await expect(safeTool.handler({ amount: 10 })).rejects.toThrow(/apiKey was passed, but it's empty/);
  });

  it('protect() uses rules passed in code', async () => {
    const [safeTool] = await protect([transferTool()], { apiKey: undefined, rules: [codeRule()], logLevel: 'silent' });

    await expect(safeTool.handler({ amount: 10 })).resolves.toBe('sent');
    await expect(safeTool.handler(LARGE_TRANSFER)).rejects.toThrow(/Block transfers over/);
  });

  it('protect() asks a self-hosted server, which may not need a key', async () => {
    const fetchMock = vi.fn(async () => ({
      ok: true,
      json: async () => ({ decision: 'allow', reason: 'Allowed by the server' }),
      text: async () => '',
    }));
    vi.stubGlobal('fetch', fetchMock);
    const [safeTool] = await protect([transferTool()], {
      apiKey: undefined,
      endpoint: 'http://127.0.0.1:9',
      logLevel: 'silent',
    });

    await expect(safeTool.handler({ amount: 10 })).resolves.toBe('sent');
    expect(fetchMock).toHaveBeenCalled();
  });

  it('Veto.init() uses the local rules and warns that the key is empty', async () => {
    const warnings: string[] = [];
    vi.spyOn(console, 'warn').mockImplementation((line: unknown) => { warnings.push(String(line)); });
    writeConfig(localConfig('strict'));
    writeRules({ 'transfers.yaml': VALID });
    const veto = await Veto.init({ apiKey: undefined, logLevel: 'warn' });

    expect((await veto.guard('transfer_funds', LARGE_TRANSFER)).ruleId).toBe('block-large-transfers');
    expect(warnings.join('\n')).toMatch(/apiKey was passed, but it's empty/);
  });
});

function codeRule(change: Record<string, unknown> = {}, condition: Record<string, unknown> = {}): Rule {
  return {
    id: 'block-large-transfers',
    name: 'Block transfers over $1,000',
    action: 'block',
    tools: ['transfer_funds'],
    conditions: [{ field: 'arguments.amount', operator: 'greater_than', value: 1000, ...condition }],
    ...change,
  } as unknown as Rule;
}

const UNUSABLE_CODE_RULES: Array<[string, unknown, RegExp]> = [
  ['an action Veto does not know', [codeRule({ action: 'deny' })], /block-large-transfers.*"deny"/],
  ['no action', [codeRule({ action: undefined })], /block-large-transfers.*"action" is missing/],
  ['an operator Veto does not know', [codeRule({}, { operator: 'gt' })], /block-large-transfers.*"gt"/],
  ['a misspelled "operator"', [codeRule({}, { operator: undefined, op: 'greater_than' })], /block-large-transfers.*operator/],
  ['a limit in quotes', [codeRule({}, { value: '1000' })], /block-large-transfers.*must be a number/],
  ['"in" without a list', [codeRule({}, { operator: 'in', value: 'USD' })], /block-large-transfers.*must be a list/],
  ['a pattern Veto rejects as unsafe', [codeRule({}, { operator: 'matches', value: '(a+)+$' })], /too long to check/],
  ['a pattern with a syntax error', [codeRule({}, { operator: 'matches', value: '(aaa' })], /isn't a valid pattern/],
  ['an expression with a syntax error', [codeRule({ conditions: [{ expression: 'arguments.amount >' }] })], /can't be read/],
  ['something other than a list', { rules: [codeRule()] }, /"rules" must be a list of rules/],
  ['no rules at all', undefined, /"rules" must be a list of rules/],
];

describe.each(UNUSABLE_CODE_RULES)('rules passed in code with %s', (_title, rules, says) => {
  it('Veto.fromRules() refuses every call in strict mode', async () => {
    const veto = Veto.fromRules({ rules: rules as Rule[], logLevel: 'silent' });

    for (const toolName of ['transfer_funds', 'a_tool_no_rule_mentions']) {
      const result = await veto.guard(toolName, LARGE_TRANSFER);
      expect(result.decision).toBe('deny');
      expect(result.reason).toMatch(says);
    }
    expect(veto.validateOutput('transfer_funds', 'sent').decision).toBe('block');
  });

  it.each(['log', 'shadow'] as const)('%s mode runs the tool and records the refusal', async (mode) => {
    const veto = Veto.fromRules({ rules: rules as Rule[], mode, logLevel: 'silent' });
    const [wrapped] = veto.wrap([transferTool()]);

    await expect(wrapped.handler(LARGE_TRANSFER)).resolves.toBe('sent');
    const [record] = JSON.parse(veto.exportDecisions('json')) as Array<{ reason?: string }>;
    expect(record.reason).toMatch(says);
  });
});

describe('protect() with rules passed in code', () => {
  it('refuses, and tells the app once at startup', async () => {
    const logger = { warn: vi.fn() };
    const onInitError = vi.fn();
    const tool = transferTool();
    const [safeTool] = await protect([tool], {
      rules: [codeRule({ action: 'deny' })],
      logLevel: 'silent',
      logger,
      onInitError,
    });

    await expect(safeTool.handler(LARGE_TRANSFER)).rejects.toThrow(/"deny"/);
    expect(tool.handler).not.toHaveBeenCalled();
    expect(onInitError).toHaveBeenCalledOnce();
    expect(onInitError).toHaveBeenCalledWith(expect.objectContaining({ message: expect.stringMatching(/"deny"/) }));
    expect(logger.warn).toHaveBeenCalledWith(expect.stringMatching(/"deny"/));
  });

  it('accepts fields of its own in a rule', async () => {
    const [safeTool] = await protect([transferTool()], {
      rules: [codeRule({ owner: 'finance', metadata: { ticket: 12 } })],
      logLevel: 'silent',
    });

    await expect(safeTool.handler({ amount: 10 })).resolves.toBe('sent');
    await expect(safeTool.handler(LARGE_TRANSFER)).rejects.toThrow(/Block transfers over/);
  });
});

describe('checks an app adds itself', () => {
  it.each(['allow', 'require_approval', 'modify'] as const)('cannot let a call through by answering %s', async (decision) => {
    writeConfig(localConfig('strict'));
    writeRules({ 'transfers.yaml': `rules:${RULE}` });
    const validate = vi.fn(() => ({ decision, modifiedArguments: { amount: 1 } }));
    const veto = await Veto.init({ validators: [{ name: 'mine', priority: 1, validate }] });
    const tool = transferTool();

    await expect(veto.wrap([tool])[0].handler(LARGE_TRANSFER)).rejects.toThrow(/veto\/rules\/transfers\.yaml/);
    expect(tool.handler).not.toHaveBeenCalled();
    expect(validate).not.toHaveBeenCalled();
  });
});

describe('Veto.fromCloud()', () => {
  let answer: unknown;

  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => answer, text: async () => '' })));
    vi.stubEnv('VETO_LOG_LEVEL', 'silent');
  });

  it('refuses when the rules are not in the format it reads, and says what to use instead', async () => {
    answer = {
      data: [{
        id: 'policy_1',
        toolName: 'transfer_funds',
        isActive: true,
        mode: 'deterministic',
        constraints: [{ argumentName: 'amount', enabled: true, maximum: 1000 }],
      }],
    };
    const veto = await Veto.fromCloud({ apiKey: 'veto_test' });
    const result = await veto.guard('transfer_funds', LARGE_TRANSFER);

    expect(result.decision).toBe('deny');
    expect(result.reason).toMatch(/Veto\.init\(\{ apiKey \}\)/);
  });

  it.each([{}, { error: 'maintenance' }, [codeRule()], null])('stops at startup when the answer is %j', async (value) => {
    answer = value;
    await expect(Veto.fromCloud({ apiKey: 'veto_test' })).rejects.toThrow(/no list of rules/);
  });

  it('enforces usable rules, refuses after a refresh brings unusable ones, and recovers', async () => {
    answer = { policies: [codeRule()] };
    const veto = await Veto.fromCloud({ apiKey: 'veto_test' });
    expect((await veto.guard('transfer_funds', LARGE_TRANSFER)).ruleId).toBe('block-large-transfers');
    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('allow');

    answer = { policies: [codeRule({ action: 'deny' })] };
    await veto.refreshRules();
    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('deny');

    answer = { policies: [codeRule()] };
    await veto.refreshRules();
    expect((await veto.guard('transfer_funds', { amount: 10 })).decision).toBe('allow');
  });
});

describe('output rules the server sends with a decision', () => {
  it('withhold the output when Veto cannot use them', async () => {
    const outputRules = [{ id: 'redact-cards', action: 'redact', output_conditions: [] }] as unknown as OutputRule[];
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true,
      json: async () => ({ decision: 'allow', outputRules }),
      text: async () => '',
    })));
    const veto = await Veto.init({ apiKey: 'veto_test', logLevel: 'silent' });
    const [wrapped] = veto.wrap([{ name: 'read_card', handler: async () => 'card 4111 1111 1111 1111' }]);

    await expect(wrapped.handler({ id: 1 })).rejects.toThrow(/redact-cards/);
  });
});

describe('protect() without options', () => {
  it.each([
    ['a misnamed rule file', () => writeRules({ 'transfers.yaml.txt': VALID })],
    ['an empty rules folder', () => mkdirSync(join(vetoDir, 'rules'), { recursive: true })],
  ])('refuses when the project has %s and no config', async (_title, arrange) => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    vi.spyOn(console, 'info').mockImplementation(() => {});
    arrange();
    const tool = transferTool();
    const [safeTool] = await protect([tool]);

    await expect(safeTool.handler(LARGE_TRANSFER)).rejects.toThrow(/veto\/rules/);
    expect(tool.handler).not.toHaveBeenCalled();
  });

  it('keeps an explicit allowAllOnInitError as an opt-out', async () => {
    writeRules({ 'transfers.yaml': `rules:${RULE}` });
    const logger = { warn: vi.fn() };
    const onInitError = vi.fn();
    const tool = transferTool();
    const [safeTool] = await protect([tool], {
      configDir: vetoDir,
      allowAllOnInitError: true,
      logLevel: 'silent',
      logger,
      onInitError,
    });

    await expect(safeTool.handler(LARGE_TRANSFER)).resolves.toBe('sent');
    expect(onInitError).toHaveBeenCalledWith(expect.objectContaining({
      message: expect.stringMatching(/veto\/rules\/transfers\.yaml/),
    }));
    expect(logger.warn).toHaveBeenCalledWith(expect.stringContaining('UNSAFE'), expect.anything());
  });
});
