import { beforeEach, describe, expect, it } from 'vitest';
import { Veto } from '../index.js';
import { clearStore } from '../../rate-limiting/store.js';
import type { Rule } from '../../rules/types.js';

function atMost(calls: number, seconds: number, changes: Partial<Rule> = {}): Rule {
  return {
    id: `${calls}-in-${seconds}`,
    name: `At most ${calls} in ${seconds} seconds`,
    enabled: true,
    severity: 'medium',
    action: 'block',
    tools: ['navigate'],
    rate_limits: [{ scope: 'global', max_calls: calls, window_seconds: seconds }],
    ...changes,
  };
}

async function decide(rules: Rule[], calls: Array<Record<string, unknown>>): Promise<string[]> {
  const veto = Veto.fromRules({ rules, logLevel: 'silent' });
  const decisions: string[] = [];
  for (const args of calls) decisions.push((await veto.guard('navigate', args)).decision);
  return decisions;
}

const page = (name: string): Record<string, unknown> => ({ url: `https://${name}.example` });

describe('rate limits in the browser', () => {
  beforeEach(() => clearStore());

  it.each([
    ['block', 'deny'],
    ['require_approval', 'require_approval'],
    ['allow', 'deny'],
    ['log', 'allow'],
  ] as const)('answers calls over the limit of a rule with "%s" with "%s"', async (action, decision) => {
    await expect(decide([atMost(2, 60, { action })], [page('a'), page('b'), page('c')]))
      .resolves.toEqual(['allow', 'allow', decision]);
  });

  it('counts only the calls that match the conditions', async () => {
    const rule = atMost(1, 60, { conditions: [{ field: 'arguments.url', operator: 'contains', value: 'shop' }] });
    await expect(decide([rule], [page('shop'), page('news'), page('news'), page('shop')]))
      .resolves.toEqual(['allow', 'allow', 'allow', 'deny']);
  });

  it('counts for each rule apart', async () => {
    await expect(decide([atMost(2, 60), atMost(3, 3600)], [page('a'), page('b'), page('c')]))
      .resolves.toEqual(['allow', 'allow', 'deny']);
  });

  it('stops a call it cannot check, even under the limit', async () => {
    const rule = atMost(5, 60, { conditions: [{ expression: 'arguments.total / arguments.count > 2' }] });
    await expect(decide([rule], [{ total: 9, count: 3 }, { total: 9, count: 0 }])).resolves.toEqual(['allow', 'deny']);
  });
});
