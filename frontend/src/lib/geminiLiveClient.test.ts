import type { LiveServerMessage } from '@google/genai';
import { describe, expect, it, vi } from 'vitest';
import {
  GeminiLiveController,
  LIVE_MODELS,
  formatLiveError,
  getModelSpec,
  parseLiveServerMessage,
} from './geminiLiveClient';

describe('geminiLiveClient v1.0.0 models, parser & error formatting', () => {
  it('defaults to gemini-live-1 (Latest) and gates capabilities accurately per model', () => {
    expect(LIVE_MODELS[0].id).toBe('gemini-live-1');
    expect(getModelSpec('gemini-live-1').supportsThinkingLevel).toBe(true);
    expect(getModelSpec('gemini-live-1').supportsProactiveVideo).toBe(false);
    expect(getModelSpec('gemini-live-1').supportsLanguageCode).toBe(true);
    expect(getModelSpec('gemini-4-live').supportsThinkingLevel).toBe(true);
    expect(getModelSpec('gemini-4-live').supportsProactiveVideo).toBe(true);
    expect(getModelSpec('gemini-4-live').supportsLanguageCode).toBe(true);
    expect(getModelSpec('gemini-2.5-flash-native-audio-preview-12-2025').supportsThinkingLevel).toBe(false);
    expect(getModelSpec('gemini-2.5-flash-native-audio-preview-12-2025').supportsNonBlocking).toBe(false);
    expect(getModelSpec('gemini-2.5-flash-native-audio-preview-12-2025').supportsLanguageCode).toBe(false);
  });

  it('formats truncated quota 1011 errors cleanly', () => {
    const msg = formatLiveError(
      'Live connection closed before setup completed (code 1011): You exceeded your current quota',
      'gemini-4-live'
    );
    expect(msg).toContain('gemini-live-1');
    expect(msg.toLowerCase()).toContain('quota');
  });

  it('extracts multi-part audio, transcripts, toolCall, cancellation, and resumption', () => {
    const mockMsg = {
      serverContent: {
        modelTurn: {
          parts: [
            { inlineData: { data: 'AQID', mimeType: 'audio/pcm;rate=24000' } },
            { inlineData: { data: 'BAUG', mimeType: 'audio/pcm;rate=24000' } },
            { text: 'Opening Edge' },
          ],
        },
        inputTranscription: { text: 'Open chess.com on Edge' },
        outputTranscription: { text: 'Opening chess.com in Edge.' },
        interactionStatus: 'IN_PROGRESS',
      },
      toolCall: {
        functionCalls: [{ id: 'fc_1', name: 'open_url', args: { url: 'chess.com', browser: 'edge' } }],
      },
      toolCallCancellation: { ids: ['fc_0'] },
      sessionResumptionUpdate: { resumable: true, newHandle: 'resume_v3' },
      goAway: { timeLeft: '45s' },
      usageMetadata: { cachedContentTokenCount: 512, totalTokenCount: 1024 },
    } as unknown as LiveServerMessage;

    const parsed = parseLiveServerMessage(mockMsg);
    expect(parsed.audioChunksBase64).toEqual(['AQID', 'BAUG']);
    expect(parsed.toolCalls[0].name).toBe('open_url');
    expect(parsed.cancelledToolIds).toEqual(['fc_0']);
    expect(parsed.resumptionHandle).toBe('resume_v3');
    expect(parsed.cachedTokens).toBe(512);
  });

  it('queues tool responses during reconnecting and flushes them when session attaches', () => {
    const ctrl = new GeminiLiveController({
      onStateChange: vi.fn(),
      onAudioOutput: vi.fn(),
      onInterrupted: vi.fn(),
      onInputTranscript: vi.fn(),
      onOutputTranscript: vi.fn(),
      onInteractionStatus: vi.fn(),
      onToolCalls: vi.fn(),
      onToolCallsCancelled: vi.fn(),
      onLatencyUpdate: vi.fn(),
      onSystemNotice: vi.fn(),
    });
    const internal = ctrl as unknown as {
      reconnecting: boolean;
      session: { sendToolResponse: ReturnType<typeof vi.fn> } | null;
      flushPendingToolResponses: () => void;
    };
    internal.reconnecting = true;
    ctrl.sendToolResponse('call_1', 'open_url', { ok: true });
    const mockSend = vi.fn();
    internal.session = { sendToolResponse: mockSend };
    internal.flushPendingToolResponses();
    expect(mockSend).toHaveBeenCalledTimes(1);
    expect(mockSend).toHaveBeenCalledWith({
      functionResponses: [{ id: 'call_1', name: 'open_url', response: { ok: true } }],
    });
  });
});
