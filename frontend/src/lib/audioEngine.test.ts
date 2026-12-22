import { afterEach, describe, expect, it, vi } from 'vitest';
import { LiveAudioEngine, MicPreBuffer, arrayBufferToBase64, base64ToArrayBuffer } from './audioEngine';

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

describe('LiveAudioEngine approval capture override', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function installWebAudioMocks() {
    const posted: Array<{ muted?: boolean }> = [];
    const trackStop = vi.fn();
    const ctxClose = vi.fn(async () => undefined);
    const ctxResume = vi.fn(async () => undefined);

    class FakeAudioWorkletNode {
      port = {
        postMessage: (msg: { muted?: boolean }) => posted.push(msg),
        onmessage: null as null | ((ev: MessageEvent) => void),
      };
      connect = vi.fn();
      disconnect = vi.fn();
    }

    class FakeAudioContext {
      state = 'running';
      audioWorklet = { addModule: vi.fn(async () => undefined) };
      destination = {};
      createMediaStreamSource = vi.fn(() => ({ connect: vi.fn() }));
      resume = ctxResume;
      close = ctxClose;
    }

    const getUserMedia = vi.fn(async () => ({
      getTracks: () => [{ stop: trackStop }],
    }));

    vi.stubGlobal('AudioContext', FakeAudioContext);
    vi.stubGlobal('AudioWorkletNode', FakeAudioWorkletNode);
    vi.stubGlobal('navigator', { mediaDevices: { getUserMedia } });

    return { posted, trackStop, ctxClose, getUserMedia };
  }

  it('temporarily unmutes muted/PTT Live session and restores muted state on exit', async () => {
    const { posted } = installWebAudioMocks();
    const engine = new LiveAudioEngine({
      onMicChunk: vi.fn(),
      onSpeakerLevel: vi.fn(),
    });

    await engine.start(true);
    expect(posted[0]).toEqual({ muted: true });

    const entered = await engine.enterApprovalCapture();
    expect(entered).toBe(true);
    expect(posted[posted.length - 1]).toEqual({ muted: false });

    // PTT release mid-approval must NOT re-mute capture while approval is active
    engine.setMuted(true);
    expect(posted[posted.length - 1]).toEqual({ muted: false });

    // Exiting approval restores user's muted state
    await engine.exitApprovalCapture();
    expect(posted[posted.length - 1]).toEqual({ muted: true });
    await engine.stop();
  });

  it('opens capture-only mic when idle and tears it down cleanly on exit', async () => {
    const { posted, trackStop, ctxClose, getUserMedia } = installWebAudioMocks();
    const engine = new LiveAudioEngine({
      onMicChunk: vi.fn(),
      onSpeakerLevel: vi.fn(),
    });

    const entered = await engine.enterApprovalCapture();
    expect(entered).toBe(true);
    expect(getUserMedia).toHaveBeenCalledTimes(1);
    expect(posted[0]).toEqual({ muted: false });

    await engine.exitApprovalCapture();
    expect(trackStop).toHaveBeenCalledTimes(1);
    expect(ctxClose).toHaveBeenCalledTimes(1);
  });
});
