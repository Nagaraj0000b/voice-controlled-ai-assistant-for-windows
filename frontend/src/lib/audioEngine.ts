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

export interface AudioEngineCallbacks {
  /** Fired every 20 ms with a 16 kHz PCM Base64 chunk ready for Gemini Live. */
  onMicChunk: (base64Pcm: string, rms: number) => void;
  /** Fired periodically with Gemini output speaker amplitude (0..1) and active flag. */
  onSpeakerLevel: (rms: number, speaking: boolean) => void;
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
  private playbackCtx: AudioContext | null = null;
  private mediaStream: MediaStream | null = null;
  private captureNode: AudioWorkletNode | null = null;
  private playbackNode: AudioWorkletNode | null = null;
  private callbacks: AudioEngineCallbacks;
  private muted = false;
  private userMuted = false;
  private sessionActive = false;
  private approvalCaptureActive = false;

  /**
   * Create a new `LiveAudioEngine`.
   *
   * @param callbacks - Event listeners for outgoing mic chunks and speaker levels.
   */
  constructor(callbacks: AudioEngineCallbacks) {
    this.callbacks = callbacks;
  }

  /**
   * Initialize microphone capture (with AEC/NS/AGC) and 24 kHz playback worklets.
   *
   * @param startMuted - If true, opens the audio pipeline muted (e.g. Push-to-Talk mode).
   * @throws Error if microphone permission is denied or AudioWorklet loading fails.
   */
  async start(startMuted = false): Promise<void> {
    await this.stop();
    this.sessionActive = true;
    this.userMuted = startMuted;
    this.muted = this.approvalCaptureActive ? false : startMuted;

    this.mediaStream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
      video: false,
    });

    this.captureCtx = new AudioContext({ latencyHint: 'interactive' });
    await this.captureCtx.audioWorklet.addModule('/worklets/pcm-capture-processor.js');
    const source = this.captureCtx.createMediaStreamSource(this.mediaStream);
    this.captureNode = new AudioWorkletNode(this.captureCtx, 'pcm-capture-processor');
    this.captureNode.port.postMessage({ muted: this.muted });
    this.captureNode.port.onmessage = (event: MessageEvent<{ type: string; buffer?: ArrayBuffer; rms?: number }>) => {
      const msg = event.data;
      if (msg.type === 'pcm' && msg.buffer) {
        this.callbacks.onMicChunk(arrayBufferToBase64(msg.buffer), msg.rms ?? 0);
      }
    };
    source.connect(this.captureNode);

    // 24 kHz output AudioContext matches Gemini Live native output sample rate directly
    this.playbackCtx = new AudioContext({ sampleRate: 24000, latencyHint: 'interactive' });
    await this.playbackCtx.audioWorklet.addModule('/worklets/pcm-playback-processor.js');
    this.playbackNode = new AudioWorkletNode(this.playbackCtx, 'pcm-playback-processor');
    this.playbackNode.port.onmessage = (event: MessageEvent<{ type: string; rms?: number; speaking?: boolean }>) => {
      const msg = event.data;
      if (msg.type === 'rms') {
        this.callbacks.onSpeakerLevel(msg.rms ?? 0, Boolean(msg.speaking));
      }
    };
    this.playbackNode.connect(this.playbackCtx.destination);

    if (this.captureCtx.state === 'suspended') {
      await this.captureCtx.resume();
    }
    if (this.playbackCtx.state === 'suspended') {
      await this.playbackCtx.resume();
    }
  }

  /**
   * Mute or unmute microphone capture without tearing down the audio stream.
   * While approval capture is active, the requested mute preference is recorded
   * and restored automatically when approval capture exits so PTT releases never
   * cut off an in-flight spoken confirmation.
   *
   * @param muted - True to silence mic streaming to Live; false to resume.
   */
  setMuted(muted: boolean): void {
    this.userMuted = muted;
    if (this.approvalCaptureActive) return;
    this.muted = muted;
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
      this.mediaStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
        video: false,
      });

      this.captureCtx = new AudioContext({ latencyHint: 'interactive' });
      await this.captureCtx.audioWorklet.addModule('/worklets/pcm-capture-processor.js');
      const source = this.captureCtx.createMediaStreamSource(this.mediaStream);
      this.captureNode = new AudioWorkletNode(this.captureCtx, 'pcm-capture-processor');
      this.muted = false;
      this.captureNode.port.postMessage({ muted: false });
      this.captureNode.port.onmessage = (event: MessageEvent<{ type: string; buffer?: ArrayBuffer; rms?: number }>) => {
        const msg = event.data;
        if (msg.type === 'pcm' && msg.buffer) {
          this.callbacks.onMicChunk(arrayBufferToBase64(msg.buffer), msg.rms ?? 0);
        }
      };
      source.connect(this.captureNode);

      if (this.captureCtx.state === 'suspended') {
        await this.captureCtx.resume();
      }
      return true;
    } catch {
      await this.teardownCaptureOnly();
      this.approvalCaptureActive = false;
      return false;
    }
  }

  /**
   * Exit approval capture mode and restore the exact prior Live session mute state
   * (or close temporary capture hardware when no Live session is running).
   */
  async exitApprovalCapture(): Promise<void> {
    if (!this.approvalCaptureActive) return;
    this.approvalCaptureActive = false;
    if (this.sessionActive && this.captureNode) {
      this.muted = this.userMuted;
      this.captureNode.port.postMessage({ muted: this.userMuted });
      return;
    }
    if (!this.sessionActive) {
      await this.teardownCaptureOnly();
    }
  }

  private async teardownCaptureOnly(): Promise<void> {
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
