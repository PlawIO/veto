import { describe, expect, it } from 'vitest';
import { Veto } from '../../src/core/veto.js';
import { createSafeRegex } from '../../src/rules/condition-evaluator.js';
import { OUTPUT_PATTERNS } from '../../src/rules/patterns.js';

describe('OUTPUT_PATTERNS', () => {
  it.each(Object.entries(OUTPUT_PATTERNS))('%s passes the check Veto runs on every pattern', (_name, pattern) => {
    expect(createSafeRegex(pattern, 'i')).toBeTruthy();
  });

  it.each([
    '4111111111111111',
    '4111 1111 1111 1111',
    '4111-1111-1111-1111',
    '4111 - 1111 - 1111 - 1111',
    '3782 822463 10005',
    '4222222222222',
  ])('creditCard finds %s', (card) => {
    expect(`paid with ${card}, thanks`.match(new RegExp(OUTPUT_PATTERNS.creditCard))?.[0]).toBe(card);
  });

  it.each(['123456789012', '12345678901234567', '2026-12-23 10:15:00'])('creditCard leaves %s alone', (text) => {
    expect(new RegExp(OUTPUT_PATTERNS.creditCard).test(text)).toBe(false);
  });

  it('email finds addresses, and is quick with long text full of dashes', () => {
    const email = createSafeRegex(OUTPUT_PATTERNS.email, 'gi')!;

    expect('Ann <ann.lee+x@mail.example.co.uk>, bo@example.com.'.replace(email, '#')).toBe('Ann <#>, #.');
    const start = performance.now();
    'a-'.repeat(100_000).replace(email, '#');
    expect(performance.now() - start).toBeLessThan(2000);
  });

  it('creditCard keeps card numbers out of a tool result', () => {
    const veto = Veto.fromRules({
      rules: [],
      outputRules: [{
        id: 'redact-cards',
        name: 'Redact card numbers',
        action: 'redact',
        output_conditions: [{ field: 'output', operator: 'matches', value: OUTPUT_PATTERNS.creditCard }],
        redact_with: '[card]',
      }],
      logLevel: 'silent',
    });

    expect(veto.validateOutput('read_order', 'paid with 4111 1111 1111 1111').output).toBe('paid with [card]');
  });
});
