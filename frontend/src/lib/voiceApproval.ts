/**
 * Voice-first approval controller powered by live 16 kHz PCM audio from `LiveAudioEngine`.
 *
 * Architecture:
 * - Reuses the already-open hardware-AEC/NS/AGC mic stream while gating chunks away from
 *   Gemini Live so spoken confirmations NEVER trigger `toolCallCancellation` on the
 *   in-flight tool call.
 * - Maintains a 320 ms pre-roll ring buffer so the first syllable of "Approve" or "Yes"
 *   is never clipped when VAD opens.
 * - Encodes each completed utterance into a standard 44-byte RIFF/WAVE 16 kHz mono 16-bit
 *   Base64 payload and classifies it via `POST /api/voice-approval/classify`
 *   (`gemini-3.5-flash-lite` + deterministic fail-closed negation guard).
 * - Continuous retry loop: on `'unclear'` (hesitation, noise, "wait"), emits a retry cue
 *   and immediately resumes listening until resolved, cancelled, or timed out.
 */

import type { VoiceApprovalState } from '../types/app';

export type VoiceApprovalDecision = 'approve' | 'deny' | 'unclear';

export interface VoiceApprovalStatusEvent {
  state: VoiceApprovalState;
  transcript?: string;
  message?: string;
}

export interface VoiceApprovalClassifyResult {
  decision: VoiceApprovalDecision;
  transcript: string;
  confidence: number;
  reason: string;
  latency_ms?: number;
}

export interface VoiceApprovalControllerOptions {
  /** Called to classify a captured WAV Base64 utterance on the backend. */
  classify: (audioWavBase64: string, actionSummary: string) => Promise<VoiceApprovalClassifyResult>;
  /** Fired on every state transition for live ApprovalStrip feedback. */
  onStatus?: (event: VoiceApprovalStatusEvent) => void;
  /** Fired when user voice is detected so pending TTS cue can barge-in immediately. */
  onBargeIn?: () => void;
  /** Fired once when a clear `approve` or `deny` decision is reached. */
  onDecision: (decision: 'approve' | 'deny', transcript: string) => void;
  /** Fired if backend classification fails so caller can optionally invoke offline fallback. */
  onClassifierError?: (err: unknown) => void;
  /** Action description passed as classifier context. */
  actionSummary: string;
  /** Sample rate of incoming 16-bit LE mono PCM chunks (default 16000 Hz). */
  sampleRate?: number;
  /** VAD RMS threshold to open speech capture (default 0.022). */
  speechThresholdRms?: number;
  /** Pre-roll audio retained before VAD trigger in milliseconds (default 320 ms). */
  preRollMs?: number;
  /** Trailing silence required to end an utterance in milliseconds (default 420 ms). */
  endSilenceMs?: number;
  /** Minimum utterance length required to dispatch to classifier (default 220 ms). */
  minSpeechMs?: number;
  /** Maximum utterance length before forcing dispatch (default 3800 ms). */
  maxSpeechMs?: number;
  /** Optional startup echo suppression window in milliseconds (default 150 ms). */
  startupSuppressMs?: number;
}

const TYPED_NEGATION_RE =
  /\b(?:don['’]?t|do\s+not|not|never|wait|hold\s+on|maybe|later|no|nope|nah|deny|cancel|stop|reject|abort|refuse|decline)\b/i;
const TYPED_DENY_RE =
  /\b(?:no|nope|nah|deny|denied|cancel|stop|don['’]?t|do\s+not|reject|abort|refuse|decline|never\s+mind)\b/i;
const TYPED_APPROVE_RE =
  /^(?:yes|yeah|yep|yup|approve|approved|allow|allowed|go\s+ahead|proceed|confirm|confirmed|do\s+it|run\s+it|sure|ok|okay|ok(?:ay)?,?\s+go\s+ahead|yes,?\s+go\s+ahead|yes,?\s+approve(?:\s+this\s+action)?|approve\s+this\s+action|go\s+for\s+it)[.!?]*$/i;

/**
 * Decode a Base64 string into a raw `Uint8Array`.
 *
 * @param base64 - Standard Base64-encoded PCM byte payload.
 * @returns Decoded bytes.
 */
function decodeBase64ToBytes(base64: string): Uint8Array {
  const binary = atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

/**
 * Encode raw bytes (`Uint8Array`) into a standard Base64 string.
 *
 * @param bytes - Raw WAV file bytes.
 * @returns Base64-encoded string.
 */
function encodeBytesToBase64(bytes: Uint8Array): string {
  const chunkSize = 0x8000;
  let binary = '';
  for (let i = 0; i < bytes.length; i += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize));
  }
  return btoa(binary);
}

/**
 * Wrap one or more 16-bit signed LE mono PCM chunks in a standard 44-byte RIFF/WAVE header.
 *
 * @param chunks - Ordered raw PCM byte chunks.
 * @param sampleRate - Audio sample rate in Hz (default 16000).
 * @returns Base64-encoded `audio/wav` payload.
 */
export function encodePcm16ChunksToWavBase64(chunks: Uint8Array[], sampleRate = 16000): string {
  let dataLen = 0;
  for (const c of chunks) dataLen += c.byteLength;
  const wav = new Uint8Array(44 + dataLen);
  const view = new DataView(wav.buffer);

  const writeAscii = (offset: number, str: string) => {
    for (let i = 0; i < str.length; i++) {
      wav[offset + i] = str.charCodeAt(i);
    }
  };

  writeAscii(0, 'RIFF');
  view.setUint32(4, 36 + dataLen, true);
  writeAscii(8, 'WAVE');
  writeAscii(12, 'fmt ');
  view.setUint32(16, 16, true); // PCM chunk size
  view.setUint16(20, 1, true); // AudioFormat = PCM
  view.setUint16(22, 1, true); // NumChannels = 1 (mono)
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true); // ByteRate = sampleRate * channels * 2
  view.setUint16(32, 2, true); // BlockAlign
  view.setUint16(34, 16, true); // BitsPerSample
  writeAscii(36, 'data');
  view.setUint32(40, dataLen, true);

  let offset = 44;
  for (const c of chunks) {
    wav.set(c, offset);
    offset += c.byteLength;
  }
  return encodeBytesToBase64(wav);
}

/**
 * Classify a short typed reply while an approval prompt is pending.
 * Fails closed against negations and ambiguous phrases.
 *
 * @param text - Raw user text submitted from the Pill input box.
 * @returns `'approve'`, `'deny'`, or `null` if the text is not a clear approval verdict.
 */
export function classifyTypedApprovalText(text: string): 'approve' | 'deny' | null {
  const cleaned = text.trim();
  if (!cleaned) return null;
  if (TYPED_NEGATION_RE.test(cleaned)) {
    return TYPED_DENY_RE.test(cleaned) ? 'deny' : null;
  }
  if (TYPED_APPROVE_RE.test(cleaned)) {
    return 'approve';
  }
  return null;
}

/**
 * Stateful, local-VAD voice approval listener that continuously captures utterances
 * and retries cleanly on `'unclear'` until resolved or cancelled.
 */
export class VoiceApprovalController {
  private readonly opts: Required<
    Pick<
      VoiceApprovalControllerOptions,
      | 'sampleRate'
      | 'speechThresholdRms'
      | 'preRollMs'
      | 'endSilenceMs'
      | 'minSpeechMs'
      | 'maxSpeechMs'
      | 'startupSuppressMs'
    >
  > &
    VoiceApprovalControllerOptions;

  private preRoll: Uint8Array[] = [];
  private preRollBytes = 0;
  private utterance: Uint8Array[] = [];
  private utteranceBytes = 0;
  private inSpeech = false;
  private speechMs = 0;
  private silenceMs = 0;
  private busyClassifying = false;
  private disposed = false;
  private startedAtMs = Date.now();
  private bargedIn = false;

  /**
   * Create a new `VoiceApprovalController`.
   *
   * @param options - Classifier hook, thresholds, and callbacks.
   */
  constructor(options: VoiceApprovalControllerOptions) {
    this.opts = {
      sampleRate: 16000,
      speechThresholdRms: 0.022,
      preRollMs: 320,
      endSilenceMs: 420,
      minSpeechMs: 220,
      maxSpeechMs: 3800,
      startupSuppressMs: 150,
      ...options,
    };
    this.opts.onStatus?.({
      state: 'listening',
      message: 'Listening · Say "Approve" or "Deny"',
    });
  }

  /**
   * Stop listening and discard any pending classification result.
   */
  dispose(): void {
    this.disposed = true;
    this.preRoll = [];
    this.preRollBytes = 0;
    this.utterance = [];
    this.utteranceBytes = 0;
    this.inSpeech = false;
  }

  /**
   * Feed a single 16 kHz 16-bit LE mono PCM Base64 chunk from `LiveAudioEngine`.
   *
   * @param base64Pcm - Raw Base64-encoded PCM chunk.
   * @param rms - Chunk root-mean-square energy (`0..1`).
   */
  pushMicChunk(base64Pcm: string, rms: number): void {
    if (this.disposed || this.busyClassifying) return;
    if (Date.now() - this.startedAtMs < this.opts.startupSuppressMs) return;

    let bytes: Uint8Array;
    try {
      bytes = decodeBase64ToBytes(base64Pcm);
    } catch {
      return;
    }
    if (bytes.byteLength === 0) return;

    const bytesPerMs = (this.opts.sampleRate * 2) / 1000;
    const chunkMs = bytes.byteLength / bytesPerMs;
    const maxPreRollBytes = Math.ceil(this.opts.preRollMs * bytesPerMs);

    if (!this.inSpeech) {
      this.preRoll.push(bytes);
      this.preRollBytes += bytes.byteLength;
      while (this.preRollBytes > maxPreRollBytes && this.preRoll.length > 1) {
        const dropped = this.preRoll.shift()!;
        this.preRollBytes -= dropped.byteLength;
      }

      if (rms >= this.opts.speechThresholdRms) {
        this.inSpeech = true;
        if (!this.bargedIn) {
          this.bargedIn = true;
          this.opts.onBargeIn?.();
        }
        this.utterance = [...this.preRoll];
        this.utteranceBytes = this.preRollBytes;
        this.speechMs = chunkMs;
        this.silenceMs = 0;
      }
      return;
    }

    this.utterance.push(bytes);
    this.utteranceBytes += bytes.byteLength;
    this.speechMs += chunkMs;

    if (rms >= this.opts.speechThresholdRms * 0.72) {
      this.silenceMs = 0;
    } else {
      this.silenceMs += chunkMs;
    }

    if (this.silenceMs >= this.opts.endSilenceMs || this.speechMs >= this.opts.maxSpeechMs) {
      const captured = this.utterance;
      const durMs = this.speechMs - this.silenceMs;
      this.utterance = [];
      this.utteranceBytes = 0;
      this.inSpeech = false;
      this.speechMs = 0;
      this.silenceMs = 0;

      if (durMs < this.opts.minSpeechMs || captured.length === 0) {
        return;
      }
      void this.dispatchUtterance(captured);
    }
  }

  private async dispatchUtterance(chunks: Uint8Array[]): Promise<void> {
    if (this.disposed || this.busyClassifying) return;
    this.busyClassifying = true;
    this.opts.onStatus?.({
      state: 'checking',
      message: 'Checking voice…',
    });

    try {
      const wavB64 = encodePcm16ChunksToWavBase64(chunks, this.opts.sampleRate);
      const res = await this.opts.classify(wavB64, this.opts.actionSummary);
      if (this.disposed) return;

      if (res.decision === 'approve' || res.decision === 'deny') {
        this.disposed = true;
        this.opts.onStatus?.({
          state: res.decision === 'approve' ? 'approved' : 'denied',
          transcript: res.transcript,
          message: res.decision === 'approve' ? 'Approved by voice' : 'Denied by voice',
        });
        this.opts.onDecision(res.decision, res.transcript);
        return;
      }

      // Unclear / hesitant / noise -> immediately resume listening without stalling!
      const heard = res.transcript ? `Heard "${res.transcript}" — ` : '';
      this.opts.onStatus?.({
        state: 'retry',
        transcript: res.transcript,
        message: `${heard}say Approve or Deny`,
      });
    } catch (err) {
      if (this.disposed) return;
      this.opts.onClassifierError?.(err);
    } finally {
      this.busyClassifying = false;
    }
  }
}
