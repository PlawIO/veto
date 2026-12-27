import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { stringify } from 'yaml';
import { readSentence } from '../../src/cli/sentence-rules.js';
import type { KnownTool } from '../../src/cli/sentence-checks.js';
import { UnclearSentenceError } from '../../src/cli/sentence-words.js';
import { Veto } from '../../src/core/veto.js';

const refund: KnownTool = { name: 'issue_refund', parameters: ['order_id', 'amount'] };
const transfer: KnownTool = { name: 'transfer_funds', parameters: ['to', 'amount'] };
const email: KnownTool = { name: 'send_email', parameters: ['to', 'subject'] };
const bash: KnownTool = { name: 'bash', parameters: ['command'] };
const shop = [refund, transfer, email, bash];

let testDir: string;

beforeEach(() => {
  testDir = mkdtempSync(join(tmpdir(), 'veto-sentence-'));
  mkdirSync(join(testDir, 'rules'));
  writeFileSync(join(testDir, 'veto.config.yaml'), 'version: "1.0"\nvalidation:\n  mode: local\nlogging:\n  level: silent\n');
});

afterEach(() => {
  rmSync(testDir, { recursive: true, force: true });
});

/** Saves what a sentence turns into and asks Veto about calls. */
async function decide(sentence: string, toolName: string, calls: readonly Record<string, unknown>[]): Promise<string[]> {
  const { rules } = readSentence(sentence, shop, []);
  writeFileSync(join(testDir, 'rules', 'sentence.yaml'), stringify({ version: '1.0', name: 'sentence', rules }));
  const veto = await Veto.init({ configDir: testDir });
  const results = await Promise.all(calls.map((call) => veto.guard(toolName, call)));
  return results.map(({ decision }) => decision);
}

describe('rules from sentences', () => {
  it.each([
    ['block issue_refund over $500', { 500: 'allow', 501: 'deny' }],
    ['block refunds of at least $500', { 499: 'allow', 500: 'deny' }],
    ['block refunds when the amount is > 500', { 500: 'allow', 501: 'deny' }],
    ['no refunds over $1,000', { 1000: 'allow', 1001: 'deny' }],
    ['never refund more than $1.5k', { 1500: 'allow', 1501: 'deny' }],
    ['refunds over €2 million are not allowed', { 2000000: 'allow', 2000001: 'deny' }],
    ['refunds are blocked', { 1: 'deny' }],
    ['allow refunds up to 100 dollars', { 100: 'allow', 101: 'deny' }],
    ['only allow refunds under $100', { 99: 'allow', 100: 'deny' }],
    ['refunds over $200 need a manager', { 200: 'allow', 201: 'require_approval' }],
    ['a manager must approve refunds over $200', { 200: 'allow', 201: 'require_approval' }],
    ["don't issue a refund over $200 without asking me", { 200: 'allow', 201: 'require_approval' }],
    ['never refund over $200 unless a person approves it', { 200: 'allow', 201: 'require_approval' }],
    ['Block refunds over $500. Ask me above $200.', { 200: 'allow', 300: 'require_approval', 501: 'deny' }],
    ['allow refunds but ask me over $200', { 200: 'allow', 201: 'require_approval' }],
    ['- block refunds over $500\n- ask before refunds over $200', { 200: 'allow', 300: 'require_approval', 501: 'deny' }],
  ])('%s', async (sentence, expected) => {
    const amounts = Object.keys(expected).map(Number);
    await expect(decide(sentence, 'issue_refund', amounts.map((amount) => ({ amount }))))
      .resolves.toEqual(Object.values(expected));
  });

  it('stops the command in the sentence and no other one', async () => {
    const calls = ['ls', 'rm notes.txt', 'rm -rf /', 'cd /tmp && rm   -rf build'].map((command) => ({ command }));
    await expect(decide('block rm -rf', 'bash', calls)).resolves.toEqual(['allow', 'allow', 'deny', 'deny']);
    await expect(decide('block "sudo" on bash', 'bash', [{ command: 'sudo ls' }, { command: 'ls pseudo' }]))
      .resolves.toEqual(['deny', 'allow']);
    await expect(decide('block "chmod 000 /etc"', 'bash', [{ command: 'chmod 000 /etc' }, { command: 'chmod 644 /etc' }]))
      .resolves.toEqual(['deny', 'allow']);
  });

  it('covers every tool in a list, and no tool that is not in it', async () => {
    const sentence = 'block refunds and transfers over $500';
    await expect(decide(sentence, 'transfer_funds', [{ amount: 501 }])).resolves.toEqual(['deny']);
    await expect(decide(sentence, 'issue_refund', [{ amount: 501 }])).resolves.toEqual(['deny']);
    await expect(decide(sentence, 'send_email', [{ amount: 501 }])).resolves.toEqual(['allow']);
  });

  it.each([
    ['only allow emails to @company.com', '"@company.com"'],
    ['never email more than 50 people at once', '"people at once"'],
    ['block transfers over $500 to unverified recipients', '"unverified recipients"'],
    ['never refund a production order', '"production order"'],
    ['do not send emails on weekends', '"weekends"'],
    ['block refunds over $500 a day', '"day"'],
    ['block refunds between $5 and $10', '"between $5 and $10"'],
    ['block everything but refunds', '"but"'],
    ['block git push --force', '"git"'],
  ])('writes nothing for "%s" and names what it does not understand', (sentence, unread) => {
    expect(() => readSentence(sentence, shop, [])).toThrow(`Veto doesn't understand ${unread}.`);
  });

  it.each([
    ['block refunds over 500', 'It isn\'t clear what 500 counts. Write "$500"'],
    ['block refunds but not transfers', "It isn't clear how issue_refund and transfer_funds belong together."],
    ['block refunds over $500 and transfers', "It isn't clear how issue_refund and transfer_funds belong together."],
    ['block refunds over $500 or under $5', 'It has more than one condition.'],
    ['block everything', "It isn't clear which tool that is about."],
    ["don't block refunds", "It isn't clear what to do with those calls"],
    ['allow refunds over $100', "It isn't clear which calls to stop."],
    ['block emails over $5', "It isn't clear which argument of send_email to look at. It has to and subject."],
    ['block refunds over 00', 'An amount has lost its first digits. Put the sentence in single quotes'],
    ['block refunds over ,000.', 'An amount has lost its first digits. Put the sentence in single quotes'],
    ['block refunds over 00.50', 'An amount has lost its first digits. Put the sentence in single quotes'],
    ['ask me when the amount is over 0', 'The amount is 0. If you typed one such as $50, put the sentence in single quotes'],
    ['block refunds over 0k', 'The amount is 0. If you typed one such as $50, put the sentence in single quotes'],
    ['', 'The sentence is empty.'],
  ])('writes nothing for "%s" and says why', (sentence, reason) => {
    expect(() => readSentence(sentence, shop, [])).toThrow(reason);
  });

  it('writes nothing at all when one of several instructions is unclear', () => {
    expect(() => readSentence('block refunds over $500, block transfers on weekends', shop, []))
      .toThrow(new UnclearSentenceError('In "block transfers on weekends": Veto doesn\'t understand "weekends".'));
  });

  it('asks for the full name when a word fits several tools', () => {
    const tools = ['delete_user', 'get_user'].map((name) => ({ name, parameters: [] }));
    expect(() => readSentence('block user', tools, [])).toThrow('"user" can mean delete_user or get_user.');
    expect(readSentence('block delete_user', tools, []).rules).toMatchObject([{ tools: ['delete_user'] }]);
  });

  it('writes a rule only for the tool that was given', () => {
    const wire = { name: 'wire_money', parameters: ['amount'] };
    expect(readSentence('block anything over $500', [wire], [], true).rules).toMatchObject([{ tools: ['wire_money'] }]);
    expect(() => readSentence('block transfer_funds over $500', [wire], [], true)).toThrow('"transfer_funds"');
  });

  it('looks at the argument that holds the amount, whatever it is called', () => {
    const read = (...parameters: string[]) => readSentence('block refunds over $500', [{ name: 'refund', parameters }], []);
    expect(read('id', 'refundAmount').rules[0].conditions).toMatchObject([{ field: 'arguments.refundAmount' }]);
    expect(read('id', 'total_usd').rules[0].conditions).toMatchObject([{ field: 'arguments.total_usd' }]);
    expect(() => read('id', 'amount_cents')).toThrow('It has id and amount_cents.');
  });

  it('says what a rule needs to work', () => {
    const unseen = readSentence('block refund_order over $500', [], []);
    expect(unseen.notes).toEqual([
      'Blocks refund_order when "amount" is over 500.',
      "Check the name refund_order: Veto didn't find that tool in this project.",
      'This only works if refund_order has an argument called "amount".',
    ]);
    expect(readSentence('block rm -rf', [bash], []).notes).toContain('The same command written another way still runs.');
  });

  it('warns when a shell may have cut an amount, and accepts a zero with a sign', () => {
    const cut = 'If you typed $ before 500, the start of the amount is missing. Put the sentence in single quotes.';
    expect(readSentence('block refunds when the amount is over 500', shop, []).notes).toContain(cut);
    expect(readSentence('block refunds over 500 USD', shop, []).notes).toContain(cut);
    expect(readSentence('block refunds over $500', shop, []).notes).toEqual(['Blocks issue_refund when "amount" is over 500.']);
    expect(readSentence('ask me about refunds over $0', shop, []).rules)
      .toMatchObject([{ conditions: [{ field: 'arguments.amount', operator: 'greater_than', value: 0 }] }]);
    expect(readSentence('ask me when quantity is over 0', [{ name: 'place_order', parameters: ['quantity'] }], []).rules)
      .toMatchObject([{ conditions: [{ field: 'arguments.quantity', operator: 'greater_than', value: 0 }] }]);
  });

  it('looks for a cut amount in sentences about trades too', () => {
    const order: KnownTool = { name: 'place_order', parameters: ['side', 'price', 'amount_usd'] };
    for (const sentence of ['skip markets under 0k volume', "don't buy above 0", 'block buys above 0 USD', 'block buys above 0 cents']) {
      expect(() => readSentence(sentence, [order], [])).toThrow('The amount is 0. If you typed one such as $50');
    }
    for (const [sentence, left] of [['skip markets under 500 volume', 500], ['block buys above 1 USD', 1], ['block buys above 0.85', 0.85]] as const) {
      expect(readSentence(sentence, [order], []).notes)
        .toContain(`If you typed $ before ${left}, the start of the amount is missing. Put the sentence in single quotes.`);
    }
    expect(readSentence('skip markets under $500 volume, block buys above 85 cents', [order], []).notes.join())
      .not.toContain('If you typed $');
  });

  it('writes no rule for a price or a volume in the wrong unit', () => {
    const order: KnownTool = { name: 'place_order', parameters: ['side', 'price', 'amount_usd'] };
    expect(() => readSentence('block buys above 1%', [order], [])).toThrow('Use cents (e.g. "85 cents")');
    expect(() => readSentence('skip markets under 50 cents volume', [order], [])).toThrow("Veto doesn't understand");
  });

  it('numbers a rule whose id is taken by a different one, and keeps the id of the same one', () => {
    const [first] = readSentence('block refunds over $500', shop, []).rules;
    expect(readSentence('block refunds over $500', shop, [first]).rules[0].id).toBe(first.id);
    expect(readSentence('block refunds of at least $500', shop, [first]).rules[0].id).toBe(`${first.id}-1`);
  });
});
