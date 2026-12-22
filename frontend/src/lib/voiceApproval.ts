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
  /** Fired continuously with incoming mic RMS (`0..1`) for live level metering. */
  onLevel?: (rms: number) => void;
  /** Fired when user voice is detected so pending TTS cue can barge-in immediately. */
  onBargeIn?: () => void;
  /** Fired once when a clear `approve` or `deny` decision is reached. */
  onDecision: (decision: 'approve' | 'deny', transcript: string) => void;
  /** Fired after repeated classifier failures so caller can invoke offline fallback. */
  onClassifierError?: (err: unknown) => void;
  /** Action description passed as classifier context. */
  actionSummary: string;
  /** Spoken approval keyword hint shown to user (default `"Approve"`). */
  approveHint?: string;
  /** Spoken deny keyword hint shown to user (default `"Deny"`). */
  denyHint?: string;
  /** Sample rate of incoming 16-bit LE mono PCM chunks (default 16000 Hz). */
  sampleRate?: number;
  /**
   * Optional fixed VAD RMS threshold. When omitted, adaptive noise-floor VAD
   * tracks room ambience and opens cleanly on quiet laptop/headset mics.
   */
  speechThresholdRms?: number;
  /** Pre-roll audio retained before VAD trigger in milliseconds (default 360 ms). */
  preRollMs?: number;
  /** Trailing silence required to end an utterance in milliseconds (default 360 ms). */
  endSilenceMs?: number;
  /** Minimum utterance length required to dispatch to classifier (default 100 ms). */
  minSpeechMs?: number;
  /** Maximum utterance length before forcing dispatch (default 4200 ms). */
  maxSpeechMs?: number;
  /** Optional startup echo suppression window in milliseconds (default 150 ms). */
  startupSuppressMs?: number;
  /** Maximum consecutive transient classifier errors retried before escalating (default 2). */
  maxTransientErrors?: number;
}

const TYPED_NEGATION_RE =
  /\b(?:don['’]?t|do\s+not|not|never|never\s+mind|wait|hold\s+on|maybe|later|no|nope|nah|nay|no\s+thanks|no\s+way|deny|cancel|stop|pause|forget\s+it|leave\s+it|reject|abort|refuse|decline)\b/i;
const TYPED_DENY_RE =
  /\b(?:no|nope|nah|nay|no\s+thanks|no\s+way|deny|denied|cancel|stop|pause|block|skip|forget\s+it|leave\s+it|don['’]?t|do\s+not|reject|abort|refuse|decline|never\s+mind)\b/i;
const TYPED_APPROVE_RE =
  /^(?:yes|yeah|yep|yup|ya|approve|approved|allow|allowed|go\s+ahead|go|proceed|confirm|confirmed|continue|resume|grant|accept|permit|do\s+it|do\s+that|run\s+it|sure|fine|cool|great|alright|all\s+right|sounds\s+good|looks\s+good|of\s+course|absolutely|definitely|please|yes\s+please|ok|okay|okey|ok(?:ay)?,?\s+go\s+ahead|yes,?\s+go\s+ahead|yes,?\s+approve(?:\s+this\s+action)?|approve\s+this\s+action|go\s+for\s+it)[.!?]*$/i;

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
 * Format a technical pending approval payload into a short, natural spoken prompt
 * optimized for low-latency TTS cues without reading raw JSON or long paths.
 *
 * @param toolName - Tool or confirmation identifier awaiting user verdict.
 * @param args - Sanitized arguments attached to the confirmation.
 * @param kind - Optional semantic category (`'tool'`, `'budget'`, `'preempt'`).
 * @returns Crisp spoken confirmation question.
 */
export function formatSpokenApprovalPrompt(
  toolName: string,
  args: Record<string, unknown>,
  kind?: 'tool' | 'budget' | 'preempt'
): string {
  if (kind === 'budget' || toolName === 'budget_confirm') {
    const pct = typeof args.pct === 'number' && Number.isFinite(args.pct) ? Math.round(args.pct) : null;
    return pct !== null
      ? `Session budget reached ${pct} percent. Say continue or pause.`
      : 'Session budget checkpoint. Say continue or pause.';
  }
  if (kind === 'preempt' || toolName === 'preempt_resume') {
    return 'Paused because you typed. Say resume or cancel.';
  }
  if (toolName === 'close_window') {
    const target = String(args.title_or_process ?? args.reason ?? 'this window').trim().slice(0, 60);
    return `Approve closing ${target}?`;
  }
  if (toolName === 'run_command') {
    return 'Approve running PowerShell command? Say okay or no.';
  }
  if (toolName === 'system_power') {
    const act = String(args.action ?? 'power action').replace(/_/g, ' ').trim();
    return `Approve ${act}?`;
  }
  if (toolName === 'launch_app') {
    const target = String(args.target ?? 'this app').trim().slice(0, 50);
    return `Approve launching ${target}?`;
  }
  const rawSummary =
    (typeof args.reason === 'string' && args.reason.trim()) ||
    toolName.replace(/^computer_use:/, '').replace(/[_:]/g, ' ').trim() ||
    'this action';
  const summary = rawSummary.slice(0, 90);
  return `Approve ${summary}? Say okay or no.`;
}

/**
 * Stateful, adaptive-VAD voice approval listener with TTS echo guard, continuous
 * retry loop on `'unclear'`, and transient classifier error resilience.
 */
export class VoiceApprovalController {
  private readonly opts: Required<
    Pick<
      VoiceApprovalControllerOptions,
      | 'sampleRate'
      | 'preRollMs'
      | 'endSilenceMs'
      | 'minSpeechMs'
      | 'maxSpeechMs'
      | 'startupSuppressMs'
      | 'approveHint'
      | 'denyHint'
      | 'maxTransientErrors'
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
  private paused = false;
  private startedAtMs = Date.now();
  private bargedIn = false;
  private noiseFloor = 0.005;
  private promptSpeaking = false;
  private promptTailUntilMs = 0;
  private bargeInChunks = 0;
  private consecutiveErrors = 0;

  /**
   * Create a new `VoiceApprovalController`.
   *
   * @param options - Classifier hook, thresholds, hints, and callbacks.
   */
  constructor(options: VoiceApprovalControllerOptions) {
    this.opts = {
      sampleRate: 16000,
      preRollMs: 360,
      endSilenceMs: 360,
      minSpeechMs: 100,
      maxSpeechMs: 4200,
      startupSuppressMs: 150,
      approveHint: 'Approve',
      denyHint: 'Deny',
      maxTransientErrors: 2,
      ...options,
    };
    this.emitListening();
  }

  /**
   * Notify the controller whether local TTS is actively speaking the approval prompt
   * so speaker bleed never self-triggers VAD or interrupts the spoken question.
   * Deliberate loud user speech still triggers barge-in cleanly.
   *
   * @param speaking - `true` when TTS playback begins; `false` when it ends or errors.
   */
  setPromptSpeaking(speaking: boolean): void {
    if (this.disposed) return;
    if (speaking) {
      this.promptSpeaking = true;
      this.bargeInChunks = 0;
      this.inSpeech = false;
      this.utterance = [];
      this.utteranceBytes = 0;
      this.speechMs = 0;
      this.silenceMs = 0;
      this.opts.onStatus?.({
        state: 'speaking_prompt',
        message: 'Speaking prompt…',
      });
      return;
    }
    this.promptSpeaking = false;
    this.bargeInChunks = 0;
    this.promptTailUntilMs = Date.now() + 240;
    if (!this.busyClassifying && !this.paused) {
      this.emitListening();
    }
  }

  /**
   * Temporarily pause or resume VAD capture (used around offline SAPI fallback so
   * two microphone recognizers never race).
   *
   * @param paused - `true` to pause listening; `false` to resume.
   */
  setPaused(paused: boolean): void {
    if (this.disposed) return;
    this.paused = paused;
    if (paused) {
      this.inSpeech = false;
      this.utterance = [];
      this.utteranceBytes = 0;
      this.speechMs = 0;
      this.silenceMs = 0;
      this.bargeInChunks = 0;
      return;
    }
    if (!this.busyClassifying) {
      this.emitListening();
    }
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

  private getOpenThreshold(): number {
    if (typeof this.opts.speechThresholdRms === 'number') {
      return this.opts.speechThresholdRms;
    }
    return Math.max(0.009, Math.min(0.045, this.noiseFloor * 2.6));
  }

  private isDefaultHints(): boolean {
    return (
      this.opts.approveHint.toLowerCase() === 'approve' &&
      this.opts.denyHint.toLowerCase() === 'deny'
    );
  }

  private getHintPhrase(): string {
    return this.isDefaultHints()
      ? 'Say "Approve" / "Okay" or "No" / "Deny"'
      : `Say "${this.opts.approveHint}" or "${this.opts.denyHint}"`;
  }

  private emitListening(): void {
    this.opts.onStatus?.({
      state: 'listening',
      message: `Listening · ${this.getHintPhrase()}`,
    });
  }

  /**
   * Feed a single 16 kHz 16-bit LE mono PCM Base64 chunk from `LiveAudioEngine`.
   *
   * @param base64Pcm - Raw Base64-encoded PCM chunk.
   * @param rms - Chunk root-mean-square energy (`0..1`).
   */
  pushMicChunk(base64Pcm: string, rms: number): void {
    if (this.disposed || this.paused) return;
    this.opts.onLevel?.(rms);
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

    const pushPreRoll = () => {
      this.preRoll.push(bytes);
      this.preRollBytes += bytes.byteLength;
      while (this.preRollBytes > maxPreRollBytes && this.preRoll.length > 1) {
        const dropped = this.preRoll.shift()!;
        this.preRollBytes -= dropped.byteLength;
      }
    };

    // Keep pre-roll fresh while a previous utterance is in flight so immediate retries aren't clipped.
    if (this.busyClassifying) {
      pushPreRoll();
      return;
    }

    const openThreshold = this.getOpenThreshold();

    // Suppress speaker echo during TTS prompt playback while allowing sustained loud barge-in.
    if (this.promptSpeaking || Date.now() < this.promptTailUntilMs) {
      const bargeInThreshold = Math.max(openThreshold * 2.8, 0.065);
      if (rms >= bargeInThreshold) {
        this.bargeInChunks += 1;
        pushPreRoll();
        if (this.bargeInChunks >= 3) {
          this.promptSpeaking = false;
          this.promptTailUntilMs = 0;
          this.bargeInChunks = 0;
          if (!this.bargedIn) {
            this.bargedIn = true;
            this.opts.onBargeIn?.();
          }
          this.inSpeech = true;
          this.utterance = [...this.preRoll];
          this.utteranceBytes = this.preRollBytes;
          this.speechMs = chunkMs;
          this.silenceMs = 0;
          this.opts.onStatus?.({
            state: 'hearing',
            message: 'Hearing you…',
          });
        }
      } else {
        this.bargeInChunks = 0;
      }
      return;
    }

    if (!this.inSpeech) {
      if (typeof this.opts.speechThresholdRms !== 'number' && rms < openThreshold) {
        this.noiseFloor = Math.max(0.002, Math.min(0.03, this.noiseFloor * 0.92 + Math.min(rms, 0.05) * 0.08));
      }
      pushPreRoll();

      if (rms >= openThreshold) {
        this.inSpeech = true;
        if (!this.bargedIn) {
          this.bargedIn = true;
          this.opts.onBargeIn?.();
        }
        this.utterance = [...this.preRoll];
        this.utteranceBytes = this.preRollBytes;
        this.speechMs = chunkMs;
        this.silenceMs = 0;
        this.opts.onStatus?.({
          state: 'hearing',
          message: 'Hearing you…',
        });
      }
      return;
    }

    this.utterance.push(bytes);
    this.utteranceBytes += bytes.byteLength;
    this.speechMs += chunkMs;

    if (rms >= openThreshold * 0.65) {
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
        this.emitListening();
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
      this.consecutiveErrors = 0;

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
      const retryHint = this.isDefaultHints()
        ? 'say Approve / Okay or No / Deny'
        : `say ${this.opts.approveHint} or ${this.opts.denyHint}`;
      this.opts.onStatus?.({
        state: 'retry',
        transcript: res.transcript,
        message: `${heard}${retryHint}`,
      });
    } catch (err) {
      if (this.disposed) return;
      this.consecutiveErrors += 1;
      if (this.consecutiveErrors <= this.opts.maxTransientErrors) {
        const retryHint = this.isDefaultHints()
          ? 'say Approve / Okay or No / Deny'
          : `say ${this.opts.approveHint} or ${this.opts.denyHint}`;
        this.opts.onStatus?.({
          state: 'retry',
          message: `Retrying voice check — ${retryHint}`,
        });
      } else {
        this.opts.onClassifierError?.(err);
      }
    } finally {
      this.busyClassifying = false;
    }
  }
}
