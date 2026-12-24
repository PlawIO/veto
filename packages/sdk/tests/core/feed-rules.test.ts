import { describe, expect, it } from 'vitest';
import { Veto as BrowserVeto } from '../../src/browser/veto.js';
import { Veto } from '../../src/core/veto.js';
import { InMemoryFeedProvider } from '../../src/rules/feed-provider.js';
import type { FeedProvider, Rule } from '../../src/rules/types.js';

const DAY_MS = 24 * 60 * 60 * 1000;

function createFeed(refreshedAt: number): FeedProvider {
  const provider = new InMemoryFeedProvider();
  provider.put('known-scams', { data: ['scam@example.com'], refreshed_at_ms: refreshedAt });
  return provider;
}

function create(
  Build: typeof Veto,
  fallback: 'fail_open' | 'fail_closed',
  refreshedAt = Date.now(),
  feedProvider = createFeed(refreshedAt)
): Veto {
  const value = { kind: 'feed', feed_id: 'known-scams', version: 'latest', max_staleness_sec: 3600, fallback };
  const rule = {
    id: 'no-scams',
    name: 'No payments to known scams',
    enabled: true,
    severity: 'high',
    action: 'block',
    tools: ['pay'],
    conditions: [{ field: 'arguments.to', operator: 'in', value }],
  } as Rule;
  return Build.fromRules({ rules: [rule], feedProvider, logLevel: 'silent' });
}

describe.each([
  ['Node', Veto],
  ['browser', BrowserVeto as unknown as typeof Veto],
])('a rule that reads its list from a feed, %s build', (_build, Build) => {
  it.each(['fail_open', 'fail_closed'] as const)('uses the list, whatever happens without one (%s)', async (fallback) => {
    const veto = create(Build, fallback);

    expect((await veto.guard('pay', { to: 'scam@example.com' })).ruleId).toBe('no-scams');
    expect((await veto.guard('pay', { to: 'friend@example.com' })).decision).toBe('allow');
  });

  it('falls back when the list is too old', async () => {
    const yesterday = Date.now() - DAY_MS;

    expect((await create(Build, 'fail_closed', yesterday).guard('pay', { to: 'friend@example.com' })).decision).toBe('deny');
    expect((await create(Build, 'fail_open', yesterday).guard('pay', { to: 'scam@example.com' })).decision).toBe('allow');
  });

  it('falls back when the feed fails', async () => {
    const broken = { get: () => { throw new Error('down'); } };

    expect((await create(Build, 'fail_closed', undefined, broken).guard('pay', { to: 'friend@example.com' })).ruleId).toBe('no-scams');
    expect((await create(Build, 'fail_open', undefined, broken).guard('pay', { to: 'scam@example.com' })).decision).toBe('allow');
  });
});
