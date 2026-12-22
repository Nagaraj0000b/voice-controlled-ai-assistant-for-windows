import { describe, expect, it } from 'vitest';
import { MicPreBuffer, arrayBufferToBase64, base64ToArrayBuffer } from './audioEngine';

describe('audioEngine PCM base64 utilities', () => {
  it('round-trips 16-bit LE PCM chunks without bit corruption', () => {
    const samples = new Int16Array([0, 1, -1, 16384, -16384, 32767, -32768, 42]);
    const b64 = arrayBufferToBase64(samples.buffer);
    const decoded = new Int16Array(base64ToArrayBuffer(b64));
    expect(Array.from(decoded)).toEqual(Array.from(samples));
  });
});

describe('MicPreBuffer rolling ring buffer', () => {
  it('keeps at most maxChunks in FIFO order and clears on drain/clear', () => {
    const ring = new MicPreBuffer(3);
    ring.push({ base64: 'c1', rms: 0.001 });
    ring.push({ base64: 'c2', rms: 0.002 });
    ring.push({ base64: 'c3', rms: 0.003 });
    ring.push({ base64: 'c4', rms: 0.004 });

    expect(ring.size).toBe(3);
    expect(ring.drain().map((c) => c.base64)).toEqual(['c2', 'c3', 'c4']);
    expect(ring.size).toBe(0);

    ring.push({ base64: 'c5', rms: 0.01 });
    ring.clear();
    expect(ring.size).toBe(0);
    expect(ring.drain()).toEqual([]);
  });
});
