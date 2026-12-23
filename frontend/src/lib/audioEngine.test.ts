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

  it('applies exact inputDeviceId, DSP flags, 120 Hz fan filter, and playback setSinkId', async () => {
    const createdFilters: Array<{ type: string; frequency: { value: number }; Q: { value: number }; connect: ReturnType<typeof vi.fn>; disconnect: ReturnType<typeof vi.fn> }> = [];
    const setSinkId = vi.fn(async () => undefined);
    const trackStop = vi.fn();

    class FakeAudioWorkletNode {
      port = {
        postMessage: vi.fn(),
        onmessage: null as null | ((ev: MessageEvent) => void),
      };
      connect = vi.fn();
      disconnect = vi.fn();
    }

    class FakeAudioContext {
      state = 'running';
      audioWorklet = { addModule: vi.fn(async () => undefined) };
      destination = {};
      setSinkId = setSinkId;
      createMediaStreamSource = vi.fn(() => ({ connect: vi.fn(), disconnect: vi.fn() }));
      createBiquadFilter = vi.fn(() => {
        const filter = {
          type: 'lowpass',
          frequency: { value: 350 },
          Q: { value: 1 },
          connect: vi.fn(),
          disconnect: vi.fn(),
        };
        createdFilters.push(filter);
        return filter;
      });
      resume = vi.fn(async () => undefined);
      close = vi.fn(async () => undefined);
    }

    const getUserMedia = vi.fn(async () => ({
      getTracks: () => [{ stop: trackStop }],
    }));

    vi.stubGlobal('AudioContext', FakeAudioContext);
    vi.stubGlobal('AudioWorkletNode', FakeAudioWorkletNode);
    vi.stubGlobal('navigator', { mediaDevices: { getUserMedia } });

    const engine = new LiveAudioEngine(
      { onMicChunk: vi.fn(), onSpeakerLevel: vi.fn() },
      {
        inputDeviceId: 'laptop-mic-id',
        outputDeviceId: 'bt-stereo-id',
        echoCancellation: false,
        noiseSuppression: true,
        autoGainControl: false,
        fanFilterEnabled: true,
      }
    );

    await engine.start(false);
    expect(getUserMedia).toHaveBeenCalledWith({
      audio: {
        channelCount: 1,
        deviceId: { exact: 'laptop-mic-id' },
        echoCancellation: false,
        noiseSuppression: true,
        autoGainControl: false,
      },
      video: false,
    });
    expect(createdFilters).toHaveLength(1);
    expect(createdFilters[0].type).toBe('highpass');
    expect(createdFilters[0].frequency.value).toBe(120);
    expect(setSinkId).toHaveBeenCalledWith('bt-stereo-id');

    await engine.stop();
  });

  it('falls back to system default mic when saved deviceId is unplugged', async () => {
    installWebAudioMocks();
    const onDeviceFallback = vi.fn();
    const getUserMedia = vi
      .fn()
      .mockRejectedValueOnce(Object.assign(new Error('missing'), { name: 'NotFoundError' }))
      .mockResolvedValueOnce({ getTracks: () => [{ stop: vi.fn() }] });
    vi.stubGlobal('navigator', { mediaDevices: { getUserMedia } });

    const engine = new LiveAudioEngine(
      { onMicChunk: vi.fn(), onSpeakerLevel: vi.fn(), onDeviceFallback },
      { inputDeviceId: 'unplugged-mic' }
    );

    await engine.start(false);
    expect(getUserMedia).toHaveBeenCalledTimes(2);
    expect(getUserMedia.mock.calls[1][0]).toEqual({
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
      video: false,
    });
    expect(onDeviceFallback).toHaveBeenCalledTimes(1);
    await engine.stop();
  });

  it('releases capture hardware on mute when releaseMicWhenMuted is enabled', async () => {
    const { trackStop, getUserMedia } = installWebAudioMocks();
    const engine = new LiveAudioEngine(
      { onMicChunk: vi.fn(), onSpeakerLevel: vi.fn() },
      { releaseMicWhenMuted: true }
    );

    await engine.start(true);
    expect(getUserMedia).toHaveBeenCalledTimes(0);

    engine.setMuted(false);
    await Promise.resolve();
    await new Promise((r) => setTimeout(r, 10));
    expect(getUserMedia).toHaveBeenCalledTimes(1);

    engine.setMuted(true);
    await new Promise((r) => setTimeout(r, 10));
    expect(trackStop).toHaveBeenCalledTimes(1);

    await engine.stop();
  });
});
