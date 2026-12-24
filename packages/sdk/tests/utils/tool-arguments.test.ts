import { describe, expect, it } from 'vitest';
import { serializeArguments } from '../../src/utils/tool-arguments.js';

describe('serializeArguments', () => {
  it('writes the bytes of a file as base64', () => {
    const bytes = new Uint8Array([0, 1, 2, 3]);

    expect(JSON.parse(serializeArguments({
      bytes,
      part: bytes.subarray(1),
      buffer: Buffer.from(bytes),
      nested: { bytes },
      large: new Uint8Array(100_000).fill(255),
    })!)).toEqual({
      bytes: 'AAECAw==',
      part: 'AQID',
      buffer: 'AAECAw==',
      nested: { bytes: 'AAECAw==' },
      large: Buffer.alloc(100_000, 255).toString('base64'),
    });
  });
});
