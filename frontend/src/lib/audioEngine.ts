/**
 * Ultra-low-latency browser AudioWorklet engine for Gemini 4 Live.
 *
 * Handles:
 * - Hardware-AEC microphone capture downsampled to 16 kHz 16-bit LE mono PCM.
 * - 24 kHz ring-buffered playback with instant (<10 ms) barge-in interruption flush.
 * - Zero-copy ArrayBuffer <-> Base64 conversion utilities.
 */

/**
 * Convert raw PCM bytes (`ArrayBuffer`) into a standard Base64 string.
 *
 * @param buffer - Raw 16-bit LE PCM byte buffer.
 * @returns Base64-encoded string for Gemini Live `sendRealtimeInput`.
 */
export function arrayBufferToBase64(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer);
  const chunkSize = 0x8000;
  let binary = '';
  for (let i = 0; i < bytes.length; i += chunkSize) {
    const slice = bytes.subarray(i, i + chunkSize);
    binary += String.fromCharCode(...slice);
  }
  return btoa(binary);
}

/**
 * Decode a Base64-encoded PCM audio payload from Gemini Live into an `ArrayBuffer`.
 *
 * @param base64 - Base64 string from `part.inlineData.data`.
 * @returns Raw PCM `ArrayBuffer` (24 kHz 16-bit LE mono).
 */
export function base64ToArrayBuffer(base64: string): ArrayBuffer {
  const binary = atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes.buffer;
}

import { DEFAULT_AUDIO_PREFERENCES, type AudioPreferences } from './audioConfig';

/** High-pass cutoff frequency (Hz) attenuating steady table-fan/AC rumble without thinning speech. */
const FAN_HIGHPASS_HZ = 120;
const FAN_HIGHPASS_Q = 0.707;

type AudioContextWithSinkId = AudioContext & {
  setSinkId?: (sinkId: string) => Promise<void>;
  sinkId?: string;
};

export interface AudioEngineCallbacks {
  /** Fired every 32 ms with a 16 kHz PCM Base64 chunk ready for Gemini Live. */
  onMicChunk: (base64Pcm: string, rms: number) => void;
  /** Fired periodically with Gemini output speaker amplitude (0..1) and active flag. */
  onSpeakerLevel: (rms: number, speaking: boolean) => void;
  /** Optional notice when a saved microphone or speaker is missing and falls back to default. */
  onDeviceFallback?: (message: string) => void;
}

export interface BufferedMicChunk {
  /** Base64-encoded 16 kHz 16-bit LE mono PCM audio chunk. */
  base64: string;
  /** Root-mean-square amplitude (0..1) computed by the AudioWorklet. */
  rms: number;
}

/**
 * Bounded FIFO ring buffer preserving the last `maxChunks` (default 3 × 32 ms = 96 ms)
 * of gated microphone PCM audio so speech onset syllables ("Stop!", "Wait…") are never
 * clipped when the Computer Use noise gate opens.
 */
export class MicPreBuffer {
  private readonly maxChunks: number;
  private buffer: BufferedMicChunk[] = [];

  /**
   * Create a new `MicPreBuffer`.
   *
   * @param maxChunks - Maximum number of chunks retained (clamped to `>= 1`).
   */
  constructor(maxChunks = 3) {
    this.maxChunks = Math.max(1, Math.floor(maxChunks));
  }

  /** Number of chunks currently buffered. */
  get size(): number {
    return this.buffer.length;
  }

  /**
   * Append a mic chunk, evicting the oldest entry if the ring is full.
   *
   * @param chunk - PCM chunk and RMS energy pair.
   */
  push(chunk: BufferedMicChunk): void {
    if (this.buffer.length >= this.maxChunks) {
      this.buffer.shift();
    }
    this.buffer.push(chunk);
  }

  /**
   * Return all buffered chunks in FIFO chronological order and clear the ring.
   *
   * @returns Chronological array of buffered PCM chunks.
   */
  drain(): BufferedMicChunk[] {
    if (this.buffer.length === 0) return [];
    const out = this.buffer;
    this.buffer = [];
    return out;
  }

  /** Discard all buffered chunks immediately. */
  clear(): void {
    this.buffer.length = 0;
  }
}

/**
 * Manages full-duplex Web Audio contexts and custom AudioWorklet nodes.
 */
export class LiveAudioEngine {
  private captureCtx: AudioContext | null = null;
  private captureSource: MediaStreamAudioSourceNode | null = null;
  private highPassFilter: BiquadFilterNode | null = null;
  private playbackCtx: AudioContextWithSinkId | null = null;
  private mediaStream: MediaStream | null = null;
  private captureNode: AudioWorkletNode | null = null;
  private playbackNode: AudioWorkletNode | null = null;
  private callbacks: AudioEngineCallbacks;
  private config: AudioPreferences;
  private captureEpoch = 0;
  private muted = false;
  private userMuted = false;
  private sessionActive = false;
  private approvalCaptureActive = false;

  /**
   * Create a new `LiveAudioEngine`.
   *
   * @param callbacks - Event listeners for outgoing mic chunks, speaker levels, and device fallbacks.
   * @param initialConfig - Optional initial microphone, speaker, and signal-processing settings.
   */
  constructor(callbacks: AudioEngineCallbacks, initialConfig?: Partial<AudioPreferences>) {
    this.callbacks = callbacks;
    this.config = { ...DEFAULT_AUDIO_PREFERENCES, ...initialConfig };
  }

  /**
   * Return a copy of the active audio configuration.
   */
  getConfig(): AudioPreferences {
    return { ...this.config };
  }

  /**
   * Update microphone, speaker, or DSP settings. When a session is active,
   * changes take effect live without disconnecting Gemini Live.
   *
   * @param next - Partial preference update.
   */
  async setConfig(next: Partial<AudioPreferences>): Promise<void> {
    const prev = this.config;
    const merged: AudioPreferences = { ...prev, ...next };
    this.config = merged;

    const captureDeviceOrDspChanged =
      merged.inputDeviceId !== prev.inputDeviceId ||
      merged.echoCancellation !== prev.echoCancellation ||
      merged.noiseSuppression !== prev.noiseSuppression ||
      merged.autoGainControl !== prev.autoGainControl;
    const fanFilterChanged = merged.fanFilterEnabled !== prev.fanFilterEnabled;
    const outputChanged = merged.outputDeviceId !== prev.outputDeviceId;
    const releasePolicyChanged = merged.releaseMicWhenMuted !== prev.releaseMicWhenMuted;

    if (outputChanged && this.playbackCtx) {
      await this.applyOutputSink(this.playbackCtx, merged.outputDeviceId);
    }

    if (fanFilterChanged && !captureDeviceOrDspChanged && this.captureCtx && this.captureSource && this.captureNode) {
      this.rewireCaptureGraph(this.captureCtx, this.captureSource, this.captureNode);
    }

    if (captureDeviceOrDspChanged && (this.captureNode || this.captureCtx)) {
      await this.openCapturePipeline(this.muted);
      return;
    }

    if (releasePolicyChanged && this.sessionActive && !this.approvalCaptureActive) {
      if (merged.releaseMicWhenMuted && this.userMuted) {
        await this.teardownCaptureOnly();
      } else if (!merged.releaseMicWhenMuted && !this.captureNode) {
        await this.openCapturePipeline(this.userMuted);
      }
    }
  }

  private buildAudioConstraints(useExactDeviceId: boolean): MediaTrackConstraints {
    const base: MediaTrackConstraints = {
      channelCount: 1,
      echoCancellation: this.config.echoCancellation,
      noiseSuppression: this.config.noiseSuppression,
      autoGainControl: this.config.autoGainControl,
    };
    if (useExactDeviceId && this.config.inputDeviceId) {
      base.deviceId = { exact: this.config.inputDeviceId };
    }
    return base;
  }

  private async acquireMediaStream(): Promise<MediaStream> {
    const hasExactDevice = Boolean(this.config.inputDeviceId);
    try {
      return await navigator.mediaDevices.getUserMedia({
        audio: this.buildAudioConstraints(hasExactDevice),
        video: false,
      });
    } catch (err) {
      const errName = err instanceof Error ? err.name : '';
      if (hasExactDevice && (errName === 'OverconstrainedError' || errName === 'NotFoundError')) {
        this.callbacks.onDeviceFallback?.('Selected microphone unavailable — using system default.');
        return await navigator.mediaDevices.getUserMedia({
          audio: this.buildAudioConstraints(false),
          video: false,
        });
      }
      throw err;
    }
  }

  private rewireCaptureGraph(
    ctx: AudioContext,
    source: MediaStreamAudioSourceNode,
    captureNode: AudioWorkletNode
  ): void {
    try {
      source.disconnect();
    } catch {}
    if (this.highPassFilter) {
      try {
        this.highPassFilter.disconnect();
      } catch {}
      this.highPassFilter = null;
    }
    if (this.config.fanFilterEnabled && typeof ctx.createBiquadFilter === 'function') {
      const filter = ctx.createBiquadFilter();
      filter.type = 'highpass';
      filter.frequency.value = FAN_HIGHPASS_HZ;
      filter.Q.value = FAN_HIGHPASS_Q;
      source.connect(filter);
      filter.connect(captureNode);
      this.highPassFilter = filter;
    } else {
      source.connect(captureNode);
    }
  }

  private async applyOutputSink(ctx: AudioContextWithSinkId, deviceId: string): Promise<void> {
    if (typeof ctx.setSinkId !== 'function') return;
    try {
      await ctx.setSinkId(deviceId || '');
    } catch {
      if (deviceId) {
        this.callbacks.onDeviceFallback?.('Selected speaker unavailable — using system default.');
        try {
          await ctx.setSinkId('');
        } catch {}
      }
    }
  }

  private async openCapturePipeline(initialMuted: boolean): Promise<void> {
    const epoch = ++this.captureEpoch;
    await this.teardownCaptureOnly();
    if (epoch !== this.captureEpoch) return;

    const stream = await this.acquireMediaStream();
    if (epoch !== this.captureEpoch) {
      for (const track of stream.getTracks()) track.stop();
      return;
    }

    const ctx = new AudioContext({ latencyHint: 'interactive' });
    this.mediaStream = stream;
    this.captureCtx = ctx;

    try {
      await ctx.audioWorklet.addModule('/worklets/pcm-capture-processor.js');
      if (epoch !== this.captureEpoch) {
        await this.teardownCaptureOnly();
        return;
      }
      const source = ctx.createMediaStreamSource(stream);
      const node = new AudioWorkletNode(ctx, 'pcm-capture-processor');
      this.captureSource = source;
      this.captureNode = node;
      this.muted = initialMuted;
      node.port.postMessage({ muted: initialMuted });
      node.port.onmessage = (event: MessageEvent<{ type: string; buffer?: ArrayBuffer; rms?: number }>) => {
        const msg = event.data;
        if (msg.type === 'pcm' && msg.buffer) {
          this.callbacks.onMicChunk(arrayBufferToBase64(msg.buffer), msg.rms ?? 0);
        }
      };
      this.rewireCaptureGraph(ctx, source, node);

      if (ctx.state === 'suspended') {
        await ctx.resume();
      }
    } catch (err) {
      if (epoch === this.captureEpoch) {
        await this.teardownCaptureOnly();
      }
      throw err;
    }
  }

  /**
   * Initialize microphone capture (using configured device + DSP/fan filter) and 24 kHz playback worklets.
   *
   * @param startMuted - If true, opens the session muted (e.g. Push-to-Talk mode).
   * @throws Error if microphone permission is denied or AudioWorklet loading fails.
   */
  async start(startMuted = false): Promise<void> {
    await this.stop();
    this.sessionActive = true;
    this.userMuted = startMuted;
    this.muted = this.approvalCaptureActive ? false : startMuted;

    // In Push-to-Talk / muted mode with hardware release enabled, skip opening mic until needed.
    const shouldSkipCaptureOpen = this.config.releaseMicWhenMuted && this.muted;
    if (!shouldSkipCaptureOpen) {
      await this.openCapturePipeline(this.muted);
    }

    // 24 kHz output AudioContext matches Gemini Live native output sample rate directly
    this.playbackCtx = new AudioContext({ sampleRate: 24000, latencyHint: 'interactive' }) as AudioContextWithSinkId;
    await this.applyOutputSink(this.playbackCtx, this.config.outputDeviceId);
    await this.playbackCtx.audioWorklet.addModule('/worklets/pcm-playback-processor.js');
    this.playbackNode = new AudioWorkletNode(this.playbackCtx, 'pcm-playback-processor');
    this.playbackNode.port.onmessage = (event: MessageEvent<{ type: string; rms?: number; speaking?: boolean }>) => {
      const msg = event.data;
      if (msg.type === 'rms') {
        this.callbacks.onSpeakerLevel(msg.rms ?? 0, Boolean(msg.speaking));
      }
    };
    this.playbackNode.connect(this.playbackCtx.destination);

    if (this.playbackCtx.state === 'suspended') {
      await this.playbackCtx.resume();
    }
  }

  /**
   * Mute or unmute microphone capture.
   * When `releaseMicWhenMuted` is enabled, muting closes the OS mic track (helpful for
   * Bluetooth headsets); otherwise it soft-mutes inside the AudioWorklet for zero-latency unmute.
   * While approval capture is active, the requested mute preference is recorded and restored
   * automatically when approval capture exits so PTT releases never cut off a spoken confirmation.
   *
   * @param muted - True to silence mic streaming to Live; false to resume.
   */
  setMuted(muted: boolean): void {
    this.userMuted = muted;
    if (this.approvalCaptureActive) return;
    this.muted = muted;

    if (this.config.releaseMicWhenMuted && this.sessionActive) {
      if (muted) {
        this.captureEpoch++;
        void this.teardownCaptureOnly();
      } else if (!this.captureNode) {
        void this.openCapturePipeline(false).catch(() => {
          this.callbacks.onDeviceFallback?.('Could not reopen microphone.');
        });
      } else {
        this.captureNode.port.postMessage({ muted: false });
      }
      return;
    }

    this.captureNode?.port.postMessage({ muted });
  }

  /**
   * Ensure live microphone PCM chunks are flowing strictly for a pending voice approval,
   * even when the Live session is muted, in Push-to-Talk mode, or completely idle.
   * Preserves `userMuted` so the previous mic state is restored when approval ends.
   *
   * @returns `true` if microphone capture is active, `false` if capture could not be opened.
   */
  async enterApprovalCapture(): Promise<boolean> {
    this.approvalCaptureActive = true;
    if (this.captureNode) {
      this.muted = false;
      this.captureNode.port.postMessage({ muted: false });
      if (this.captureCtx?.state === 'suspended') {
        await this.captureCtx.resume().catch(() => undefined);
      }
      return true;
    }

    try {
      await this.openCapturePipeline(false);
      return Boolean(this.captureNode);
    } catch {
      await this.teardownCaptureOnly();
      this.approvalCaptureActive = false;
      return false;
    }
  }

  /**
   * Exit approval capture mode and restore the exact prior Live session mute state
   * (or close temporary capture hardware when no Live session is running or when
   * `releaseMicWhenMuted` is enabled and the session is muted).
   */
  async exitApprovalCapture(): Promise<void> {
    if (!this.approvalCaptureActive) return;
    this.approvalCaptureActive = false;
    if (this.sessionActive && this.captureNode) {
      this.muted = this.userMuted;
      if (this.userMuted && this.config.releaseMicWhenMuted) {
        this.captureEpoch++;
        await this.teardownCaptureOnly();
        return;
      }
      this.captureNode.port.postMessage({ muted: this.userMuted });
      return;
    }
    if (!this.sessionActive) {
      this.captureEpoch++;
      await this.teardownCaptureOnly();
    }
  }

  private async teardownCaptureOnly(): Promise<void> {
    if (this.captureSource) {
      try {
        this.captureSource.disconnect();
      } catch {}
      this.captureSource = null;
    }
    if (this.highPassFilter) {
      try {
        this.highPassFilter.disconnect();
      } catch {}
      this.highPassFilter = null;
    }
    this.captureNode?.disconnect();
    this.captureNode = null;

    if (this.mediaStream) {
      for (const track of this.mediaStream.getTracks()) {
        track.stop();
      }
      this.mediaStream = null;
    }

    if (this.captureCtx) {
      await this.captureCtx.close().catch(() => undefined);
      this.captureCtx = null;
    }
  }

  /**
   * Queue a 24 kHz 16-bit LE PCM Base64 chunk for immediate playback.
   *
   * @param base64Pcm - Base64 audio payload from Gemini Live.
   */
  enqueuePlayback(base64Pcm: string): void {
    if (!this.playbackNode) return;
    if (this.playbackCtx?.state === 'suspended') {
      void this.playbackCtx.resume();
    }
    const buf = base64ToArrayBuffer(base64Pcm);
    this.playbackNode.port.postMessage({ type: 'pcm', buffer: buf }, [buf]);
  }

  /**
   * Immediately flush all buffered playback audio on barge-in interruption (`<10 ms`).
   */
  flushPlayback(): void {
    this.playbackNode?.port.postMessage({ type: 'clear' });
  }

  /**
   * Tear down microphone tracks and close both Web Audio contexts cleanly.
   */
  async stop(): Promise<void> {
    this.sessionActive = false;
    this.approvalCaptureActive = false;
    this.userMuted = false;
    this.muted = false;
    await this.teardownCaptureOnly();
    this.playbackNode?.disconnect();
    this.playbackNode = null;

    if (this.playbackCtx) {
      await this.playbackCtx.close().catch(() => undefined);
      this.playbackCtx = null;
    }
    this.callbacks.onSpeakerLevel(0, false);
  }
}
