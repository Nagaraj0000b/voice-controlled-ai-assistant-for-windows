/**
 * Gemini Live (`v1beta`) bidirectional WebSocket client with per-model capability
 * gating (`gemini-4-live` default, `gemini-live-1`, `gemini-2.5-flash-native-audio`),
 * anti-drift language code hints, and context-preserving `refreshSessionContext`.
 */

import {
  EndSensitivity,
  GoogleGenAI,
  MediaResolution,
  Modality,
  StartSensitivity,
  ThinkingLevel,
  type FunctionDeclaration,
  type LiveConnectConfig,
  type LiveServerMessage,
  type Session,
} from '@google/genai';

import { buildSystemInstruction, buildToolDeclarations } from './toolSchemas';

export type ReasoningLevel = 'minimal' | 'low' | 'medium' | 'high';
export type VadSpeed = 'snap' | 'balanced' | 'patient';
export type ConnectionState = 'idle' | 'connecting' | 'live' | 'resuming' | 'error';

export interface LiveModelSpec {
  id: string;
  label: string;
  supportsThinkingLevel: boolean;
  supportsNonBlocking: boolean;
  supportsProactiveVideo: boolean;
  supportsLanguageCode: boolean;
}

export const LIVE_MODELS: ReadonlyArray<LiveModelSpec> = [
  {
    id: 'gemini-live-1',
    label: 'gemini-live-1 (Latest)',
    supportsThinkingLevel: true,
    supportsNonBlocking: true,
    supportsProactiveVideo: false,
    supportsLanguageCode: true,
  },
  {
    id: 'gemini-4-live',
    label: 'gemini-4-live',
    supportsThinkingLevel: true,
    supportsNonBlocking: true,
    supportsProactiveVideo: true,
    supportsLanguageCode: true,
  },
  {
    id: 'gemini-2.5-flash-native-audio-preview-12-2025',
    label: 'gemini-2.5-live',
    supportsThinkingLevel: false,
    supportsNonBlocking: false,
    supportsProactiveVideo: false,
    supportsLanguageCode: false,
  },
];

export function getModelSpec(modelId: string): LiveModelSpec {
  return (
    LIVE_MODELS.find((m) => m.id === modelId) ?? {
      id: modelId,
      label: modelId,
      supportsThinkingLevel: true,
      supportsNonBlocking: true,
      supportsProactiveVideo: false,
      supportsLanguageCode: true,
    }
  );
}

export const VAD_PRESETS: Record<VadSpeed, { label: string; silenceMs: number; prefixMs: number }> = {
  snap: { label: 'Snap', silenceMs: 280, prefixMs: 100 },
  balanced: { label: 'Balanced', silenceMs: 450, prefixMs: 140 },
  patient: { label: 'Patient', silenceMs: 800, prefixMs: 180 },
};

export interface ParsedToolCall {
  id: string;
  name: string;
  args: Record<string, unknown>;
}

export interface ParsedServerEvent {
  audioChunksBase64: string[];
  modelTexts: string[];
  inputTranscript: string | null;
  outputTranscript: string | null;
  interrupted: boolean;
  turnComplete: boolean;
  generationComplete: boolean;
  interactionStatus: string | null;
  toolCalls: ParsedToolCall[];
  cancelledToolIds: string[];
  resumptionHandle: string | null;
  goAwayTimeLeft: string | null;
  cachedTokens: number | null;
  totalTokens: number | null;
}

export function parseLiveServerMessage(message: LiveServerMessage): ParsedServerEvent {
  const audioChunksBase64: string[] = [];
  const modelTexts: string[] = [];
  const toolCalls: ParsedToolCall[] = [];
  const cancelledToolIds: string[] = [];

  const sc = message.serverContent as
    | (NonNullable<LiveServerMessage['serverContent']> & { interactionStatus?: string })
    | undefined;

  if (sc?.modelTurn?.parts) {
    for (const part of sc.modelTurn.parts) {
      if (part.inlineData?.data) audioChunksBase64.push(part.inlineData.data);
      if (part.text) modelTexts.push(part.text);
    }
  }

  if (message.toolCall?.functionCalls) {
    for (const call of message.toolCall.functionCalls) {
      if (call.id && call.name) {
        toolCalls.push({
          id: call.id,
          name: call.name,
          args: (call.args as Record<string, unknown>) ?? {},
        });
      }
    }
  }

  if (message.toolCallCancellation?.ids) {
    for (const id of message.toolCallCancellation.ids) {
      if (id) cancelledToolIds.push(id);
    }
  }

  const resumptionUpdate = message.sessionResumptionUpdate;
  const resumptionHandle =
    resumptionUpdate?.resumable && resumptionUpdate.newHandle ? resumptionUpdate.newHandle : null;

  const goAwayTimeLeft = message.goAway?.timeLeft ? String(message.goAway.timeLeft) : null;
  const usage = message.usageMetadata;

  return {
    audioChunksBase64,
    modelTexts,
    inputTranscript: sc?.inputTranscription?.text ?? null,
    outputTranscript: sc?.outputTranscription?.text ?? null,
    interrupted: Boolean(sc?.interrupted),
    turnComplete: Boolean(sc?.turnComplete),
    generationComplete: Boolean(sc?.generationComplete),
    interactionStatus: sc?.interactionStatus ?? null,
    toolCalls,
    cancelledToolIds,
    resumptionHandle,
    goAwayTimeLeft,
    cachedTokens: usage?.cachedContentTokenCount ?? null,
    totalTokens: usage?.totalTokenCount ?? null,
  };
}

/**
 * Format raw WebSocket close/error messages into clean, actionable diagnostics.
 */
export function formatLiveError(raw: string, model: string): string {
  const low = raw.toLowerCase();
  if (low.includes('quota') || low.includes('billing') || low.includes('1011')) {
    const fallback = model === 'gemini-live-1' ? 'gemini-4-live' : 'gemini-live-1';
    return `Quota/billing limit on ${model}. Check AI Studio billing or switch model in Setup (e.g. ${fallback}).`;
  }
  if (low.includes('1008') && low.includes('inactivity')) {
    return 'Session paused after 2m inactivity — press Play to reconnect.';
  }
  if (low.includes('1007') || low.includes('invalid_argument')) {
    return `Config rejected by ${model}: ${raw}`;
  }
  return raw;
}

export interface LiveSessionOptions {
  getCredential: () => Promise<string>;
  model: string;
  voiceName: string;
  reasoningLevel: ReasoningLevel;
  vadSpeed: VadSpeed;
  proactiveVideo: boolean;
  activeMonitorIndex: number;
  enableGoogleSearch: boolean;
  initialDesktopContext?: string;
  languageMode?: 'auto' | 'locked';
  preferredLanguageCode?: string;
  preferredLanguageLabel?: string;
  customInstructions?: string;
  memoryContext?: string;
}

export interface LiveSessionCallbacks {
  onStateChange: (state: ConnectionState, detail?: string) => void;
  onAudioOutput: (base64Pcm: string) => void;
  onInterrupted: () => void;
  onInputTranscript: (text: string) => void;
  onOutputTranscript: (text: string) => void;
  onInteractionStatus: (status: string) => void;
  onToolCalls: (calls: ParsedToolCall[]) => void;
  onToolCallsCancelled: (ids: string[]) => void;
  onLatencyUpdate: (metrics: {
    connectMs?: number;
    ttfaMs?: number;
    cachedTokens?: number;
    totalTokens?: number;
  }) => void;
  onSystemNotice: (notice: string) => void;
}

const REASONING_TO_ENUM: Record<ReasoningLevel, ThinkingLevel> = {
  minimal: ThinkingLevel.MINIMAL,
  low: ThinkingLevel.LOW,
  medium: ThinkingLevel.MEDIUM,
  high: ThinkingLevel.HIGH,
};

const RESUME_BACKOFF_MS = [400, 1200, 2500];
const TOOL_RESPONSE_QUEUE_TTL_MS = 30_000;
const MAX_QUEUED_TOOL_RESPONSES = 16;

export class GeminiLiveController {
  private session: Session | null = null;
  private sessionGen = 0;
  private options: LiveSessionOptions | null = null;
  private callbacks: LiveSessionCallbacks;
  private resumptionHandle: string | null = null;
  private manualDisconnect = false;
  private reconnecting = false;
  private resumeAttempts = 0;
  private resumeTimer: ReturnType<typeof setTimeout> | null = null;
  private pendingToolResponses: Array<{ id: string; name: string; response: Record<string, unknown>; queuedAt: number }> = [];
  private lastUserTurnTs: number | null = null;
  private awaitingFirstAudio = false;

  constructor(callbacks: LiveSessionCallbacks) {
    this.callbacks = callbacks;
  }

  async connect(options: LiveSessionOptions, isResume = false): Promise<void> {
    this.options = options;
    this.manualDisconnect = false;
    if (this.resumeTimer !== null) {
      clearTimeout(this.resumeTimer);
      this.resumeTimer = null;
    }
    const gen = ++this.sessionGen;
    const spec = getModelSpec(options.model);

    if (!isResume) {
      this.resumptionHandle = null;
      this.resumeAttempts = 0;
      this.pendingToolResponses = [];
      this.callbacks.onStateChange('connecting');
    } else {
      this.callbacks.onStateChange('resuming', 'Resuming session...');
    }

    const connectStarted = performance.now();
    try {
      const credential = await options.getCredential();
      const ai = new GoogleGenAI({
        apiKey: credential,
        httpOptions: { apiVersion: 'v1beta' },
      });

      const isFastMode = options.reasoningLevel === 'minimal' || !spec.supportsThinkingLevel;
      const toolBehavior: 'BLOCKING' | 'NON_BLOCKING' | 'OMIT' = !spec.supportsNonBlocking
        ? 'OMIT'
        : isFastMode
          ? 'BLOCKING'
          : 'NON_BLOCKING';

      const tools: NonNullable<LiveConnectConfig['tools']> = [
        {
          functionDeclarations: buildToolDeclarations(toolBehavior) as unknown as FunctionDeclaration[],
        },
      ];
      if (options.enableGoogleSearch) {
        tools.push({ googleSearch: {} });
      }

      const vad = VAD_PRESETS[options.vadSpeed];
      const baseInstruction = buildSystemInstruction({
        activeMonitorIndex: options.activeMonitorIndex,
        languageMode: options.languageMode ?? 'auto',
        preferredLanguageCode: options.preferredLanguageCode ?? 'en-US',
        preferredLanguageLabel: options.preferredLanguageLabel ?? 'English (US)',
        customInstructions: options.customInstructions ?? '',
        memoryContext: options.memoryContext ?? '',
      });
      const sysText = options.initialDesktopContext
        ? `${baseInstruction}\n\nCurrent desktop snapshot: ${options.initialDesktopContext}`
        : baseInstruction;

      const speechConfig: NonNullable<LiveConnectConfig['speechConfig']> & { languageCode?: string } = {
        voiceConfig: {
          prebuiltVoiceConfig: { voiceName: options.voiceName },
        },
      };
      const langCode = (options.preferredLanguageCode ?? '').trim();
      if (spec.supportsLanguageCode && langCode && langCode.toLowerCase() !== 'auto') {
        speechConfig.languageCode = langCode;
      }

      const config: LiveConnectConfig = {
        responseModalities: [Modality.AUDIO],
        mediaResolution: MediaResolution.MEDIA_RESOLUTION_MEDIUM,
        systemInstruction: { parts: [{ text: sysText }] },
        speechConfig,
        realtimeInputConfig: {
          automaticActivityDetection: {
            disabled: false,
            startOfSpeechSensitivity: StartSensitivity.START_SENSITIVITY_HIGH,
            endOfSpeechSensitivity:
              options.vadSpeed === 'snap'
                ? EndSensitivity.END_SENSITIVITY_HIGH
                : EndSensitivity.END_SENSITIVITY_LOW,
            prefixPaddingMs: vad.prefixMs,
            silenceDurationMs: vad.silenceMs,
          },
        },
        inputAudioTranscription: {},
        outputAudioTranscription: {},
        contextWindowCompression: { slidingWindow: {} },
        sessionResumption: this.resumptionHandle ? { handle: this.resumptionHandle } : {},
        tools,
      };

      if (spec.supportsThinkingLevel && !isFastMode) {
        config.thinkingConfig = {
          thinkingLevel: REASONING_TO_ENUM[options.reasoningLevel],
        };
      }

      if (options.proactiveVideo && spec.supportsProactiveVideo) {
        config.proactivity = {
          proactiveVideo: true,
        } as LiveConnectConfig['proactivity'];
      }

      const session = await ai.live.connect({
        model: options.model,
        config,
        callbacks: {
          onopen: () => {
            if (gen !== this.sessionGen) return;
            const connectMs = Math.round(performance.now() - connectStarted);
            this.resumeAttempts = 0;
            this.callbacks.onLatencyUpdate({ connectMs });
            this.callbacks.onStateChange('live');
          },
          onmessage: (msg: LiveServerMessage) => {
            if (gen !== this.sessionGen) return;
            this.handleServerMessage(msg);
          },
          onerror: (err: ErrorEvent) => {
            if (gen !== this.sessionGen) return;
            this.callbacks.onStateChange(
              'error',
              formatLiveError(err?.message || 'WebSocket error', options.model)
            );
          },
          onclose: (event: CloseEvent) => {
            if (gen !== this.sessionGen) return;
            this.session = null;
            if (this.manualDisconnect) {
              this.callbacks.onStateChange('idle');
              return;
            }
            const rawReason = event.reason || `Closed (code ${event.code})`;
            if (this.resumptionHandle && !this.reconnecting && event.code !== 1008 && event.code !== 1011) {
              this.triggerSessionResume();
              return;
            }
            this.callbacks.onStateChange('error', formatLiveError(rawReason, options.model));
          },
        },
      });

      if (gen !== this.sessionGen || this.manualDisconnect) {
        try {
          session.close();
        } catch {}
        return;
      }
      this.session = session;
      this.reconnecting = false;
      this.flushPendingToolResponses();
    } catch (err) {
      if (gen !== this.sessionGen) return;
      this.session = null;
      this.reconnecting = false;
      const raw = err instanceof Error ? err.message : String(err);
      const formatted = formatLiveError(raw, options.model);
      this.callbacks.onStateChange('error', formatted);
      throw new Error(formatted);
    }
  }

  disconnect(): void {
    this.manualDisconnect = true;
    this.sessionGen += 1;
    this.resumptionHandle = null;
    this.reconnecting = false;
    this.resumeAttempts = 0;
    this.pendingToolResponses = [];
    if (this.resumeTimer !== null) {
      clearTimeout(this.resumeTimer);
      this.resumeTimer = null;
    }
    if (this.session) {
      try {
        this.session.close();
      } catch {}
      this.session = null;
    }
    this.callbacks.onStateChange('idle');
  }

  isActive(): boolean {
    return this.session !== null;
  }

  sendAudioChunk(base64Pcm: string, rms: number): void {
    if (!this.session) return;
    if (rms > 0.025) {
      this.lastUserTurnTs = performance.now();
      this.awaitingFirstAudio = true;
    }
    this.session.sendRealtimeInput({
      audio: { data: base64Pcm, mimeType: 'audio/pcm;rate=16000' },
    });
  }

  sendAudioStreamEnd(): void {
    if (!this.session) return;
    this.lastUserTurnTs = performance.now();
    this.awaitingFirstAudio = true;
    this.session.sendRealtimeInput({ audioStreamEnd: true });
  }

  sendVideoFrame(base64Jpeg: string): void {
    if (!this.session) return;
    this.session.sendRealtimeInput({
      video: { data: base64Jpeg, mimeType: 'image/jpeg' },
    });
  }

  sendText(text: string): void {
    if (!this.session) return;
    const trimmed = text.trim();
    if (!trimmed) return;
    this.lastUserTurnTs = performance.now();
    this.awaitingFirstAudio = true;
    this.session.sendRealtimeInput({ text: trimmed });
  }

  /**
   * Update live session context (monitor, active desktop window, language preference,
   * custom instructions, or memory) without dropping any previously configured policy fields.
   */
  refreshSessionContext(
    patch: Partial<
      Pick<
        LiveSessionOptions,
        | 'activeMonitorIndex'
        | 'initialDesktopContext'
        | 'languageMode'
        | 'preferredLanguageCode'
        | 'preferredLanguageLabel'
        | 'customInstructions'
        | 'memoryContext'
      >
    >
  ): void {
    if (this.options) {
      this.options = { ...this.options, ...patch };
    }
    if (!this.session) return;
    const opts = this.options;
    const base = buildSystemInstruction({
      activeMonitorIndex: opts?.activeMonitorIndex ?? patch.activeMonitorIndex ?? 1,
      languageMode: opts?.languageMode ?? 'auto',
      preferredLanguageCode: opts?.preferredLanguageCode ?? 'en-US',
      preferredLanguageLabel: opts?.preferredLanguageLabel ?? 'English (US)',
      customInstructions: opts?.customInstructions ?? '',
      memoryContext: opts?.memoryContext ?? '',
    });
    const desktopCtx = (opts?.initialDesktopContext ?? patch.initialDesktopContext ?? '').trim();
    const nextInstruction = desktopCtx ? `${base}\n\nCurrent desktop snapshot: ${desktopCtx}` : base;
    const maybeUpdate = this.session as Session & {
      sendContextUpdate?: (params: { systemInstruction: { parts: Array<{ text: string }> } }) => void;
    };
    if (typeof maybeUpdate.sendContextUpdate === 'function') {
      maybeUpdate.sendContextUpdate({
        systemInstruction: { parts: [{ text: nextInstruction }] },
      });
    }
  }

  updateMonitorContext(activeMonitorIndex: number): void {
    this.refreshSessionContext({ activeMonitorIndex });
  }

  sendToolResponse(id: string, name: string, response: Record<string, unknown>): void {
    if (!this.session) {
      if (this.reconnecting && !this.manualDisconnect) {
        this.pendingToolResponses.push({ id, name, response, queuedAt: Date.now() });
        if (this.pendingToolResponses.length > MAX_QUEUED_TOOL_RESPONSES) {
          this.pendingToolResponses.shift();
        }
      }
      return;
    }
    this.lastUserTurnTs = performance.now();
    this.awaitingFirstAudio = true;
    this.session.sendToolResponse({
      functionResponses: [{ id, name, response }],
    });
  }

  private flushPendingToolResponses(): void {
    if (!this.session || this.pendingToolResponses.length === 0) return;
    const now = Date.now();
    const queued = this.pendingToolResponses;
    this.pendingToolResponses = [];
    for (const item of queued) {
      if (now - item.queuedAt > TOOL_RESPONSE_QUEUE_TTL_MS) continue;
      try {
        this.session.sendToolResponse({
          functionResponses: [{ id: item.id, name: item.name, response: item.response }],
        });
      } catch (err) {
        console.warn('[GeminiLiveClient] Failed to flush queued tool response:', item.name, err);
        break;
      }
    }
  }

  private handleServerMessage(msg: LiveServerMessage): void {
    const parsed = parseLiveServerMessage(msg);

    if (parsed.resumptionHandle) this.resumptionHandle = parsed.resumptionHandle;

    if (parsed.goAwayTimeLeft) {
      this.callbacks.onSystemNotice(`Resuming connection (${parsed.goAwayTimeLeft} left)…`);
      this.triggerSessionResume();
    }

    if (parsed.interrupted) {
      this.awaitingFirstAudio = false;
      this.callbacks.onInterrupted();
    }

    if (parsed.audioChunksBase64.length > 0) {
      if (this.awaitingFirstAudio && this.lastUserTurnTs !== null) {
        const ttfaMs = Math.round(performance.now() - this.lastUserTurnTs);
        this.awaitingFirstAudio = false;
        this.callbacks.onLatencyUpdate({ ttfaMs });
      }
      for (const chunk of parsed.audioChunksBase64) {
        this.callbacks.onAudioOutput(chunk);
      }
    }

    if (parsed.inputTranscript) this.callbacks.onInputTranscript(parsed.inputTranscript);
    if (parsed.outputTranscript) this.callbacks.onOutputTranscript(parsed.outputTranscript);

    if (parsed.interactionStatus) {
      this.callbacks.onInteractionStatus(parsed.interactionStatus);
    } else if (parsed.turnComplete) {
      this.callbacks.onInteractionStatus('IDLE');
    }

    if (parsed.toolCalls.length > 0) this.callbacks.onToolCalls(parsed.toolCalls);
    if (parsed.cancelledToolIds.length > 0) this.callbacks.onToolCallsCancelled(parsed.cancelledToolIds);

    if (parsed.cachedTokens !== null || parsed.totalTokens !== null) {
      this.callbacks.onLatencyUpdate({
        cachedTokens: parsed.cachedTokens ?? undefined,
        totalTokens: parsed.totalTokens ?? undefined,
      });
    }
  }

  private triggerSessionResume(): void {
    if (this.reconnecting || this.manualDisconnect || !this.options) return;
    if (this.resumeAttempts >= RESUME_BACKOFF_MS.length) {
      this.callbacks.onStateChange('error', 'Session resume failed after multiple attempts. Press Play to reconnect.');
      return;
    }
    this.reconnecting = true;
    const delayMs = RESUME_BACKOFF_MS[this.resumeAttempts] ?? 2500;
    this.resumeAttempts += 1;
    const prev = this.session;
    this.session = null;
    try {
      prev?.close();
    } catch {}
    const opts = this.options;
    this.resumeTimer = setTimeout(() => {
      this.resumeTimer = null;
      if (this.manualDisconnect) {
        this.reconnecting = false;
        return;
      }
      void this.connect(opts, true).catch(() => {
        this.reconnecting = false;
        if (!this.manualDisconnect && this.resumptionHandle && this.resumeAttempts < RESUME_BACKOFF_MS.length) {
          this.triggerSessionResume();
        }
      });
    }, delayMs);
  }
}
