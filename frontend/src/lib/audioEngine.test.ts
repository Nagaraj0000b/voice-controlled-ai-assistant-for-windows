import { describe, expect, it } from 'vitest';
import { arrayBufferToBase64, base64ToArrayBuffer } from './audioEngine';

describe('audioEngine PCM base64 utilities', () => {
  it('round-trips 16-bit LE PCM chunks without bit corruption', () => {
    const samples = new Int16Array([0, 1, -1, 16384, -16384, 32767, -32768, 42]);
    const b64 = arrayBufferToBase64(samples.buffer);
    const decoded = new Int16Array(base64ToArrayBuffer(b64));
    expect(Array.from(decoded)).toEqual(Array.from(samples));
  });
});
