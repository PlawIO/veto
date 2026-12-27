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
const SHOP_ONLY: Rule['conditions'] = [{ field: 'arguments.url', operator: 'contains', value: 'shop' }];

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
    const rule = atMost(1, 60, { conditions: SHOP_ONLY });
    await expect(decide([rule], [page('shop'), page('news'), page('news'), page('shop')]))
      .resolves.toEqual(['allow', 'allow', 'allow', 'deny']);
  });

  it('counts for each rule apart', async () => {
    await expect(decide([atMost(2, 60), atMost(3, 3600)], [page('a'), page('b'), page('c')]))
      .resolves.toEqual(['allow', 'allow', 'deny']);
  });

  it.each<[string, Rule, string[], string[]]>([
    ['still asks about a call over the limit', atMost(1, 60, { action: 'require_approval' }), ['a', 'b'], ['allow', 'require_approval']],
    ['counts a call once', atMost(2, 60, { conditions: SHOP_ONLY }), ['shop', 'news', 'shop'], ['allow', 'allow', 'deny']],
  ])('%s when its arguments change during the check', async (_title, rule, names, expected) => {
    const args: Record<string, unknown> = {};
    let left: string[] = [];
    const change = (): void => {
      const name = left.shift();
      if (name !== undefined) Object.assign(args, page(name));
    };
    const veto = Veto.fromRules({
      rules: [rule],
      validators: [() => {
        change();
        return { decision: 'allow' };
      }],
      logLevel: 'silent',
    });

    const decisions: string[] = [];
    while (decisions.length < expected.length) {
      left = [...names];
      change();
      decisions.push((await veto.guard('navigate', args)).decision);
    }

    expect(decisions).toEqual(expected);
  });

  it('counts a call once when the functions of a tool hand it on', async () => {
    const veto = Veto.fromRules({ rules: [atMost(2, 60, { conditions: SHOP_ONLY })], logLevel: 'silent' });
    const tool = veto.wrapTool({
      name: 'navigate',
      run: async ({ url }: { url: string }) => url,
      async invoke({ path }: { path: string }): Promise<string> { return await this.run({ url: `https://shop.example${path}` }); },
      async execute({ url }: { url: string }): Promise<string> { return await this.invoke({ path: new URL(url).pathname }); },
    });
    const open = async (): Promise<string> => await tool.execute({ url: 'https://shop.example/cart' });

    await expect(open()).resolves.toBe('https://shop.example/cart');
    await expect(open()).resolves.toBe('https://shop.example/cart');
    await expect(open()).rejects.toThrow('Rate limit exceeded');
  });

  it('stops a call it cannot check, even under the limit', async () => {
    const rule = atMost(5, 60, { conditions: [{ expression: 'arguments.total / arguments.count > 2' }] });
    await expect(decide([rule], [{ total: 9, count: 3 }, { total: 9, count: 0 }])).resolves.toEqual(['allow', 'deny']);
  });
});
