/**
 * Splits a stream of server-sent events into events.
 *
 * @module proxy/sse
 */

/** The data of an event, which can take several lines. */
export function readEventData(lines: readonly string[]): string {
  return lines
    .filter((line) => line.startsWith('data:'))
    .map((line) => line.slice(5).trim())
    .join('\n');
}

function isWhole(data: string): boolean {
  if (data === '[DONE]') return true;
  try {
    JSON.parse(data);
    return true;
  } catch {
    return false;
  }
}

/**
 * Groups lines into events. An empty line ends an event. So does the next data
 * once the data so far is complete, because some providers leave out the empty line.
 */
export class EventReader {
  private lines: string[] = [];

  constructor(private readonly onEvent: (lines: string[], text: string) => Promise<void>) {}

  async read(line: string): Promise<void> {
    if (line === '') {
      await this.finish('\n');
      return;
    }
    if (line.startsWith('data:') && isWhole(readEventData(this.lines))) await this.finish('');
    this.lines.push(line);
  }

  async end(): Promise<void> {
    if (this.lines.length > 0) await this.finish('');
  }

  private async finish(ending: string): Promise<void> {
    const { lines } = this;
    this.lines = [];
    await this.onEvent(lines, lines.map((line) => `${line}\n`).join('') + ending);
  }
}
