/**
 * veto intercept — HTTP proxy for OpenAI and Anthropic streaming APIs.
 *
 * Intercepts tool calls in streaming responses (SSE format) and validates
 * them against Veto policies before forwarding to the client.
 *
 * Architecture — full buffering:
 *   1. Non-tool-call responses → passthrough chunks as they arrive
 *   2. Tool-call responses → buffer all chunks until stream signals completion
 *   3. Validate assembled tool call → allow (flush buffer) or block (synthetic error)
 *   4. Anything it can't check → block in strict mode, passthrough in log and shadow modes
 *
 * @module proxy/server
 */

import http from 'node:http';
import https from 'node:https';
import { URL } from 'node:url';
import { brotliDecompressSync, gunzipSync, inflateSync } from 'node:zlib';
import type { ProxyConfig } from './types.js';
import {
  finalizeToolCall,
  listPendingCalls,
  listToolCalls,
  mergeToolCallDeltas,
  parseSSELine,
  synthBlockedEvent,
  type OpenAIMessage,
  type PendingToolCall,
} from './interceptor.js';
import {
  finalizeAnthropicToolUse,
  mergeAnthropicToolUseDelta,
  parseAnthropicSSELines,
  synthAnthropicBlockedEvent,
  type AnthropicPendingToolUse,
} from './anthropic-interceptor.js';
import { EventReader, readEventData } from './sse.js';
import { Veto } from '../core/veto.js';
import { readToolArguments } from '../utils/tool-arguments.js';

const MAX_REQUEST_BODY_BYTES = 10 * 1024 * 1024; // 10 MB

function resolveFormat(config: ProxyConfig): 'openai' | 'anthropic' {
  const fmt = config.format ?? 'auto';
  if (fmt === 'openai' || fmt === 'anthropic') return fmt;
  return config.target.includes('anthropic') ? 'anthropic' : 'openai';
}

interface ProxiedToolCall {
  name: unknown;
  arguments: Record<string, unknown>;
}

type StreamMode = 'passthrough' | 'buffer' | 'overflow' | 'blocked';

/** Log and shadow modes pass on what the proxy can't check. */
function onlyRecords(veto: Veto): boolean {
  const { mode } = veto.getRuntimeInfo();
  return mode === 'log' || mode === 'shadow';
}

/** Asks Veto about each call, and says why the first one it refuses can't run. */
async function findRefusal(veto: Veto, calls: ProxiedToolCall[]): Promise<string | undefined> {
  for (const { name, arguments: args } of calls) {
    try {
      const result = await veto.guard(name as string, args);
      if (result.decision !== 'allow') {
        return result.reason ?? `Tool call '${String(name)}' blocked`;
      }
    } catch (err) {
      console.error('[veto intercept] Unexpected guard error:', err instanceof Error ? err.message : String(err));
      return 'Tool call validation failed';
    }
  }
  return undefined;
}

const DECOMPRESS: Record<string, (body: Buffer, options: { maxOutputLength: number }) => Buffer> = {
  gzip: gunzipSync,
  deflate: inflateSync,
  br: brotliDecompressSync,
};

/** Reads the JSON in a request, or returns null when it has none that Veto can read. */
function readRequestBody(body: Buffer, encoding = 'identity'): Record<string, unknown> | null {
  try {
    const decompress = DECOMPRESS[encoding.trim().toLowerCase()];
    const text = decompress ? decompress(body, { maxOutputLength: MAX_REQUEST_BODY_BYTES }) : body;
    return JSON.parse(text.toString('utf-8')) as Record<string, unknown>;
  } catch {
    return null;
  }
}

/** Says whether a request can get tool calls back. A stored prompt or assistant can bring its own tools. */
function asksForTools(body: Record<string, unknown> | null | undefined): boolean {
  if (!body) return false;
  const { tools, functions, prompt, assistant_id: assistant, requests } = body;
  return [tools, functions].some((list) => Array.isArray(list) && list.length > 0)
    || (typeof prompt === 'object' && prompt !== null && !Array.isArray(prompt))
    || typeof assistant === 'string'
    || (Array.isArray(requests) && requests.some((request) => asksForTools(request?.params)));
}

/** Files are sent as they are, and a provider doesn't look for tools in them. */
function isUpload(contentType = ''): boolean {
  return /^(multipart\/|audio\/|image\/|video\/|application\/(octet-stream|pdf))/i.test(contentType.trim());
}

/** Answers in the error format that both the OpenAI and the Anthropic packages show. */
function refuseRequest(clientRes: http.ServerResponse, reason: string): void {
  const body = JSON.stringify({
    type: 'error',
    error: { type: 'invalid_request_error', message: `[BLOCKED by veto] ${reason}` },
  });
  clientRes.writeHead(400, {
    'content-type': 'application/json',
    'content-length': Buffer.byteLength(body),
  });
  clientRes.end(body);
}

/** Returns the provider's headers for a body that may not have its original length. */
function headersFor(upstream: http.IncomingMessage, bodyLength?: number): http.OutgoingHttpHeaders {
  const headers: http.OutgoingHttpHeaders = { ...upstream.headers };
  delete headers['transfer-encoding'];
  delete headers['content-length'];
  if (bodyLength !== undefined) headers['content-length'] = bodyLength;
  return headers;
}

/**
 * Handle one proxied request.
 */
async function handleRequest(
  clientReq: http.IncomingMessage,
  clientRes: http.ServerResponse,
  config: ProxyConfig,
  veto: Veto,
): Promise<void> {
  const target = new URL(config.target);
  const reqUrl = clientReq.url ?? '/';
  const format = resolveFormat(config);

  const path = reqUrl.split('?')[0];
  const isBatch = format === 'anthropic' && path.includes('/v1/messages/batches');
  const isInterceptTarget = isBatch
    ? /\/results\/?$/.test(path)
    : path.includes(format === 'anthropic' ? '/v1/messages' : '/chat/completions');

  // Forward request headers, replacing host
  const headers: Record<string, string | string[] | undefined> = {
    ...clientReq.headers,
    host: target.host,
  };
  // Remove transfer-encoding since we may buffer the body
  delete headers['content-length'];
  if (isInterceptTarget) headers['accept-encoding'] = 'identity';

  // Collect request body with size limit
  const bodyChunks: Buffer[] = [];
  let bodySize = 0;
  let bodyLimitExceeded = false;
  for await (const chunk of clientReq) {
    const buf = chunk as Buffer;
    bodySize += buf.length;
    if (bodySize > MAX_REQUEST_BODY_BYTES) {
      bodyLimitExceeded = true;
      clientReq.destroy();
      break;
    }
    bodyChunks.push(buf);
  }
  if (bodyLimitExceeded) {
    clientRes.writeHead(413, { 'Content-Type': 'text/plain' });
    clientRes.end('Request body too large');
    return;
  }
  const body = Buffer.concat(bodyChunks);

  const parsedBody = readRequestBody(body, clientReq.headers['content-encoding']);
  const isUnreadable = body.length > 0 && parsedBody === null && !isUpload(clientReq.headers['content-type']);

  if (!isInterceptTarget && (isUnreadable || asksForTools(parsedBody))) {
    const checked = format === 'anthropic' ? '/v1/messages' : '/chat/completions';
    const problem = `veto intercept can't check tool calls from ${path}, only from ${checked}.`
      + (isUnreadable ? " It can't tell whether this request asks for any, because the request isn't JSON it can read." : '');
    if (!onlyRecords(veto)) {
      refuseRequest(clientRes, problem);
      return;
    }
    console.warn(`[veto intercept] ${problem}`);
  }

  const upstreamOptions: https.RequestOptions = {
    hostname: target.hostname,
    port: target.port || (target.protocol === 'https:' ? 443 : 80),
    path: reqUrl,
    method: clientReq.method,
    headers: {
      ...headers,
      'content-length': body.length.toString(),
    },
  };

  const upstreamLib = target.protocol === 'https:' ? https : http;

  await new Promise<void>((resolve, reject) => {
    const upstreamReq = upstreamLib.request(upstreamOptions, (upstreamRes) => {
      const encoding = upstreamRes.headers['content-encoding'] ?? 'identity';
      const isReadable = encoding === 'identity';
      if (isInterceptTarget && !isReadable) {
        const problem = `veto intercept can't check this answer, because the provider compressed it (${encoding}).`;
        if (!onlyRecords(veto)) {
          upstreamRes.resume();
          refuseRequest(clientRes, problem);
          resolve();
          return;
        }
        console.warn(`[veto intercept] ${problem}`);
      }

      if (!isInterceptTarget || !isReadable) {
        clientRes.writeHead(upstreamRes.statusCode ?? 200, upstreamRes.headers);
        upstreamRes.pipe(clientRes);
        upstreamRes.on('end', resolve);
        upstreamRes.on('error', reject);
        return;
      }

      const answer = isBatch
        ? interceptBatchResults(upstreamRes, clientRes, veto)
        : interceptAnswer(upstreamRes, clientRes, config, veto, format, parsedBody?.['stream'] === true);
      answer.then(resolve).catch(reject);
    });

    upstreamReq.on('error', (err) => {
      console.error('[veto intercept] Upstream connection error:', err.message);
      if (!clientRes.headersSent) {
        clientRes.writeHead(502, { 'Content-Type': 'text/plain' });
        clientRes.end('Bad Gateway');
      }
      reject(err);
    });

    upstreamReq.write(body);
    upstreamReq.end();
  });
}

const BYTE_ORDER_MARK = Buffer.from('\uFEFF');

/**
 * Says whether an answer starts like JSON. That tells more than its label and the request do: some providers
 * answer a stream request with plain JSON, and some label a stream as JSON. Takes off a byte order mark.
 */
function startsLikeJson(upstream: http.IncomingMessage): Promise<boolean> {
  return new Promise((resolve, reject) => {
    let start = Buffer.alloc(0);
    const readStart = (): void => {
      const chunk = upstream.read() as Buffer | null;
      if (chunk) start = Buffer.concat([start, chunk]);
      const isPartOfMark = start.length < 3 && BYTE_ORDER_MARK.subarray(0, start.length).equals(start);
      const rest = start.subarray(start.indexOf(BYTE_ORDER_MARK) === 0 ? 3 : 0);
      const text = rest.toString('utf-8').trimStart();
      // Only blanks so far, so what comes next decides.
      if (chunk && (isPartOfMark || text === '')) return;
      upstream.off('readable', readStart);
      if (rest.length > 0) upstream.unshift(rest);
      resolve(text.startsWith('{') || text.startsWith('['));
    };
    upstream.once('error', reject);
    upstream.on('readable', readStart);
  });
}

async function interceptAnswer(
  upstream: http.IncomingMessage,
  clientRes: http.ServerResponse,
  config: ProxyConfig,
  veto: Veto,
  format: 'openai' | 'anthropic',
  asksForStream: boolean,
): Promise<void> {
  const isStream = !(await startsLikeJson(upstream))
    && (asksForStream || (upstream.headers['content-type'] ?? '').includes('text/event-stream'));
  if (isStream) {
    clientRes.writeHead(upstream.statusCode ?? 200, headersFor(upstream));
    await (format === 'anthropic' ? interceptAnthropicSSEStream : interceptSSEStream)(upstream, clientRes, config, veto);
  } else {
    await (format === 'anthropic' ? interceptAnthropicNonStreamResponse : interceptNonStreamResponse)(upstream, clientRes, veto);
  }
}

/** Reads a whole answer. Settles it here when it isn't JSON, which an error page or an empty answer may be. */
async function readJsonResponse(
  upstream: http.IncomingMessage,
  clientRes: http.ServerResponse,
  veto: Veto,
): Promise<{ raw: Buffer; parsed: Record<string, unknown> } | undefined> {
  const chunks: Buffer[] = [];
  for await (const chunk of upstream) {
    chunks.push(chunk as Buffer);
  }
  const raw = Buffer.concat(chunks);
  try {
    return { raw, parsed: JSON.parse(raw.toString('utf-8')) as Record<string, unknown> };
  } catch {
    if (raw.length === 0 || (upstream.statusCode ?? 200) >= 400 || onlyRecords(veto)) {
      sendResponse(upstream, clientRes, raw);
    } else {
      refuseRequest(clientRes, "veto intercept can't check this answer, because it isn't JSON it can read.");
    }
    return undefined;
  }
}

function sendResponse(
  upstream: http.IncomingMessage,
  clientRes: http.ServerResponse,
  body: Buffer,
  statusCode = upstream.statusCode ?? 200,
): void {
  clientRes.writeHead(statusCode, headersFor(upstream, body.length));
  clientRes.end(body);
}

/**
 * Intercept a non-streaming chat completion response.
 * Buffer the full response, extract tool calls, validate, then forward or block.
 */
async function interceptNonStreamResponse(
  upstream: http.IncomingMessage,
  clientRes: http.ServerResponse,
  veto: Veto,
): Promise<void> {
  const response = await readJsonResponse(upstream, clientRes, veto);
  if (!response) return;

  const { raw, parsed } = response;
  const choices = Array.isArray(parsed['choices']) ? parsed['choices'] : [];
  const calls = choices.flatMap((choice: { message?: OpenAIMessage } | null) => (
    listToolCalls(choice?.message).map(({ name, input, isCustom }) => ({
      name,
      arguments: isCustom ? { input } : readToolArguments(input),
    }))
  ));

  const refusal = await findRefusal(veto, calls);
  if (refusal === undefined) {
    sendResponse(upstream, clientRes, raw);
    return;
  }

  const blockedResponse = {
    ...parsed,
    choices: [
      {
        index: 0,
        message: { role: 'assistant', content: `[BLOCKED by veto] ${refusal}` },
        finish_reason: 'stop',
      },
    ],
  };
  sendResponse(upstream, clientRes, Buffer.from(JSON.stringify(blockedResponse)), 200);
}

/** Calls `onLine` with each line of an SSE stream, in order. A line ends in \r\n, \n or \r. */
async function readLines(
  upstream: http.IncomingMessage,
  onLine: (line: string) => Promise<void>,
): Promise<void> {
  upstream.setEncoding('utf-8');
  let partial = '';
  for await (const chunk of upstream) {
    const lines = (partial + String(chunk)).split(/\r\n|\n|\r(?!$)/);
    partial = lines.pop() ?? '';
    for (const line of lines) {
      await onLine(line);
    }
  }
  if (partial !== '') await onLine(partial.replace(/\r$/, ''));
}

/** Holds back the part of a stream that has tool calls until Veto has checked them. */
class HeldStream {
  mode = 'passthrough' as StreamMode;
  private held: string[] = [];
  private heldBytes = 0;

  constructor(
    private readonly clientRes: http.ServerResponse,
    private readonly config: ProxyConfig,
    private readonly veto: Veto,
    private readonly describeBlock: (reason: string) => string,
  ) {}

  send(text: string): void {
    this.clientRes.write(text);
  }

  /** Keeps text back, or returns false when the limit is reached and nothing more is held. */
  hold(text: string): boolean {
    this.mode = 'buffer';
    this.held.push(text);
    this.heldBytes += Buffer.byteLength(text, 'utf-8');
    if (this.heldBytes <= this.config.maxBufferBytes) return true;

    const problem = `veto intercept can't check this answer, because it's over the limit of ${this.config.maxBufferBytes} bytes.`;
    console.warn(`[veto intercept] ${problem}`);
    if (onlyRecords(this.veto)) {
      this.release();
      this.mode = 'overflow';
    } else {
      this.block(`${problem} Raise it with --max-buffer.`);
    }
    return false;
  }

  /** Checks the calls that are held back, and lets them through or blocks them. */
  async settle(calls: ProxiedToolCall[]): Promise<void> {
    const refusal = await findRefusal(this.veto, calls);
    if (refusal === undefined) {
      this.release();
      this.mode = 'passthrough';
    } else {
      this.block(refusal);
    }
  }

  private release(): void {
    for (const text of this.held) this.send(text);
    this.held = [];
    this.heldBytes = 0;
  }

  private block(reason: string): void {
    this.held = [];
    this.send(this.describeBlock(reason));
    this.mode = 'blocked';
  }
}

/** Reads events until the answer ends. When it's cut off while calls are held back, those still get checked. */
async function readEvents(
  stream: HeldStream,
  upstream: http.IncomingMessage,
  onEvent: (lines: string[], text: string) => Promise<void>,
): Promise<void> {
  const events = new EventReader(onEvent);
  try {
    await readLines(upstream, (line) => events.read(line));
    await events.end();
  } catch (error) {
    if (stream.mode !== 'buffer') throw error;
    console.warn('[veto intercept] The provider cut its answer off:', error instanceof Error ? error.message : String(error));
  }
}

/**
 * Read the upstream SSE stream, buffer tool-call chunks, validate, then
 * either flush the buffer or send a synthetic error.
 */
async function interceptSSEStream(
  upstream: http.IncomingMessage,
  clientRes: http.ServerResponse,
  config: ProxyConfig,
  veto: Veto,
): Promise<void> {
  const pendingToolCalls = new Map<number, PendingToolCall>();
  const finishedChoices = new Set<number>();
  const stream = new HeldStream(clientRes, config, veto, (reason) => synthBlockedEvent(reason));

  const settle = async (): Promise<void> => {
    const calls = listPendingCalls(pendingToolCalls, 'argumentsRaw').map(finalizeToolCall);
    pendingToolCalls.clear();
    await stream.settle(calls);
  };

  await readEvents(stream, upstream, async (lines, text) => {
    if (stream.mode === 'blocked') return;

    const parsed = parseSSELine(`data: ${readEventData(lines)}`);
    if (stream.mode === 'overflow' || (stream.mode === 'passthrough' && !parsed.hasToolCalls)) {
      stream.send(text);
      return;
    }

    if (parsed.data) mergeToolCallDeltas(pendingToolCalls, parsed.data);
    for (const choice of parsed.finishedChoices ?? []) finishedChoices.add(choice);
    // Some providers end a tool call without finish_reason "tool_calls"
    const isFinished = parsed.done === true || (parsed.finishReasonToolCalls === true
      && [...pendingToolCalls.values()].every(({ choice }) => finishedChoices.has(choice ?? 0)));
    if (stream.hold(text) && isFinished) await settle();
  });

  if (stream.mode === 'buffer') await settle();
  clientRes.end();
}

/** Lists the tool calls in an Anthropic message. They're content blocks, where input is an object instead of text. */
function listToolUses(message: Record<string, unknown>): ProxiedToolCall[] {
  const content = Array.isArray(message['content']) ? message['content'] as Array<Record<string, unknown> | null> : [];
  return content
    .filter((block) => block?.['type'] === 'tool_use')
    .map((block) => ({ name: block?.['name'], arguments: readToolArguments(block?.['input']) }));
}

function blockMessage(message: Record<string, unknown>, reason: string): Record<string, unknown> {
  return { ...message, content: [{ type: 'text', text: `[BLOCKED by veto] ${reason}` }], stop_reason: 'end_turn' };
}

/** Checks one result of an Anthropic batch, and returns what the client may see of it. */
async function checkBatchResult(line: string, veto: Veto): Promise<string> {
  let entry: { result?: { message?: Record<string, unknown> } } | null;
  try {
    entry = JSON.parse(line) as typeof entry;
  } catch {
    return line;
  }
  const message = entry?.result?.message;
  if (!message) return line;

  const refusal = await findRefusal(veto, listToolUses(message));
  return refusal === undefined
    ? line
    : JSON.stringify({ ...entry, result: { ...entry?.result, message: blockMessage(message, refusal) } });
}

/** Intercept the results of an Anthropic batch, which come as one JSON object on each line. */
async function interceptBatchResults(
  upstream: http.IncomingMessage,
  clientRes: http.ServerResponse,
  veto: Veto,
): Promise<void> {
  clientRes.writeHead(upstream.statusCode ?? 200, headersFor(upstream));
  await readLines(upstream, async (line) => {
    clientRes.write(`${await checkBatchResult(line, veto)}\n`);
  });
  clientRes.end();
}

/** Intercept a non-streaming Anthropic Messages response. */
async function interceptAnthropicNonStreamResponse(
  upstream: http.IncomingMessage,
  clientRes: http.ServerResponse,
  veto: Veto,
): Promise<void> {
  const response = await readJsonResponse(upstream, clientRes, veto);
  if (!response) return;

  const { raw, parsed } = response;
  const refusal = await findRefusal(veto, listToolUses(parsed));
  if (refusal === undefined) {
    sendResponse(upstream, clientRes, raw);
    return;
  }
  sendResponse(upstream, clientRes, Buffer.from(JSON.stringify(blockMessage(parsed, refusal))), 200);
}

/**
 * Intercept an Anthropic SSE stream.
 *
 * Anthropic events come as `event: <type>\ndata: <json>\n\n` pairs.
 * Tool calls span content_block_start → content_block_delta(s) → content_block_stop.
 * We buffer from the first tool_use block start until message_stop, then validate.
 */
async function interceptAnthropicSSEStream(
  upstream: http.IncomingMessage,
  clientRes: http.ServerResponse,
  config: ProxyConfig,
  veto: Veto,
): Promise<void> {
  const pendingToolUses = new Map<number, AnthropicPendingToolUse>();
  let firstIndex = 0;
  const stream = new HeldStream(clientRes, config, veto, (reason) => synthAnthropicBlockedEvent(reason, firstIndex));

  const settle = async (): Promise<void> => {
    const calls = listPendingCalls(pendingToolUses, 'inputRaw').map(finalizeAnthropicToolUse);
    pendingToolUses.clear();
    await stream.settle(calls);
  };

  await readEvents(stream, upstream, async (lines, text) => {
    if (stream.mode === 'blocked') return;

    const parsed = parseAnthropicSSELines(lines);
    if (stream.mode === 'overflow' || (stream.mode === 'passthrough' && !parsed.hasToolUse)) {
      stream.send(text);
      return;
    }

    if (stream.mode === 'passthrough' && typeof parsed.data?.['index'] === 'number') {
      firstIndex = parsed.data['index'];
    }
    if (parsed.data && parsed.eventType) {
      mergeAnthropicToolUseDelta(pendingToolUses, parsed.data, parsed.eventType);
    }
    if (stream.hold(text) && parsed.messageStop) await settle();
  });

  if (stream.mode === 'buffer') await settle();
  clientRes.end();
}

/**
 * Start the veto intercept proxy server.
 * Returns a cleanup function that stops the server and destroys the Veto instance.
 */
export async function startProxyServer(config: ProxyConfig): Promise<() => Promise<void>> {
  const veto = await Veto.init({ configDir: config.configDir });

  return new Promise((resolve, reject) => {
    const server = http.createServer((req, res) => {
      handleRequest(req, res, config, veto).catch((err) => {
        if (!res.headersSent) {
          res.writeHead(500, { 'Content-Type': 'text/plain' });
          const detail = err instanceof Error ? err.message : String(err);
          console.error('[veto intercept] Internal proxy error:', detail);
          res.end('Internal proxy error');
        } else {
          // Part of the answer is out, so closing the connection is what tells the client it failed.
          res.destroy();
        }
      });
    });

    server.on('error', reject);
    server.listen(config.port, '127.0.0.1', () => {
      resolve(async () => {
        await new Promise<void>((r, e) => server.close((err) => (err ? e(err) : r())));
        veto.dispose();
      });
    });
  });
}
