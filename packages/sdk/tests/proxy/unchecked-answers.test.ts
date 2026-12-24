/**
 * Answers that carry a tool call in a way the proxy could miss.
 *
 * Each case sends a $12,000 transfer, which a rule blocks, and a $10 one.
 */
import http from 'node:http';
import zlib from 'node:zlib';
import type { AddressInfo } from 'node:net';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import { startProxyServer } from '../../src/proxy/server.js';

const TOOLS = [{ type: 'function', name: 'transfer_funds' }];
const CHAT = '/v1/chat/completions';
const MESSAGES = '/v1/messages';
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
  - id: block-shell
    name: Block deleting files
    action: block
    tools: [shell]
    conditions:
      - field: arguments.input
        operator: contains
        value: rm -rf
`;

let root = '';

function writeProject(mode: string, rules = RULES): string {
  const configDir = join(root, mode);
  mkdirSync(join(configDir, 'rules'), { recursive: true });
  writeFileSync(
    join(configDir, 'veto.config.yaml'),
    `version: "1.0"\nmode: ${mode}\nvalidation:\n  mode: local\nlogging:\n  level: silent\n`,
  );
  writeFileSync(join(configDir, 'rules', 'transfers.yaml'), rules);
  return configDir;
}

interface Answer {
  body: string;
  status?: number;
  stream?: boolean;
  /** What arrives on its own before the body. */
  before?: Array<string | Buffer>;
  /** The provider's connection breaks after the body. */
  cutOff?: boolean;
  headers?: http.OutgoingHttpHeaders;
}

interface Request {
  path?: string;
  format?: 'openai' | 'anthropic';
  body?: Record<string, unknown>;
  /** What the client sends in place of JSON. */
  raw?: { content: Buffer; headers: Record<string, string> };
  mode?: string;
  /** The rule file, when it isn't the one with the two rules. */
  rules?: string;
  maxBufferBytes?: number;
}

const MARK = Buffer.from('\uFEFF');

const listen = (server: http.Server): Promise<number> => new Promise((resolve) => {
  server.listen(0, '127.0.0.1', () => resolve((server.address() as AddressInfo).port));
});

/** Sends one request through the proxy to a provider that gives this answer. */
async function ask(answer: Answer, request: Request = {}): Promise<{ status: number; text: string; reachedProvider: boolean }> {
  let reachedProvider = false;
  const provider = http.createServer((req, res) => {
    reachedProvider = true;
    req.resume().on('end', async () => {
      const wantsGzip = /gzip/.test(String(req.headers['accept-encoding'] ?? ''));
      res.writeHead(answer.status ?? 200, {
        'content-type': answer.stream ? 'text/event-stream' : 'application/json',
        ...(wantsGzip ? { 'content-encoding': 'gzip' } : {}),
        ...answer.headers,
      });
      for (const piece of answer.before ?? []) {
        res.write(piece);
        await new Promise((resolve) => { setTimeout(resolve, 20); });
      }
      if (answer.cutOff) {
        res.write(answer.body);
        setTimeout(() => res.destroy(), 20);
        return;
      }
      res.end(wantsGzip ? zlib.gzipSync(answer.body) : answer.body);
    });
  });
  const providerPort = await listen(provider);
  const unused = http.createServer();
  const port = await listen(unused);
  await new Promise((resolve) => unused.close(resolve));

  const stop = await startProxyServer({
    port,
    target: `http://127.0.0.1:${providerPort}`,
    configDir: writeProject(request.mode ?? 'strict', request.rules),
    maxBufferBytes: request.maxBufferBytes ?? 1024 * 1024,
    format: request.format ?? 'openai',
  });
  try {
    // fetch asks for a compressed answer and unpacks it, like the OpenAI and Anthropic packages do.
    const response = await fetch(`http://127.0.0.1:${port}${request.path ?? CHAT}`, {
      method: 'POST',
      headers: request.raw?.headers ?? { 'content-type': 'application/json' },
      body: request.raw?.content ?? JSON.stringify(request.body ?? { stream: answer.stream ?? false, messages: [], tools: TOOLS }),
    });
    return { status: response.status, text: await response.text(), reachedProvider };
  } finally {
    provider.closeAllConnections();
    provider.close();
    await stop();
  }
}

const events = (...items: unknown[]): string => (
  items.map((item) => `data: ${typeof item === 'string' ? item : JSON.stringify(item)}\n\n`).join('')
);
const delta = (piece: unknown, finishReason: string | null = null) => ({
  choices: [{ index: 0, delta: piece, finish_reason: finishReason }],
});
const callStart = delta({ tool_calls: [{ index: 0, id: 'call_1', type: 'function', function: { name: 'transfer_funds', arguments: '' } }] });
const callArguments = (text: string) => delta({ tool_calls: [{ index: 0, function: { arguments: text } }] });
const message = (fields: Record<string, unknown>) => JSON.stringify({
  choices: [{ index: 0, finish_reason: 'tool_calls', message: { role: 'assistant', content: null, ...fields } }],
});
const claudeEvents = (...items: Array<Record<string, unknown>>): string => (
  items.map((item) => `event: ${String(item.type)}\ndata: ${JSON.stringify(item)}\n\n`).join('')
);
const claudeStart = (input: unknown = {}, index = 0) => ({
  type: 'content_block_start', index, content_block: { type: 'tool_use', id: 'toolu_1', name: 'transfer_funds', input },
});
const claudeInput = (text: string) => ({ type: 'content_block_delta', index: 0, delta: { type: 'input_json_delta', partial_json: text } });
const claudeStop = { type: 'content_block_stop', index: 0 };
const json = (amount: number): string => JSON.stringify({ amount });

/** One piece of a streamed answer that holds a whole call. */
const wholeCall = (name: string, args: string, { choice = 0, ...fields }: { choice?: number; index?: number; id?: string } = {}) => ({
  choices: [{ index: choice, delta: { tool_calls: [{ type: 'function', function: { name, arguments: args }, ...fields }] } }],
});
const finish = (choice = 0) => ({ choices: [{ index: choice, delta: {}, finish_reason: 'tool_calls' }] });
const plainStream = (amount: number): string => events(callStart, callArguments(json(amount)), finish(), '[DONE]');
const plainAnswer = (amount: number): string => (
  message({ tool_calls: [{ id: 'call_1', type: 'function', function: { name: 'transfer_funds', arguments: json(amount) } }] })
);
const claudeAnswer = (amount: number) => ({
  type: 'message', content: [{ type: 'tool_use', id: 'toolu_1', name: 'transfer_funds', input: { amount } }], stop_reason: 'tool_use',
});
const batchResult = (id: string, amount: number): string => (
  JSON.stringify({ custom_id: id, result: { type: 'succeeded', message: claudeAnswer(amount) } })
);
const ASKS_FOR_STREAM = { stream: true, messages: [], tools: TOOLS };
const BATCHES = `${MESSAGES}/batches`;

const CASES: Array<[string, (amount: number) => Answer, Request?]> = [
  ['a call in a second answer, after one without arguments', (amount) => ({ stream: true, body: events(wholeCall('get_time', '', { index: 0, id: 'a' }), wholeCall('transfer_funds', json(amount), { choice: 1, index: 0, id: 'b' }), finish(0), finish(1), '[DONE]') })],
  ['a call in a second answer that comes after the first has finished', (amount) => ({ stream: true, body: events(wholeCall('get_time', '{}', { index: 0, id: 'a' }), finish(0), wholeCall('transfer_funds', json(amount), { choice: 1, index: 0, id: 'b' }), finish(1), '[DONE]') })],
  ['the second of two calls without numbers', (amount) => ({ stream: true, body: events(wholeCall('get_time', '', { id: 'a' }), wholeCall('transfer_funds', json(amount), { id: 'b' }), finish(), '[DONE]') })],
  ['the second of two calls that share a number', (amount) => ({ stream: true, body: events(wholeCall('get_time', '', { index: 0, id: 'a' }), wholeCall('transfer_funds', json(amount), { index: 0, id: 'b' }), finish(), '[DONE]') })],
  ['the second of two calls to one tool that share a number', (amount) => ({ stream: true, body: events(wholeCall('transfer_funds', json(5), { index: 0, id: 'a' }), wholeCall('transfer_funds', json(amount), { index: 0, id: 'b' }), finish(), '[DONE]') })],
  ['a Claude stream without "event:" lines', (amount) => ({ stream: true, body: events(claudeStart(), claudeInput(json(amount)), claudeStop, { type: 'message_stop' }) }), { path: MESSAGES, format: 'anthropic' }],
  ['a Claude stream with two blocks that share a number', (amount) => ({ stream: true, body: claudeEvents(claudeStart({ amount }), { type: 'content_block_start', index: 0, content_block: { type: 'tool_use', id: 'toolu_2', name: 'get_time', input: {} } }, claudeStop, { type: 'message_stop' }) }), { path: MESSAGES, format: 'anthropic' }],
  ['an OpenAI stream', (amount) => ({ stream: true, body: events(callStart, callArguments(json(amount)), delta({}, 'tool_calls'), '[DONE]') })],
  ['a stream that finishes with "stop"', (amount) => ({ stream: true, body: events(callStart, callArguments(json(amount)), delta({}, 'stop'), '[DONE]') })],
  ['a stream that just ends', (amount) => ({ stream: true, body: events(callStart, callArguments(json(amount))) })],
  ['a stream without a last line break', (amount) => ({ stream: true, body: events(callStart, callArguments(json(amount))).trimEnd() })],
  ['a stream without spaces after "data:"', (amount) => ({ stream: true, body: events(callStart, callArguments(json(amount)), delta({}, 'tool_calls'), '[DONE]').replaceAll('data: ', 'data:') })],
  ['a stream in the older function_call format', (amount) => ({ stream: true, body: events(delta({ function_call: { name: 'transfer_funds', arguments: '' } }), delta({ function_call: { arguments: json(amount) } }), delta({}, 'function_call'), '[DONE]') })],
  ['a stream nobody asked for', (amount) => ({ stream: true, body: events(callStart, callArguments(json(amount)), '[DONE]') }), { body: { messages: [], tools: TOOLS } }],
  ['an answer that isn\'t streamed', (amount) => ({ body: message({ tool_calls: [{ id: 'call_1', type: 'function', function: { name: 'transfer_funds', arguments: json(amount) } }] }) })],
  ['arguments that are already an object', (amount) => ({ body: message({ tool_calls: [{ id: 'call_1', type: 'function', function: { name: 'transfer_funds', arguments: { amount } } }] }) })],
  ['the older function_call format', (amount) => ({ body: message({ function_call: { name: 'transfer_funds', arguments: json(amount) } }) })],
  ['a Claude stream', (amount) => ({ stream: true, body: claudeEvents(claudeStart(), claudeInput(json(amount)), claudeStop, { type: 'message_stop' }) }), { path: MESSAGES, format: 'anthropic' }],
  ['a Claude stream that just ends', (amount) => ({ stream: true, body: claudeEvents(claudeStart(), claudeInput(json(amount))) }), { path: MESSAGES, format: 'anthropic' }],
  ['a Claude stream with the whole input at the start', (amount) => ({ stream: true, body: claudeEvents(claudeStart({ amount }), claudeStop, { type: 'message_stop' }) }), { path: MESSAGES, format: 'anthropic' }],
  ['a Claude answer that isn\'t streamed', (amount) => ({ body: JSON.stringify({ content: [{ type: 'tool_use', id: 'toolu_1', name: 'transfer_funds', input: { amount } }], stop_reason: 'tool_use' }) }), { path: MESSAGES, format: 'anthropic' }],
  ['an event over several "data:" lines', (amount) => ({ stream: true, body: `${JSON.stringify(wholeCall('transfer_funds', json(amount)), null, 1).replace(/^/gm, 'data: ')}\n\ndata: [DONE]\n\n` })],
  ['a Claude event over several "data:" lines', (amount) => ({ stream: true, body: `event: content_block_start\n${JSON.stringify(claudeStart({ amount }), null, 1).replace(/^/gm, 'data: ')}\n\n${claudeEvents({ type: 'message_stop' })}` }), { path: MESSAGES, format: 'anthropic' }],
  ['a stream without empty lines', (amount) => ({ stream: true, body: plainStream(amount).replaceAll('\n\n', '\n') })],
  ['a stream with \\r as line breaks', (amount) => ({ stream: true, body: plainStream(amount).replaceAll('\n', '\r') })],
  ['a stream with \\r\\n as line breaks', (amount) => ({ stream: true, body: plainStream(amount).replaceAll('\n', '\r\n') })],
  ['a stream that starts with a byte order mark', (amount) => ({ stream: true, body: `\uFEFF${events(wholeCall('transfer_funds', json(amount)), '[DONE]')}` })],
  ['a stream labelled as JSON', (amount) => ({ body: plainStream(amount) }), { body: ASKS_FOR_STREAM }],
  ['an answer that starts with a byte order mark', (amount) => ({ body: `\uFEFF${plainAnswer(amount)}` })],
  ['a plain answer to a request for a stream', (amount) => ({ body: plainAnswer(amount) }), { body: ASKS_FOR_STREAM }],
  ['a plain answer labelled as a stream', (amount) => ({ stream: true, body: plainAnswer(amount) })],
  ['a plain answer after an empty line', (amount) => ({ before: ['\n'], body: plainAnswer(amount) }), { body: ASKS_FOR_STREAM }],
  ['a plain answer labelled as a stream after spaces', (amount) => ({ stream: true, before: [' ', '\r\n '], body: plainAnswer(amount) })],
  ['a plain answer after a byte order mark in two pieces', (amount) => ({ before: [MARK.subarray(0, 1), MARK.subarray(1)], body: plainAnswer(amount) }), { body: ASKS_FOR_STREAM }],
  ['a stream after an empty line', (amount) => ({ stream: true, before: ['\n'], body: plainStream(amount) })],
  ['a plain Claude answer to a request for a stream', (amount) => ({ body: JSON.stringify(claudeAnswer(amount)) }), { path: MESSAGES, format: 'anthropic', body: ASKS_FOR_STREAM }],
  ['an answer from a path that ends in a slash, when no tools are listed', (amount) => ({ body: plainAnswer(amount) }), { path: `${CHAT}/`, body: { messages: [] } }],
  ['the results of a Claude batch', (amount) => ({ body: `${batchResult('a', amount)}\n` }), { path: `${BATCHES}/msgbatch_1/results`, format: 'anthropic', body: {} }],
];

const UNREADABLE = '{"amount": 12000, "note": "a\nb"}';
const UNREADABLE_CASES: Array<[string, Answer, Request?]> = [
  ['an OpenAI stream', { stream: true, body: events(callStart, callArguments(UNREADABLE), delta({}, 'tool_calls'), '[DONE]') }],
  ['an OpenAI answer', { body: message({ tool_calls: [{ id: 'call_1', type: 'function', function: { name: 'transfer_funds', arguments: UNREADABLE } }] }) }],
  ['a Claude stream', { stream: true, body: claudeEvents(claudeStart(), claudeInput(UNREADABLE), claudeStop, { type: 'message_stop' }) }, { path: MESSAGES, format: 'anthropic' }],
];

describe('veto intercept', () => {
  beforeAll(() => { root = mkdtempSync(join(tmpdir(), 'veto-intercept-')); });
  afterAll(() => { rmSync(root, { recursive: true, force: true }); });

  it.each(CASES)('checks %s', async (_name, answer, request) => {
    const blocked = await ask(answer(12000), request);
    expect(blocked.text).toContain('[BLOCKED by veto]');
    expect(blocked.text).not.toContain('12000');

    const allowed = await ask(answer(10), request);
    expect(allowed.text).toContain('transfer_funds');
    expect(allowed.text).not.toContain('[BLOCKED by veto]');
  });

  it.each(UNREADABLE_CASES)('blocks arguments it can\'t read in %s', async (_name, answer, request) => {
    const { text } = await ask(answer, request);
    expect(text).toContain('its arguments are text instead of an object');
    expect(text).not.toContain('12000');
  });

  it.each<[string, Answer, Request?]>([
    ['an OpenAI stream', { stream: true, cutOff: true, body: events(callStart, callArguments('{"amount": 12000')) }],
    ['a Claude stream', { stream: true, cutOff: true, body: claudeEvents(claudeStart(), claudeInput('{"amount": 12000')) }, { path: MESSAGES, format: 'anthropic' }],
  ])('tells the client why when %s breaks off in the middle of a call', async (_name, answer, request) => {
    const { text } = await ask(answer, request);
    expect(text).toContain('[BLOCKED by veto]');
    expect(text).not.toContain('12000');
  });

  describe.each(['log', 'shadow'])('in %s mode', (mode) => {
    it.each(UNREADABLE_CASES)('passes on arguments it can\'t read in %s', async (_name, answer, request) => {
      const { text } = await ask(answer, { ...request, mode });
      expect(text).toContain('12000');
      expect(text).not.toContain('[BLOCKED by veto]');
    });

    it('passes on every call when it can\'t use the rules', async () => {
      const answer = { body: message({ tool_calls: [{ id: 'call_1', type: 'function', function: { name: 'transfer_funds', arguments: '{"amount":12000}' } }] }) };
      expect((await ask(answer, { mode, rules: 'rules: []\n' })).text).toBe(answer.body);
      expect((await ask(answer, { mode })).text).toContain('[BLOCKED by veto]');
    });
  });

  it('checks custom tools, which take plain text', async () => {
    const answer = (input: string): Answer => ({ body: message({ tool_calls: [{ id: 'call_1', type: 'custom', custom: { name: 'shell', input } }] }) });
    const stream = (input: string): Answer => ({
      stream: true,
      body: events(delta({ tool_calls: [{ index: 0, id: 'call_1', type: 'custom', custom: { name: 'shell', input: '' } }] }), delta({ tool_calls: [{ index: 0, custom: { input } }] }), delta({}, 'tool_calls'), '[DONE]'),
    });
    for (const create of [answer, stream]) {
      expect((await ask(create('rm -rf /'))).text).toContain('[BLOCKED by veto]');
      expect((await ask(create('ls'))).text).not.toContain('[BLOCKED by veto]');
    }
  });

  it('checks a tool name that comes in two pieces', async () => {
    const answer = (amount: number): Answer => ({
      stream: true,
      body: events(wholeCall('transfer_', '', { index: 0, id: 'a' }), wholeCall('funds', json(amount), { index: 0 }), finish(), '[DONE]'),
    });
    expect((await ask(answer(12000))).text).toContain('[BLOCKED by veto]');
    expect((await ask(answer(10))).text).not.toContain('[BLOCKED by veto]');
  });

  it('keeps the other results of a Claude batch', async () => {
    const { text } = await ask(
      { body: `${batchResult('small', 10)}\n${batchResult('large', 12000)}\n` },
      { path: `${BATCHES}/msgbatch_1/results`, format: 'anthropic', body: {} },
    );
    const [small, large] = text.trim().split('\n').map((line) => JSON.parse(line));
    expect(small).toEqual(JSON.parse(batchResult('small', 10)));
    expect(large.custom_id).toBe('large');
    expect(large.result.message.content).toEqual([{ type: 'text', text: expect.stringContaining('[BLOCKED by veto]') }]);
  });

  it('refuses a Claude batch with tools before it reaches the provider', async () => {
    const { status, text, reachedProvider } = await ask(
      { body: '{"id":"msgbatch_1"}' },
      { path: BATCHES, format: 'anthropic', body: { requests: [{ custom_id: 'a', params: { tools: TOOLS } }] } },
    );
    expect(status).toBe(400);
    expect(reachedProvider).toBe(false);
    expect(text).toContain("can't check tool calls from /v1/messages/batches");
  });

  it.each<[string, Answer, string, number]>([
    ['refuses an answer it can\'t read', { body: plainStream(12000) }, 'strict', 400],
    ['passes it on in log mode', { body: plainStream(12000) }, 'log', 200],
    ['passes on an error page', { status: 502, body: '<h1>Bad gateway</h1>' }, 'strict', 502],
    ['passes on an empty answer', { body: '' }, 'strict', 200],
  ])('%s', async (_name, answer, mode, status) => {
    const response = await ask(answer, { mode, body: { messages: [], tools: TOOLS } });
    expect(response.status).toBe(status);
    if (status === 400) expect(response.text).toContain("isn't JSON it can read");
    else expect(response.text).toBe(answer.body);
  });

  it.each<[string, Answer]>([
    ['an error', { status: 401, body: '{"error":{"message":"bad key"}}' }],
    ['an empty stream', { stream: true, body: '' }],
    ['an error page', { status: 502, body: '<h1>Bad gateway</h1>' }],
  ])('passes on %s when a stream was asked for', async (_name, answer) => {
    const response = await ask(answer, { body: ASKS_FOR_STREAM });
    expect(response.status).toBe(answer.status ?? 200);
    expect(response.text.trim()).toBe(answer.body);
  });

  it('puts the reason after the blocks a Claude client already has', async () => {
    const { text } = await ask({
      stream: true,
      body: claudeEvents(
        { type: 'content_block_start', index: 0, content_block: { type: 'thinking', thinking: '' } },
        { type: 'content_block_stop', index: 0 },
        claudeStart({ amount: 12000 }, 1),
        { type: 'message_stop' },
      ),
    }, { path: MESSAGES, format: 'anthropic' });
    expect(text).toContain('"index":1,"delta":{"type":"text_delta","text":"[BLOCKED by veto]');
    expect(text).toContain('"stop_reason":"end_turn"');
  });

  describe('with an answer over the limit', () => {
    const large = events(callStart, callArguments(JSON.stringify({ note: 'x'.repeat(4096), amount: 12000 })), delta({}, 'tool_calls'), '[DONE]');
    const largeClaude = claudeEvents(claudeStart(), claudeInput(JSON.stringify({ note: 'x'.repeat(4096), amount: 12000 })), claudeStop, { type: 'message_stop' });

    it.each<[string, string, Request]>([
      ['OpenAI', large, {}],
      ['Claude', largeClaude, { path: MESSAGES, format: 'anthropic' }],
    ])('blocks it in strict mode and passes it on in log mode (%s)', async (_name, body, request) => {
      const strict = await ask({ stream: true, body }, { ...request, maxBufferBytes: 1024 });
      expect(strict.text).toContain('over the limit of 1024 bytes');
      expect(strict.text).not.toContain('12000');

      const log = await ask({ stream: true, body }, { ...request, maxBufferBytes: 1024, mode: 'log' });
      expect(log.text).toContain('12000');
    });
  });

  describe('with a provider that compresses the answer anyway', () => {
    const answer: Answer = { body: message({ tool_calls: [] }), headers: { 'content-encoding': 'x-unknown' } };

    it('refuses it in strict mode', async () => {
      const { status, text } = await ask(answer);
      expect(status).toBe(400);
      expect(text).toContain('the provider compressed it (x-unknown)');
    });

    it('passes it on in log mode', async () => {
      expect((await ask(answer, { mode: 'log' })).status).toBe(200);
    });
  });

  describe('with an endpoint it can\'t check', () => {
    const answer: Answer = { body: JSON.stringify({ output: [{ type: 'function_call', name: 'transfer_funds', arguments: json(12000) }] }) };
    const path = '/v1/responses';

    it.each([
      ['tools', { input: 'hi', tools: TOOLS }],
      ['a stored prompt', { input: 'hi', prompt: { id: 'pmpt_1' } }],
      ['a stored assistant', { assistant_id: 'asst_1' }],
    ])('refuses a request with %s before it reaches the provider', async (_name, body) => {
      const { status, text, reachedProvider } = await ask(answer, { path, body });
      expect(status).toBe(400);
      expect(reachedProvider).toBe(false);
      expect(JSON.parse(text).error.message).toBe(
        "[BLOCKED by veto] veto intercept can't check tool calls from /v1/responses, only from /chat/completions.",
      );
    });

    it.each<[string, Buffer, Record<string, string>, RegExp]>([
      ['a compressed request', zlib.gzipSync(JSON.stringify({ input: 'hi', tools: TOOLS })), { 'content-type': 'application/json', 'content-encoding': 'gzip' }, /can't check tool calls from \/v1\/responses/],
      ['a request it cannot read', Buffer.from('tools=1'), { 'content-type': 'application/x-www-form-urlencoded' }, /isn't JSON it can read/],
    ])('refuses %s', async (_name, content, headers, says) => {
      const { status, text, reachedProvider } = await ask(answer, { path, raw: { content, headers } });
      expect(status).toBe(400);
      expect(reachedProvider).toBe(false);
      expect(text).toMatch(says);
    });

    it('passes on file uploads', async () => {
      const raw = { content: Buffer.from('--x\r\n\r\nfile\r\n--x--'), headers: { 'content-type': 'multipart/form-data; boundary=x' } };
      expect((await ask({ body: '{"id":"file-1"}' }, { path: '/v1/files', raw })).text).toBe('{"id":"file-1"}');
    });

    it('passes on requests without tools, and every request in log mode', async () => {
      expect((await ask({ body: '{"data":[]}' }, { path: '/v1/embeddings', body: { input: 'hi' } })).text).toBe('{"data":[]}');
      expect((await ask(answer, { path, body: { input: 'hi', tools: TOOLS }, mode: 'log' })).text).toContain('12000');
    });
  });
});
