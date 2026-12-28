import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { existsSync, mkdirSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { Veto } from '../../src/core/veto.js';
import { InMemoryFeedProvider } from '../../src/rules/feed-provider.js';
import type { OutputRule } from '../../src/rules/types.js';

const TEST_DIR = `/tmp/veto-output-validation-test-${Date.now()}`;
const VETO_DIR = join(TEST_DIR, 'veto');
const RULES_DIR = join(VETO_DIR, 'rules');

function writeConfig(
  mode: 'strict' | 'log' | 'shadow' = 'strict',
  piiConfig = ''
): void {
  writeFileSync(
    join(VETO_DIR, 'veto.config.yaml'),
    `
version: "1.0"
mode: "${mode}"
validation:
  mode: "local"
logging:
  level: "silent"
${piiConfig}
rules:
  directory: "./rules"
`,
    'utf-8'
  );
}

function writePolicy(content: string): void {
  writeFileSync(join(RULES_DIR, 'policy.yaml'), content, 'utf-8');
}

function mockNvidiaFetch(
  createEntities: (text: string) => unknown[]
): ReturnType<typeof vi.fn> {
  const fetchMock = vi.fn(async (_url: string, init?: { body?: unknown }) => {
    const requestBody = JSON.parse(String(init?.body ?? '{}')) as {
      messages?: Array<{ content?: string }>;
    };
    const text = requestBody.messages?.[0]?.content ?? '';
    const entities = createEntities(text);

    return {
      ok: true,
      status: 200,
      json: async () => ({
        choices: [{
          message: {
            content: JSON.stringify({
              total_entities: entities.length,
              entities,
              tagged_text: '',
            }),
          },
        }],
      }),
    };
  });
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

describe('Veto output validation', () => {
  beforeEach(() => {
    if (existsSync(TEST_DIR)) {
      rmSync(TEST_DIR, { recursive: true });
    }
    mkdirSync(RULES_DIR, { recursive: true });
    vi.stubEnv('NVIDIA_API_KEY', '');
    vi.stubEnv('VETO_NVIDIA_API_KEY', '');
    vi.stubEnv('VETO_PII_ENABLED', '');
    vi.stubEnv('VETO_PII_PROVIDER', '');
    writeConfig();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    if (existsSync(TEST_DIR)) {
      rmSync(TEST_DIR, { recursive: true });
    }
  });

  it('redacts nested fields via standalone validateOutput API', async () => {
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: redact-email
    name: Redact email
    enabled: true
    action: redact
    tools: [profile_tool]
    output_conditions:
      - field: output.user.contact.email
        operator: matches
        value: "[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\\\.[A-Za-z]{2,}"
    redact_with: "[EMAIL]"
`
    );

    const veto = await Veto.init({ configDir: VETO_DIR });
    const output = {
      user: {
        contact: {
          email: 'alice@example.com',
        },
      },
    };

    const result = veto.validateOutput('profile_tool', output);

    expect(result.decision).toBe('allow');
    expect((result.output as any).user.contact.email).toBe('[EMAIL]');
    expect(result.redactions).toBe(1);
    expect(result.trace).toEqual([
      {
        ruleId: 'redact-email',
        ruleName: 'Redact email',
        field: 'output.user.contact.email',
        pattern: '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,}',
        redactedCount: 1,
        replacement: '[EMAIL]',
      },
    ]);
  });

  it('redacts matching strings anywhere in structured output when field is output', async () => {
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: redact-acme
    name: Redact Acme everywhere
    enabled: true
    action: redact
    tools: [google_sheets_read]
    output_conditions:
      - field: output
        operator: matches
        value: "(?i)\\\\bacme\\\\b(?:\\\\s+(?:inc|corp|llc))?\\\\.?"
    redact_with: "[REDACTED]"
`
    );

    const veto = await Veto.init({ configDir: VETO_DIR });
    const result = veto.validateOutput('google_sheets_read', {
      sheet: 'Q1 Pipeline',
      rows: [
        { company: 'Acme Inc.', owner: 'alice@example.com' },
        { company: 'Globex', notes: 'Met with ACME corp yesterday' },
      ],
      summary: 'Top customer is acme llc',
    });

    expect(result.decision).toBe('allow');
    expect((result.output as any).rows[0].company).toBe('[REDACTED]');
    expect((result.output as any).rows[1].notes).toBe('Met with [REDACTED] yesterday');
    expect((result.output as any).summary).toBe('Top customer is [REDACTED]');
    expect(result.redactions).toBe(3);
    expect(result.trace).toEqual([
      {
        ruleId: 'redact-acme',
        ruleName: 'Redact Acme everywhere',
        field: 'output',
        pattern: '(?i)\\bacme\\b(?:\\s+(?:inc|corp|llc))?\\.?',
        redactedCount: 3,
        replacement: '[REDACTED]',
      },
    ]);
  });

  it('lifts output redaction when an unless clause matches custom context', async () => {
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: redact-acme-unless-nda
    name: Redact Acme unless NDA signed
    enabled: true
    action: redact
    tools: [google_sheets_read]
    output_conditions:
      - field: output
        operator: matches
        value: "(?i)\\\\bacme\\\\b"
    redact_with: "[REDACTED - NDA required]"
    unless:
      - field: custom.nda_signed
        operator: equals
        value: true
`
    );

    const veto = await Veto.init({ configDir: VETO_DIR });
    const lifted = veto.validateOutput(
      'google_sheets_read',
      { company: 'Acme' },
      { custom: { nda_signed: true } }
    );
    const redacted = veto.validateOutput(
      'google_sheets_read',
      { company: 'Acme' },
      { custom: { nda_signed: false } }
    );

    expect((lifted.output as any).company).toBe('Acme');
    expect(lifted.matchedRuleIds).toEqual([]);
    expect(lifted.liftedRuleIds).toEqual(['redact-acme-unless-nda']);
    expect(lifted.liftTrace).toEqual([
      {
        ruleId: 'redact-acme-unless-nda',
        ruleName: 'Redact Acme unless NDA signed',
        lifted: true,
        conditions: [
          {
            field: 'custom.nda_signed',
            operator: 'equals',
            matched: true,
          },
        ],
      },
    ]);
    expect((redacted.output as any).company).toBe('[REDACTED - NDA required]');
    expect(redacted.matchedRuleIds).toEqual(['redact-acme-unless-nda']);
    expect(redacted.liftedRuleIds).toEqual([]);
  });

  it('fails closed when custom context lift evidence is missing', async () => {
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: redact-acme-unless-context
    name: Redact Acme unless context says NDA signed
    enabled: true
    action: redact
    tools: [google_sheets_read]
    output_conditions:
      - field: output
        operator: matches
        value: "(?i)\\\\bacme\\\\b"
    redact_with: "[REDACTED - NDA required]"
    unless:
      - field: custom.nda.signed
        operator: equals
        value: true
`
    );

    const veto = await Veto.init({ configDir: VETO_DIR });
    const missingPath = veto.validateOutput(
      'google_sheets_read',
      { company: 'Acme' },
      { custom: { nda_signed: true } }
    );

    expect((missingPath.output as any).company).toBe('[REDACTED - NDA required]');
    expect(missingPath.liftedRuleIds).toEqual([]);
    expect(missingPath.liftTrace).toEqual([]);
  });

  it('lifts output rules from pre-fetched feed evidence and fails closed when absent', async () => {
    const nowMs = 1_700_000_000_000;
    const feedProvider = new InMemoryFeedProvider();
    feedProvider.put('nda-entities', {
      data: ['Acme'],
      refreshed_at_ms: nowMs,
    });

    const outputRule = {
      id: 'redact-acme-unless-feed',
      name: 'Redact Acme unless feed allows',
      enabled: true,
      severity: 'medium' as const,
      action: 'redact' as const,
      tools: ['google_sheets_read'],
      output_conditions: [
        { field: 'output', operator: 'matches' as const, value: '(?i)\\bacme\\b' },
      ],
      redact_with: '[REDACTED - feed evidence required]',
      unless: [
        {
          field: 'output.company',
          operator: 'in' as const,
          value: {
            kind: 'feed' as const,
            feed_id: 'nda-entities',
            version: 'latest',
            max_staleness_sec: 60,
            fallback: 'fail_closed' as const,
          },
        },
      ],
    };

    const liftedVeto = Veto.fromRules({
      rules: [],
      outputRules: [outputRule],
      feedProvider,
      logLevel: 'silent',
    });
    const lifted = liftedVeto.validateOutput(
      'google_sheets_read',
      { company: 'Acme' },
      { arguments: {}, custom: {}, nowMs }
    );

    const missingFeedVeto = Veto.fromRules({
      rules: [],
      outputRules: [outputRule],
      logLevel: 'silent',
    });
    const missingFeed = missingFeedVeto.validateOutput(
      'google_sheets_read',
      { company: 'Acme' },
      { arguments: {}, custom: {}, nowMs }
    );
    const staleFeedProvider = new InMemoryFeedProvider();
    staleFeedProvider.put('nda-entities', {
      data: ['Acme'],
      refreshed_at_ms: nowMs - 120_000,
    });
    const staleFeedVeto = Veto.fromRules({
      rules: [],
      outputRules: [outputRule],
      feedProvider: staleFeedProvider,
      logLevel: 'silent',
    });
    const staleFeed = staleFeedVeto.validateOutput(
      'google_sheets_read',
      { company: 'Acme' },
      { arguments: {}, custom: {}, nowMs }
    );

    expect((lifted.output as any).company).toBe('Acme');
    expect(lifted.liftedRuleIds).toEqual(['redact-acme-unless-feed']);
    expect(lifted.liftTrace[0]?.conditions[0]).toEqual({
      field: 'output.company',
      operator: 'in',
      valueRef: 'feed',
      refId: 'nda-entities',
      matched: true,
    });
    expect((missingFeed.output as any).company).toBe('[REDACTED - feed evidence required]');
    expect(missingFeed.liftedRuleIds).toEqual([]);
    expect((staleFeed.output as any).company).toBe('[REDACTED - feed evidence required]');
    expect(staleFeed.liftedRuleIds).toEqual([]);
  });

  it('blocks output when a block output rule matches', async () => {
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: block-secret
    name: Block sensitive content
    enabled: true
    action: block
    tools: [report_tool]
    description: Secret detected
    output_conditions:
      - field: output.message
        operator: contains
        value: SECRET
`
    );

    const veto = await Veto.init({ configDir: VETO_DIR });
    const result = veto.validateOutput('report_tool', {
      message: 'contains SECRET value',
    });

    expect(result.decision).toBe('block');
    expect(result.reason).toBe('Secret detected');
  });

  it('prioritizes block over redact when both rules match', async () => {
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: redact-card
    name: Redact card
    enabled: true
    action: redact
    tools: [billing_tool]
    output_conditions:
      - field: output.card
        operator: matches
        value: "\\\\d{16}"
    redact_with: "[CARD]"
  - id: block-card
    name: Block card output
    enabled: true
    action: block
    tools: [billing_tool]
    output_conditions:
      - field: output.card
        operator: matches
        value: "\\\\d{16}"
`
    );

    const veto = await Veto.init({ configDir: VETO_DIR });
    const result = veto.validateOutput('billing_tool', { card: '4242424242424242' });

    expect(result.decision).toBe('block');
    expect(result.redactions).toBe(0);
  });

  it('rejects unsafe regex conditions', async () => {
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: unsafe-block
    name: Unsafe block
    enabled: true
    action: block
    tools: [unsafe_tool]
    output_conditions:
      - field: output.value
        operator: matches
        value: "(a+)+"
`
    );

    const veto = await Veto.init({ configDir: VETO_DIR });
    const result = veto.validateOutput('unsafe_tool', { value: 'aaaaaaaa' });

    expect(result.decision).toBe('block');
    expect(result.output).toBeNull();
    expect(result.reason).toMatch(/unsafe-block.*\(a\+\)\+/);
  });

  it('applies output rules only to matching tools', async () => {
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: tool-specific-redact
    name: Tool specific redact
    enabled: true
    action: redact
    tools: [tool_a]
    output_conditions:
      - field: output.email
        operator: matches
        value: "[^@]+@[^@]+"
    redact_with: "[MASKED]"
`
    );

    const veto = await Veto.init({ configDir: VETO_DIR });
    const result = veto.validateOutput('tool_b', { email: 'alice@example.com' });

    expect(result.decision).toBe('allow');
    expect((result.output as any).email).toBe('alice@example.com');
    expect(result.matchedRuleIds).toHaveLength(0);
  });

  it('redacts wrapped tool output before returning to caller', async () => {
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: wrap-redact
    name: Wrap redaction
    enabled: true
    action: redact
    tools: [get_profile]
    output_conditions:
      - field: output.email
        operator: matches
        value: "[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\\\.[A-Za-z]{2,}"
    redact_with: "[EMAIL]"
`
    );

    const veto = await Veto.init({ configDir: VETO_DIR });
    const wrapped = veto.wrap([{
      name: 'get_profile',
      inputSchema: { type: 'object' },
      handler: async (_input: Record<string, unknown>) => ({ email: 'alice@example.com' }),
    }]);

    const result = await wrapped[0].handler({});
    expect((result as any).email).toBe('[EMAIL]');
  });

  it('blocks wrapped tool output when output rule action is block', async () => {
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: wrap-block
    name: Wrap blocking
    enabled: true
    action: block
    tools: [get_secret]
    description: Output blocked by policy
    output_conditions:
      - field: output.secret
        operator: contains
        value: token
`
    );

    const veto = await Veto.init({ configDir: VETO_DIR });
    const wrapped = veto.wrap([{
      name: 'get_secret',
      inputSchema: { type: 'object' },
      handler: async (_input: Record<string, unknown>) => ({ secret: 'api-token-123' }),
    }]);

    await expect(wrapped[0].handler({})).rejects.toThrow('Output blocked by policy');
  });

  it.each(['log', 'shadow'] as const)(
    'does not block wrapped tool output in %s mode',
    async (mode) => {
      writeConfig(mode);
      writePolicy(
        `
version: "1.0"
rules: []
output_rules:
  - id: wrap-block
    name: Wrap blocking
    enabled: true
    action: block
    tools: [get_secret]
    description: Output blocked by policy
    output_conditions:
      - field: output.secret
        operator: contains
        value: token
`
      );

      const veto = await Veto.init({ configDir: VETO_DIR });
      const wrapped = veto.wrap([{
        name: 'get_secret',
        inputSchema: { type: 'object' },
        handler: async (_input: Record<string, unknown>) => ({ secret: 'api-token-123' }),
      }]);

      await expect(wrapped[0].handler({})).resolves.toEqual({ secret: 'api-token-123' });
    }
  );

  it('does not mutate the caller output when cloning fails', async () => {
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: redact-secret
    name: Redact secret
    enabled: true
    action: redact
    tools: [report_tool]
    output_conditions:
      - field: output.note
        operator: matches
        value: SECRET
    redact_with: "[REDACTED]"
`
    );

    const veto = await Veto.init({ configDir: VETO_DIR });
    const output = {
      note: 'contains SECRET value',
      toJSON: () => { throw new Error('connection closed after "contains SECRET value"'); },
    };

    const result = veto.validateOutput('report_tool', output);

    expect(result.decision).toBe('block');
    expect(result.reason).toBe("The result can't be checked, because reading it failed. Veto's log says why.");
    expect(result.redactions).toBe(0);
    expect(result.trace).toEqual([]);
    expect(result.output).toBeNull();
    expect(output.note).toBe('contains SECRET value');
  });

  it('redacts nested output with async NVIDIA GLiNER PII detection', async () => {
    writeConfig('strict', `pii:
  enabled: true
  provider: "nvidia-gliner-pii"
  apiKey: "test-nvidia-key"
  threshold: 0.4
  maxFields: 8
  maxTextChars: 1000`);
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: semantic-redact
    name: Semantic PII redaction
    enabled: true
    severity: high
    action: redact
    tools: [profile_tool]
    metadata:
      detector: "nvidia-gliner-pii"
      labels: [email, phone_number]
      threshold: 0.4
      fields: [output.profile.notes]
    redact_with: "[PII]"
`
    );

    const fetchMock = mockNvidiaFetch((text) => {
      const email = 'alice@example.com';
      const phone = '555-123-4567';
      return [
        { text: email, label: 'email', start: text.indexOf(email), end: text.indexOf(email) + email.length, score: 0.99 },
        { text: phone, label: 'phone_number', start: text.indexOf(phone), end: text.indexOf(phone) + phone.length, score: 0.97 },
      ];
    });

    const veto = await Veto.init({ configDir: VETO_DIR });
    const result = await veto.validateOutputAsync('profile_tool', {
      profile: {
        notes: 'Contact alice@example.com or 555-123-4567 for follow-up.',
      },
    });

    expect(result.decision).toBe('allow');
    expect((result.output as any).profile.notes).toBe('Contact [PII] or [PII] for follow-up.');
    expect(result.redactions).toBe(2);
    expect(result.matchedRuleIds).toContain('semantic-redact');
    expect(result.trace).toEqual([
      expect.objectContaining({
        ruleId: 'semantic-redact',
        field: 'output.profile.notes',
        pattern: 'nvidia-gliner-pii:email,phone_number',
        redactedCount: 2,
        replacement: '[PII]',
      }),
    ]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('blocks semantic detector matches without leaking raw entity values', async () => {
    writeConfig('strict', `pii:
  enabled: true
  provider: "nvidia-gliner-pii"
  apiKey: "test-nvidia-key"`);
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: semantic-block
    name: Semantic PII block
    description: PII detected in output
    enabled: true
    severity: critical
    action: block
    tools: [report_tool]
    metadata:
      detector: "nvidia/gliner-pii"
      labels: [email]
      fields: [output.message]
`
    );

    mockNvidiaFetch((text) => {
      const email = 'alice@example.com';
      return [{
        value: email,
        suggested_label: 'email',
        start_position: text.indexOf(email),
        end_position: text.indexOf(email) + email.length,
        score: 0.98,
      }];
    });

    const veto = await Veto.init({ configDir: VETO_DIR });
    const result = await veto.validateOutputAsync('report_tool', {
      message: 'Send the report to alice@example.com',
    });

    expect(result.decision).toBe('block');
    expect(result.output).toBeNull();
    expect(result.reason).toBe('PII detected in output');
    expect(result.matchedRuleIds).toContain('semantic-block');
    expect(JSON.stringify(result)).not.toContain('alice@example.com');
  });

  it('lifts semantic output rules before detector calls when custom context matches', async () => {
    writeConfig('strict', `pii:
  enabled: true
  provider: "nvidia-gliner-pii"
  apiKey: "test-nvidia-key"`);
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: semantic-block-unless-nda
    name: Semantic PII block unless NDA signed
    description: PII detected in output
    enabled: true
    severity: critical
    action: block
    tools: [report_tool]
    metadata:
      detector: "nvidia-gliner-pii"
      labels: [email]
      fields: [output.message]
    unless:
      - field: custom.nda_signed
        operator: equals
        value: true
`
    );
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const veto = await Veto.init({ configDir: VETO_DIR });
    const result = await veto.validateOutputAsync(
      'report_tool',
      { message: 'Send the report to alice@example.com' },
      { custom: { nda_signed: true } }
    );

    expect(result.decision).toBe('allow');
    expect((result.output as any).message).toBe('Send the report to alice@example.com');
    expect(result.matchedRuleIds).toEqual([]);
    expect(result.liftedRuleIds).toEqual(['semantic-block-unless-nda']);
    expect(result.liftTrace).toHaveLength(1);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('keeps semantic detector disabled without a key while regex fallback still works', async () => {
    writeConfig('strict', `pii:
  enabled: true
  provider: "nvidia-gliner-pii"`);
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: semantic-with-regex-fallback
    name: Semantic with regex fallback
    enabled: true
    severity: high
    action: redact
    tools: [profile_tool]
    output_conditions:
      - field: output.email
        operator: matches
        value: "[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\\\.[A-Za-z]{2,}"
    metadata:
      detector: "nvidia-gliner-pii"
      labels: [email]
    redact_with: "[EMAIL]"
`
    );
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const veto = await Veto.init({ configDir: VETO_DIR });
    const result = await veto.validateOutputAsync('profile_tool', { email: 'alice@example.com' });

    expect(result.decision).toBe('allow');
    expect((result.output as any).email).toBe('[EMAIL]');
    expect(result.redactions).toBe(1);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('keeps validateOutput synchronous and does not call fetch for semantic-only rules', async () => {
    writeConfig('strict', `pii:
  enabled: true
  provider: "nvidia-gliner-pii"
  apiKey: "test-nvidia-key"`);
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: semantic-only
    name: Semantic only
    enabled: true
    severity: high
    action: block
    tools: [profile_tool]
    metadata:
      detector: "nvidia-gliner-pii"
      labels: [email]
      fields: [output.email]
`
    );
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const veto = await Veto.init({ configDir: VETO_DIR });
    const result = veto.validateOutput('profile_tool', { email: 'alice@example.com' });

    expect(result.decision).toBe('allow');
    expect((result.output as any).email).toBe('alice@example.com');
    expect(result.matchedRuleIds).toEqual([]);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('awaits async semantic detector redaction in wrapped tools', async () => {
    writeConfig('strict', `pii:
  enabled: true
  provider: "nvidia-gliner-pii"
  apiKey: "test-nvidia-key"`);
    writePolicy(
      `
version: "1.0"
rules: []
output_rules:
  - id: semantic-wrap-redact
    name: Semantic wrapped redaction
    enabled: true
    severity: high
    action: redact
    tools: [get_profile]
    metadata:
      detector: "nvidia-gliner-pii"
      labels: [email]
      fields: [output.email]
    redact_with: "[EMAIL]"
`
    );

    mockNvidiaFetch((text) => {
      const email = 'alice@example.com';
      return [{ text: email, label: 'email', start: text.indexOf(email), end: text.indexOf(email) + email.length, score: 0.99 }];
    });

    const veto = await Veto.init({ configDir: VETO_DIR });
    const wrapped = veto.wrap([{
      name: 'get_profile',
      inputSchema: { type: 'object' },
      handler: async (_input: Record<string, unknown>) => ({ email: 'alice@example.com' }),
    }]);

    const result = await wrapped[0].handler({});
    expect((result as any).email).toBe('[EMAIL]');
  });

  it('uses instance custom context for wrapped tool output lifts', async () => {
    const outputRule = {
      id: 'wrap-redact-unless-nda',
      name: 'Wrapped redaction unless NDA signed',
      enabled: true,
      severity: 'medium' as const,
      action: 'redact' as const,
      tools: ['get_customer'],
      output_conditions: [
        { field: 'output.company', operator: 'matches' as const, value: '(?i)\\bacme\\b' },
      ],
      redact_with: '[REDACTED - NDA required]',
      unless: [
        { field: 'custom.nda_signed', operator: 'equals' as const, value: true },
      ],
    };
    const veto = Veto.fromRules({
      rules: [],
      outputRules: [outputRule],
      customContext: { nda_signed: true },
      logLevel: 'silent',
    });
    const wrapped = veto.wrap([{
      name: 'get_customer',
      inputSchema: { type: 'object' },
      handler: async (_input: Record<string, unknown>) => ({ company: 'Acme' }),
    }]);

    const result = await wrapped[0].handler({});

    expect((result as any).company).toBe('Acme');
  });

  it('records real output validation latency in cloud decision logs', async () => {
    const logDecision = vi.fn();
    const veto = Veto.fromRules({
      rules: [],
      outputRules: [
        {
          id: 'redact-secret',
          name: 'Redact secret',
          enabled: true,
          severity: 'medium',
          action: 'redact',
          tools: ['report_tool'],
          output_conditions: [
            {
              field: 'output.note',
              operator: 'matches',
              value: 'SECRET',
            },
          ],
          redact_with: '[REDACTED]',
        },
      ],
      cloudClient: {
        logDecision,
      } as any,
    });

    const originalDateNow = Date.now;
    let callCount = 0;
    vi.spyOn(Date, 'now').mockImplementation(() => {
      callCount += 1;
      if (callCount === 1) return 100;
      if (callCount === 2) return 107;
      return originalDateNow();
    });

    await (veto as any).validateOutputOrThrow('report_tool', {}, { note: 'contains SECRET value' });

    expect(logDecision).toHaveBeenCalledWith(
      expect.objectContaining({
        latency_ms: 7,
        decision: 'allow',
      })
    );
  });

  it('logs lifted output validations to cloud decisions', async () => {
    const logDecision = vi.fn();
    const veto = Veto.fromRules({
      rules: [],
      outputRules: [
        {
          id: 'redact-secret-unless-approved',
          name: 'Redact secret unless approved',
          enabled: true,
          severity: 'medium',
          action: 'redact',
          tools: ['report_tool'],
          output_conditions: [
            {
              field: 'output.note',
              operator: 'matches',
              value: 'SECRET',
            },
          ],
          unless: [
            {
              field: 'custom.approved',
              operator: 'equals',
              value: true,
            },
          ],
          redact_with: '[REDACTED]',
        },
      ],
      customContext: { approved: true },
      cloudClient: {
        logDecision,
      } as any,
    });

    await (veto as any).validateOutputOrThrow('report_tool', {}, { note: 'contains SECRET value' });

    expect(logDecision).toHaveBeenCalledWith(
      expect.objectContaining({
        latency_ms: expect.any(Number),
        decision: 'allow',
        context: expect.objectContaining({
          output_validation: true,
          lifted_output_rules: [
            expect.objectContaining({
              ruleId: 'redact-secret-unless-approved',
              lifted: true,
            }),
          ],
        }),
        liftTrace: [
          expect.objectContaining({
            ruleId: 'redact-secret-unless-approved',
            lifted: true,
          }),
        ],
      })
    );
  });
});

describe('structured results', () => {
  const EMAIL = '[a-z0-9._%+-]+@[a-z0-9.-]+\\.[a-z]{2,}';

  function check(
    result: unknown,
    [action, operator, value]: [action: 'redact' | 'block', operator: 'matches' | 'contains' | 'not_contains', value: string],
    { field = 'output', custom, unless }: { field?: string; custom?: Record<string, unknown>; unless?: OutputRule['unless'] } = {}
  ) {
    const veto = Veto.fromRules({
      logLevel: 'silent',
      rules: [],
      outputRules: [{
        id: 'a-rule',
        name: 'A rule for results',
        enabled: true,
        action,
        output_conditions: [{ field, operator, value }],
        redact_with: '[hidden]',
        unless,
      }],
    });
    return veto.validateOutput('any_tool', result, { custom });
  }

  it.each([
    [{ contact: { email: 'ann@example.com' } }, { contact: { email: '[hidden]' } }],
    [[{ email: 'ann@example.com' }, { email: null }], [{ email: '[hidden]' }, { email: null }]],
    [['Ann <ann@example.com>', 7], ['Ann <[hidden]>', 7]],
    ['Write to ANN@Example.COM', 'Write to [hidden]'],
    [{ link: new URL('https://app.example/?to=ann@example.com') }, { link: 'https://app.example/?to=[hidden]' }],
  ])('redacts inside %j and leaves the original alone', (result, expected) => {
    const before = JSON.stringify(result);

    expect(check(result, ['redact', 'matches', EMAIL])).toMatchObject({ decision: 'allow', output: expected, redactions: 1 });
    expect(JSON.stringify(result)).toBe(before);
  });

  it('returns the same object when nothing matches', () => {
    const result = { contact: 'none', rows: [1, null, true] };

    expect(check(result, ['redact', 'matches', EMAIL]).output).toBe(result);
  });

  it('keeps dates and objects without fields as they are', () => {
    const result = { email: 'ann@example.com', at: new Date(0), tags: new Map([['a', 1]]), nothing: undefined };

    const output = check(result, ['redact', 'matches', EMAIL]).output as typeof result;

    expect(output).toEqual({ ...result, email: '[hidden]' });
    expect(output.tags).toBeInstanceOf(Map);
  });

  it('redacts a result that holds itself and a function', () => {
    const result: Record<string, unknown> = { email: 'ann@example.com', retry: () => 'again' };
    result.request = { response: result };

    const output = check(result, ['redact', 'matches', EMAIL]).output as typeof result;

    expect(output.email).toBe('[hidden]');
    expect(output.retry).toBe(result.retry);
    expect(output.request).toEqual({ response: output });
    expect(result.email).toBe('ann@example.com');
  });

  it('reads records that point at each other once', () => {
    const people = Array.from({ length: 40 }, () => ({ email: 'ann@example.com', friends: [] as unknown[] }));
    for (const person of people) person.friends = people.filter((other) => other !== person);

    const { output, redactions } = check(people, ['redact', 'matches', EMAIL]);

    expect(redactions).toBe(40);
    expect((output as typeof people)[0].friends[0]).toBe((output as typeof people)[1]);
  });

  it.each([
    ['contains', { file: 'TOP SECRET plan' }],
    ['contains', ['TOP SECRET plan']],
    ['contains', [{ file: { text: 'TOP SECRET plan' } }]],
    ['matches', { file: 'TOP SECRET plan' }],
    ['matches', [{ file: ['TOP SECRET plan'] }]],
  ] as const)('blocks when a result %s text inside %j', (operator, result) => {
    expect(check(result, ['block', operator, 'top secret']).decision).toBe('block');
  });

  it('compares whole items for not_contains', () => {
    expect(check(['approved'], ['block', 'not_contains', 'approved']).decision).toBe('allow');
    expect(check(['not approved'], ['block', 'not_contains', 'approved']).decision).toBe('block');
  });

  it.each([
    [{ state: 'Approved by Bo' }, 'approved'],
    [{ votes: { 'bo@example.com': 'yes' } }, 'bo@example.com'],
    [{ votes: { reviewer7: 'yes' } }, 'reviewer7'],
  ])('finds the same text in %j with contains and not_contains', (result, value) => {
    expect(check(result, ['block', 'contains', value]).decision).toBe('block');
    expect(check(result, ['block', 'not_contains', value]).decision).toBe('allow');
  });

  it.each([{ id: 7 }, { state: null }, { state: 7 }, 'draft', null])('takes %j for a result without the text', (result) => {
    expect(check(result, ['block', 'not_contains', 'approved'], { field: 'output.state' }).decision).toBe('block');
  });

  it('compares whole items in what is not part of the result', () => {
    const custom = { roles: ['not-admin'] };
    const unless = [{ field: 'custom.roles', operator: 'contains' as const, value: 'admin' }];

    expect(check('ann@example.com', ['redact', 'matches', EMAIL], { custom, unless }).output).toBe('[hidden]');
    expect(check('x', ['block', 'contains', 'admin'], { custom, field: 'custom.roles' }).decision).toBe('allow');
  });

  it('counts the name of a field as the label of its value', () => {
    const result = {
      mrn: '00123456',
      dob: new Date('1980-02-03'),
      seen: { toJSON: () => ({ dob: '1980-02-03' }) },
      old: { MRN: [123456] },
      note: 'mrn unknown',
      id: 7001,
    };

    expect(check(result, ['redact', 'matches', '\\b(mrn|dob)\\b\\s*:?\\s*[\\d-]{4,}']).output).toEqual({
      mrn: '[hidden]',
      dob: '[hidden]T00:00:00.000Z',
      seen: { dob: '[hidden]' },
      old: { MRN: ['[hidden]'] },
      note: 'mrn unknown',
      id: 7001,
    });
  });

  it('counts each name of a list that stands in two fields', () => {
    const numbers = ['00123456'];
    const rule = ['redact', 'matches', 'mrn:\\s*\\d{8}'] as const;

    expect(check({ other: numbers, mrn: numbers }, [...rule]).output).toEqual({ other: ['00123456'], mrn: ['[hidden]'] });
    expect(check({ other: numbers, mrn: numbers }, ['block', 'matches', rule[2]]).decision).toBe('block');
  });

  it('hides a value found by its label next to one found in the text', () => {
    const rule = ['redact', 'matches', 'mrn:\\s*\\d{8}'] as const;

    expect(check({ mrn: '00123456 (old MRN: 00999999)' }, [...rule]))
      .toMatchObject({ output: { mrn: '[hidden] (old [hidden])' }, redactions: 2 });
    expect(check({ id: '00123456' }, ['redact', 'matches', '(id: 00)?1234?']).output).toEqual({ id: '[hidden]56' });
  });

  it('hides a long value found by its label that is full of other matches', () => {
    const rule = ['redact', 'matches', '(ssn: [\\d ]+)|\\d'] as const;

    expect(check({ ssn: '1 '.repeat(200_000) }, [...rule])).toMatchObject({ output: { ssn: '[hidden]' }, redactions: 1 });
  });

  it('reads a list again under its name when the result leads back to it', () => {
    const result: { mrn: unknown[] } = { mrn: ['00123456'] };
    result.mrn.push(result);

    const checked = check(result, ['redact', 'matches', 'mrn:\\s*\\d{8}'], { field: 'output.mrn' });

    expect((checked.output as typeof result).mrn[0]).toBe('[hidden]');
  });

  it.each(['contains', 'matches'] as const)('does not take a name of one word for text with %s', (operator) => {
    expect(check({ password_changed: 'yesterday' }, ['block', operator, 'password']).decision).toBe('allow');
  });

  it.each([
    ['contains', 'AKIA'],
    ['matches', '\\bAKIA[0-9A-Z]{16}\\b'],
  ] as const)('takes a name with a digit, such as a key, for text with %s', (operator, value) => {
    expect(check({ users: { AKIAIOSFODNN7EXAMPLE: 'ann' } }, ['block', operator, value]).decision).toBe('block');
  });

  it('hides what a redact rule finds in a name of one word', () => {
    const result = { 4155550123: 'delivered', bluebird_budget: 5, plan: { bluebird: null } };

    expect(check(result, ['redact', 'matches', 'bluebird|\\d{10}']))
      .toMatchObject({ output: { '[hidden]': 'delivered', '[hidden]_budget': 5, plan: { '[hidden]': null } }, redactions: 3 });
  });

  it('redacts an email address used as a name', () => {
    const result = JSON.parse('{"total":3,"ann@example.com":{"plan":"pro"},"bo@example.com":2,"__proto__":{"to":"cy@example.com"}}');

    const { output, redactions } = check(result, ['redact', 'matches', EMAIL]);

    expect(JSON.stringify(output)).toBe('{"total":3,"[hidden]":{"plan":"pro"},"[hidden] 2":2,"__proto__":{"to":"[hidden]"}}');
    expect(redactions).toBe(3);
  });

  it('keeps every value when a hidden name is already taken', () => {
    const result = { 'ann@example.com': 1, '[hidden]': 2, '[hidden] 2': 3, 'bo@example.com': 4 };

    expect(check(result, ['redact', 'matches', EMAIL]).output)
      .toEqual({ '[hidden] 3': 1, '[hidden]': 2, '[hidden] 2': 3, '[hidden] 4': 4 });
  });

  it('hides a value found by a name that is hidden too', () => {
    const result = { 'ann@example.com': [4155550123], id: 4155550123 };

    expect(check(result, ['redact', 'matches', '[\\w.]+@[\\w.]+(: \\d+)?']).output)
      .toEqual({ '[hidden]': ['[hidden]'], id: 4155550123 });
  });

  it('reads a record that shows a new object each time once', () => {
    const ann = { toJSON: (): unknown => ({ email: 'ann@example.com', self: ann }) };

    expect(check(ann, ['redact', 'matches', EMAIL])).toMatchObject({
      decision: 'allow', output: { email: '[hidden]', self: { email: '[hidden]' } },
    });
  });

  it.each([
    ['output.at.by', EMAIL],
    ['output.bytes.0', '42'],
  ])('holds back %s, which it cannot hide without changing what the tool holds', (field, pattern) => {
    const result = { at: Object.assign(new Date(0), { by: 'ann@example.com' }), bytes: new Uint8Array([42]) };

    expect(check(result, ['redact', 'matches', pattern], { field })).toMatchObject({
      decision: 'block',
      output: null,
      reason: "Veto couldn't hide what this rule found in the result: A rule for results",
    });
    expect(result.at.by).toBe('ann@example.com');
    expect(result.bytes[0]).toBe(42);
  });

  it('does not hold back a result for a group of conditions that did not match', () => {
    const veto = Veto.fromRules({
      logLevel: 'silent',
      rules: [],
      outputRules: [{
        id: 'a-rule',
        name: 'A rule for results',
        enabled: true,
        action: 'redact',
        output_condition_groups: [
          [
            { field: 'output.kind', operator: 'equals', value: 'internal' },
            { field: 'output.at.by', operator: 'matches', value: EMAIL },
          ],
          [{ field: 'output.ssn', operator: 'matches', value: '\\d{3}-\\d{2}-\\d{4}' }],
        ],
        redact_with: '[hidden]',
      }],
    });
    const at = Object.assign(new Date(0), { by: 'ann@example.com' });

    expect(veto.validateOutput('any_tool', { kind: 'public', at, ssn: '123-45-6789' }))
      .toMatchObject({ decision: 'allow', output: { kind: 'public', at, ssn: '[hidden]' } });
    expect(veto.validateOutput('any_tool', { kind: 'internal', at, ssn: '123-45-6789' }).decision).toBe('block');
  });

  it('holds back what the second rule can\'t hide after the first one hid what it looks at', () => {
    const veto = Veto.fromRules({
      logLevel: 'silent',
      rules: [],
      outputRules: [
        {
          id: 'kind',
          name: 'Kinds are hidden',
          enabled: true,
          action: 'redact',
          output_conditions: [{ field: 'output.kind', operator: 'matches', value: 'internal' }],
        },
        {
          id: 'internal-emails',
          name: 'Internal results show no email addresses',
          enabled: true,
          action: 'redact',
          output_conditions: [
            { field: 'output.kind', operator: 'equals', value: 'internal' },
            { field: 'output.at.by', operator: 'matches', value: EMAIL },
          ],
        },
      ],
    });
    const at = Object.assign(new Date(0), { by: 'ann@example.com' });

    expect(veto.validateOutput('any_tool', { kind: 'internal', at }).decision).toBe('block');
  });

  it.each(['12345678', 12345678, 12345678n])('reads %s in the field that a rule names', (account) => {
    expect(check({ account, created: 20261227 }, ['redact', 'matches', '\\d{8}'], { field: 'output.account' }).output)
      .toEqual({ account: '[hidden]', created: 20261227 });
  });

  it('does not take a number without its name for text', () => {
    const result = { created: 20261227 };

    expect(check(result, ['redact', 'matches', '\\d{8}']).output).toBe(result);
  });
});
