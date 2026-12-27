import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { existsSync, rmSync, readFileSync, mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { parse as parseYaml } from 'yaml';
import { Veto } from '../../src/core/veto.js';
import {
  compile,
  parseAndValidateLLMOutput,
  toYaml,
  buildUserPrompt,
  CompileError,
} from '../../src/cli/compile.js';

const TEST_DIR = '/tmp/veto-compile-test-' + Date.now();

const VALID_LLM_RESPONSE = JSON.stringify({
  rules: [
    {
      id: 'block-external-emails',
      name: 'Block external emails',
      description: 'Prevent sending emails outside the company domain',
      enabled: true,
      severity: 'high',
      action: 'block',
      tools: ['send_email'],
      conditions: [
        {
          field: 'arguments.to',
          operator: 'not_contains',
          value: '@company.com',
        },
      ],
    },
  ],
  notes: '',
});

const MULTI_RULE_RESPONSE = JSON.stringify({
  rules: [
    {
      id: 'block-large-transfers',
      name: 'Block large transfers',
      description: 'Block fund transfers over $10,000',
      enabled: true,
      severity: 'critical',
      action: 'block',
      tools: ['transfer_funds'],
      conditions: [
        {
          field: 'arguments.amount',
          operator: 'greater_than',
          value: 10000,
        },
      ],
    },
    {
      id: 'block-international-transfers',
      name: 'Block international transfers',
      description: 'Block transfers to non-US countries',
      enabled: true,
      severity: 'high',
      action: 'block',
      tools: ['transfer_funds'],
      conditions: [
        {
          field: 'arguments.country',
          operator: 'not_in',
          value: ['US', 'USA'],
        },
      ],
    },
  ],
  notes: 'Currency conversion policies may need LLM-based evaluation.',
});

const OUTPUT_RULE_RESPONSE = JSON.stringify({
  rules: [],
  output_rules: [
    {
      id: 'redact-acme',
      name: 'Hide Acme data',
      action: 'redact',
      tools: ['google_sheets_read'],
      output_conditions: [
        {
          field: 'output',
          operator: 'matches',
          value: '(?i)\\bacme\\b(?:\\s+(?:inc|corp|llc))?\\.?',
        },
      ],
      redact_with: '[REDACTED]',
    },
  ],
  notes: '',
});

const SCHEMA_INVALID_RESPONSE = JSON.stringify({
  rules: [
    {
      id: 'bad-extra-field',
      name: 'Bad extra field',
      action: 'block',
      unsupported: true,
    },
  ],
  notes: '',
});

describe('compile', () => {
  const originalCwd = process.cwd();
  const originalProviderEnv = {
    OPENAI_API_KEY: process.env.OPENAI_API_KEY,
    ANTHROPIC_API_KEY: process.env.ANTHROPIC_API_KEY,
    GEMINI_API_KEY: process.env.GEMINI_API_KEY,
    OPENROUTER_API_KEY: process.env.OPENROUTER_API_KEY,
    VETO_API_KEY: process.env.VETO_API_KEY,
    VETO_API_URL: process.env.VETO_API_URL,
  };

  beforeEach(() => {
    if (existsSync(TEST_DIR)) {
      rmSync(TEST_DIR, { recursive: true });
    }
    mkdirSync(TEST_DIR, { recursive: true });

    delete process.env.OPENAI_API_KEY;
    delete process.env.ANTHROPIC_API_KEY;
    delete process.env.GEMINI_API_KEY;
    delete process.env.OPENROUTER_API_KEY;
    delete process.env.VETO_API_KEY;
    delete process.env.VETO_API_URL;
  });

  afterEach(() => {
    process.chdir(originalCwd);
    vi.restoreAllMocks();
    if (existsSync(TEST_DIR)) {
      rmSync(TEST_DIR, { recursive: true });
    }

    for (const [key, value] of Object.entries(originalProviderEnv)) {
      if (value) {
        process.env[key] = value;
      } else {
        delete process.env[key];
      }
    }
  });

  describe('parseAndValidateLLMOutput', () => {
    it('should parse valid LLM response', () => {
      const output = parseAndValidateLLMOutput(VALID_LLM_RESPONSE);
      expect(output.rules).toHaveLength(1);
      expect(output.rules[0].id).toBe('block-external-emails');
      expect(output.rules[0].action).toBe('block');
      expect(output.notes).toBe('');
    });

    it('should parse multi-rule response', () => {
      const output = parseAndValidateLLMOutput(MULTI_RULE_RESPONSE);
      expect(output.rules).toHaveLength(2);
      expect(output.notes).toContain('Currency conversion');
    });

    it('should extract JSON from surrounding text', () => {
      const wrapped = `Here is the result:\n${VALID_LLM_RESPONSE}\nDone.`;
      const output = parseAndValidateLLMOutput(wrapped);
      expect(output.rules).toHaveLength(1);
    });

    it('should reject response without JSON', () => {
      expect(() => parseAndValidateLLMOutput('no json here')).toThrow(
        CompileError
      );
    });

    it('should reject invalid JSON', () => {
      expect(() => parseAndValidateLLMOutput('{invalid json}')).toThrow(
        CompileError
      );
    });

    it('should reject missing rules array', () => {
      expect(() =>
        parseAndValidateLLMOutput(JSON.stringify({ notes: 'no rules' }))
      ).toThrow('missing "rules" array');
    });

    it('should reject rule without id', () => {
      const bad = JSON.stringify({
        rules: [{ name: 'test', action: 'block' }],
      });
      expect(() => parseAndValidateLLMOutput(bad)).toThrow('missing "id"');
    });

    it('should reject rule with invalid action', () => {
      const bad = JSON.stringify({
        rules: [{ id: 'test', name: 'test', action: 'destroy' }],
      });
      expect(() => parseAndValidateLLMOutput(bad)).toThrow('invalid action');
    });

    it('should accept require_approval action', () => {
      const output = parseAndValidateLLMOutput(JSON.stringify({
        rules: [{ id: 'test', name: 'test', action: 'require_approval' }],
        notes: '',
      }));
      expect(output.rules[0].action).toBe('require_approval');
    });

    it('should reject rule with invalid severity', () => {
      const bad = JSON.stringify({
        rules: [
          { id: 'test', name: 'test', action: 'block', severity: 'extreme' },
        ],
      });
      expect(() => parseAndValidateLLMOutput(bad)).toThrow('invalid severity');
    });

    it('should reject rule with invalid operator', () => {
      const bad = JSON.stringify({
        rules: [
          {
            id: 'test',
            name: 'test',
            action: 'block',
            conditions: [
              { field: 'arguments.x', operator: 'like', value: 'foo' },
            ],
          },
        ],
      });
      expect(() => parseAndValidateLLMOutput(bad)).toThrow('invalid operator');
    });

    it('should parse output rules alongside regular rules', () => {
      const output = parseAndValidateLLMOutput(OUTPUT_RULE_RESPONSE);

      expect(output.rules).toHaveLength(0);
      expect(output.output_rules).toHaveLength(1);
      expect(output.output_rules?.[0]).toMatchObject({
        id: 'redact-acme',
        action: 'redact',
        redact_with: '[REDACTED]',
      });
    });

    it('should reject output rules with invalid action', () => {
      const bad = JSON.stringify({
        rules: [],
        output_rules: [{ id: 'bad', name: 'bad', action: 'warn' }],
        notes: '',
      });

      expect(() => parseAndValidateLLMOutput(bad)).toThrow('invalid output action');
    });

    it('should reject output rules with unsafe regex', () => {
      const bad = JSON.stringify({
        rules: [],
        output_rules: [
          {
            id: 'unsafe',
            name: 'unsafe',
            action: 'redact',
            output_conditions: [
              {
                field: 'output',
                operator: 'matches',
                value: '(a+)+',
              },
            ],
          },
        ],
        notes: '',
      });

      expect(() => parseAndValidateLLMOutput(bad)).toThrow('unsafe regex');
    });
  });

  describe('toYaml', () => {
    it('should produce valid YAML', () => {
      const output = parseAndValidateLLMOutput(VALID_LLM_RESPONSE);
      const yaml = toYaml(output, 'Block external emails');
      const parsed = parseYaml(yaml);

      expect(parsed.version).toBe('1.0');
      expect(parsed.name).toBe('compiled-rules');
      expect(parsed.rules).toHaveLength(1);
      expect(parsed.rules[0].id).toBe('block-external-emails');
    });

    it('should truncate long descriptions', () => {
      const longPolicy = 'x'.repeat(200);
      const output = parseAndValidateLLMOutput(VALID_LLM_RESPONSE);
      const yaml = toYaml(output, longPolicy);
      const parsed = parseYaml(yaml);

      expect(parsed.description.length).toBeLessThan(200);
      expect(parsed.description).toContain('...');
    });

    it('should include output_rules in YAML when present', () => {
      const output = parseAndValidateLLMOutput(OUTPUT_RULE_RESPONSE);
      const yaml = toYaml(output, 'Do not show Acme data in Google Sheets');
      const parsed = parseYaml(yaml);

      expect(parsed.output_rules).toHaveLength(1);
      expect(parsed.output_rules[0]).toMatchObject({
        id: 'redact-acme',
        action: 'redact',
        redact_with: '[REDACTED]',
      });
    });
  });

  describe('buildUserPrompt', () => {
    it('should include policy text', () => {
      const prompt = buildUserPrompt('No emails outside company');
      expect(prompt).toContain('No emails outside company');
    });
  });

  describe('compile (integration with mocked LLM)', () => {
    it('should fail without --input or --file', async () => {
      const result = await compile({
        output: join(TEST_DIR, 'out.yaml'),
        quiet: true,
      });
      expect(result.success).toBe(false);
      expect(result.messages).toContain('Provide --input or --file');
    });

    it('should fail with nonexistent file', async () => {
      const result = await compile({
        file: join(TEST_DIR, 'missing.txt'),
        output: join(TEST_DIR, 'out.yaml'),
        quiet: true,
      });
      expect(result.success).toBe(false);
      expect(result.messages[0]).toContain('File not found');
    });

    it('should fail with empty policy text', async () => {
      const filePath = join(TEST_DIR, 'empty.txt');
      writeFileSync(filePath, '', 'utf-8');
      const result = await compile({
        file: filePath,
        output: join(TEST_DIR, 'out.yaml'),
        quiet: true,
      });
      expect(result.success).toBe(false);
      expect(result.messages).toContain('Policy text is empty');
    });

    it('should generate YAML without provider API keys via shared fallback', async () => {
      process.chdir(TEST_DIR);

      const result = await compile({
        input: 'block transfer_funds over $1000',
        output: join(TEST_DIR, 'out.yaml'),
        quiet: true,
      });

      expect(result.success).toBe(true);
      expect(result.outputPath).toBe(join(TEST_DIR, 'out.yaml'));
      expect(result.messages.some((message) => message.includes('local deterministic template fallback'))).toBe(true);

      const parsed = parseYaml(readFileSync(result.outputPath!, 'utf-8'));
      expect(parsed.version).toBe('1.0');
      expect(parsed.rules[0]).toMatchObject({
        action: 'block',
        tools: ['transfer_funds'],
      });
      expect(parsed.rules[0].conditions[0]).toMatchObject({
        field: 'arguments.amount',
        operator: 'greater_than',
        value: 1000,
      });
    });

    it('should write nothing when the policy is only partly understood', async () => {
      process.chdir(TEST_DIR);

      const result = await compile({
        input: 'block transfer_funds over $1000 on weekends',
        output: join(TEST_DIR, 'out.yaml'),
        quiet: true,
      });

      expect(result.success).toBe(false);
      expect(result.messages.join('\n')).toContain('No rule was written. Veto doesn\'t understand "weekends".');
      expect(existsSync(join(TEST_DIR, 'out.yaml'))).toBe(false);
    });

    it('should keep an earlier policy when compiling into the same directory again', async () => {
      process.chdir(TEST_DIR);

      const outDir = join(TEST_DIR, 'rules');
      const first = await compile({ input: 'block transfer_funds over $1000', output: outDir, quiet: true });
      const second = await compile({ input: 'block issue_refund over $500', output: outDir, quiet: true });

      expect(first.outputPath).toBe(join(outDir, 'compiled.yaml'));
      expect(second.outputPath).toBe(join(outDir, 'compiled-2.yaml'));
      expect(readFileSync(first.outputPath!, 'utf-8')).toContain('transfer_funds');
    });

    it('should write fallback YAML to a directory with an auto-generated filename', async () => {
      process.chdir(TEST_DIR);

      const policyFile = join(TEST_DIR, 'my-policies.txt');
      writeFileSync(policyFile, 'require approval above $500', 'utf-8');
      mkdirSync(join(TEST_DIR, 'src'), { recursive: true });
      writeFileSync(
        join(TEST_DIR, 'src', 'agent.ts'),
        `const tools = {
  approve_invoice: tool({ execute: async () => null }),
};
`,
        'utf-8'
      );
      const outDir = join(TEST_DIR, 'rules');

      const result = await compile({
        file: policyFile,
        output: outDir,
        quiet: true,
      });

      expect(result.success).toBe(true);
      expect(result.outputPath).toBe(join(outDir, 'my-policies.yaml'));
      expect(existsSync(join(outDir, 'my-policies.yaml'))).toBe(true);

      const parsed = parseYaml(readFileSync(result.outputPath!, 'utf-8'));
      expect(parsed.rules[0].action).toBe('require_approval');
      expect(parsed.rules[0].tools).toEqual(['approve_invoice']);
    });

    it('should write YAML file with mocked OpenAI', async () => {
      const mockCreate = vi.fn().mockResolvedValue({
        choices: [{ message: { content: VALID_LLM_RESPONSE } }],
      });

      vi.doMock('openai', () => ({
        default: class {
          chat = { completions: { create: mockCreate } };
        },
      }));

      process.env.OPENAI_API_KEY = 'test-key';

      try {
        const outputPath = join(TEST_DIR, 'email.yaml');
        const result = await compile({
          input: 'Block emails outside company domain',
          output: outputPath,
          provider: 'openai',
          quiet: true,
        });

        expect(result.success).toBe(true);
        expect(result.outputPath).toBe(outputPath);
        expect(existsSync(outputPath)).toBe(true);

        const content = readFileSync(outputPath, 'utf-8');
        const parsed = parseYaml(content);
        expect(parsed.version).toBe('1.0');
        expect(parsed.rules[0].id).toBe('block-external-emails');
      } finally {
        vi.doUnmock('openai');
        delete process.env.OPENAI_API_KEY;
      }
    });

    it('should reject legacy LLM output that compiles to schema-invalid YAML', async () => {
      const mockCreate = vi.fn().mockResolvedValue({
        choices: [{ message: { content: SCHEMA_INVALID_RESPONSE } }],
      });

      vi.doMock('openai', () => ({
        default: class {
          chat = { completions: { create: mockCreate } };
        },
      }));

      process.env.OPENAI_API_KEY = 'test-key';

      try {
        const outputPath = join(TEST_DIR, 'schema-invalid.yaml');
        const result = await compile({
          input: 'Block something',
          output: outputPath,
          provider: 'openai',
          quiet: true,
        });

        expect(result.success).toBe(false);
        expect(result.messages[0]).toContain('Invalid compiled YAML');
        expect(existsSync(outputPath)).toBe(false);
      } finally {
        vi.doUnmock('openai');
        delete process.env.OPENAI_API_KEY;
      }
    });

    it('should produce compiled YAML that Veto can load and enforce', async () => {
      const mockCreate = vi.fn().mockResolvedValue({
        choices: [{ message: { content: VALID_LLM_RESPONSE } }],
      });

      vi.doMock('openai', () => ({
        default: class {
          chat = { completions: { create: mockCreate } };
        },
      }));

      process.env.OPENAI_API_KEY = 'test-key';

      try {
        const vetoDir = join(TEST_DIR, 'veto');
        const rulesDir = join(vetoDir, 'rules');
        mkdirSync(rulesDir, { recursive: true });
        writeFileSync(
          join(vetoDir, 'veto.config.yaml'),
          `version: "1.0"
mode: "strict"
validation:
  mode: "local"
logging:
  level: "silent"
rules:
  directory: "./rules"
`,
          'utf-8',
        );

        const outputPath = join(rulesDir, 'compiled.yaml');
        const result = await compile({
          input: 'Block emails outside company domain',
          output: outputPath,
          provider: 'openai',
          quiet: true,
        });

        expect(result.success).toBe(true);

        const veto = await Veto.init({ configDir: vetoDir });
        const blocked = await veto.guard('send_email', { to: 'alice@gmail.com' });
        const allowed = await veto.guard('send_email', { to: 'alice@company.com' });

        expect(blocked.decision).toBe('deny');
        expect(allowed.decision).toBe('allow');
      } finally {
        vi.doUnmock('openai');
        delete process.env.OPENAI_API_KEY;
      }
    });

    it('should write to directory with auto-generated filename', async () => {
      const mockCreate = vi.fn().mockResolvedValue({
        choices: [{ message: { content: VALID_LLM_RESPONSE } }],
      });

      vi.doMock('openai', () => ({
        default: class {
          chat = { completions: { create: mockCreate } };
        },
      }));

      process.env.OPENAI_API_KEY = 'test-key';

      try {
        const policyFile = join(TEST_DIR, 'my-policies.txt');
        writeFileSync(
          policyFile,
          'Block emails outside company domain',
          'utf-8'
        );

        const outDir = join(TEST_DIR, 'rules');
        const result = await compile({
          file: policyFile,
          output: outDir,
          provider: 'openai',
          quiet: true,
        });

        expect(result.success).toBe(true);
        expect(result.outputPath).toBe(join(outDir, 'my-policies.yaml'));
        expect(existsSync(join(outDir, 'my-policies.yaml'))).toBe(true);
      } finally {
        vi.doUnmock('openai');
        delete process.env.OPENAI_API_KEY;
      }
    });

    it('should include notes in result messages', async () => {
      const mockCreate = vi.fn().mockResolvedValue({
        choices: [{ message: { content: MULTI_RULE_RESPONSE } }],
      });

      vi.doMock('openai', () => ({
        default: class {
          chat = { completions: { create: mockCreate } };
        },
      }));

      process.env.OPENAI_API_KEY = 'test-key';

      try {
        const result = await compile({
          input: 'Block large and international transfers',
          output: join(TEST_DIR, 'transfers.yaml'),
          provider: 'openai',
          quiet: true,
        });

        expect(result.success).toBe(true);
        expect(result.messages).toContain(
          'Currency conversion policies may need LLM-based evaluation.'
        );

        const content = readFileSync(result.outputPath!, 'utf-8');
        const parsed = parseYaml(content);
        expect(parsed.rules).toHaveLength(2);
      } finally {
        vi.doUnmock('openai');
        delete process.env.OPENAI_API_KEY;
      }
    });

    it('should report output rule counts in compile summary', async () => {
      const mockCreate = vi.fn().mockResolvedValue({
        choices: [{ message: { content: OUTPUT_RULE_RESPONSE } }],
      });

      vi.doMock('openai', () => ({
        default: class {
          chat = { completions: { create: mockCreate } };
        },
      }));

      const consoleLog = vi.spyOn(console, 'log').mockImplementation(() => undefined);
      process.env.OPENAI_API_KEY = 'test-key';

      try {
        const result = await compile({
          input: 'Hide Acme data in spreadsheet results',
          output: join(TEST_DIR, 'output-rules.yaml'),
          provider: 'openai',
        });

        expect(result.success).toBe(true);
        expect(consoleLog.mock.calls.map(([message]) => message)).toContain(
          '  Generated 0 input rule(s), 1 output rule(s)'
        );
      } finally {
        vi.doUnmock('openai');
        delete process.env.OPENAI_API_KEY;
      }
    });
  });
});
