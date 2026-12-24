import { describe, expect, it, vi } from 'vitest';
import {
  SessionDebugLog,
  copyTextWithFallback,
  sanitizeDebugData,
  scrubDebugText,
} from './sessionDebugLog';

describe('sessionDebugLog', () => {
  it('retains a long scoped session independently of the diagnostic ring and excludes late prior runs', () => {
    const logger = new SessionDebugLog();
    logger.beginLiveSession();
    logger.record('live', 'info', 'tool_dispatch', { tool: 'computer_use' }, { requestId: 'old-request' });
    logger.endLiveSession();
    logger.beginLiveSession();
    logger.record('live', 'info', 'tool_dispatch', { tool: 'computer_use' }, { requestId: 'new-request' });
    logger.record('cu', 'info', 'cu_progress', { seq: 2 }, { requestId: 'old-request', runId: 'old-run' });
    for (let index = 0; index < 1700; index++) {
      logger.record('cu', 'info', 'cu_progress', { seq: index, phase: 'observing' }, { requestId: 'new-request', runId: 'new-run' });
    }
    logger.record('cu', 'info', 'cu_progress', { seq: 1699 }, { requestId: 'new-request', runId: 'new-run' });
    const transcript = 'A sentence. '.repeat(70) + 'end marker';
    logger.record('live', 'info', 'transcript', { role: 'user', text: transcript });
    logger.endLiveSession();
    logger.record('live', 'info', 'system_notice', { text: 'unrelated' });
    const session = logger.snapshotLiveSession()!;
    expect(session.events).toHaveLength(1702);
    expect(session.events.at(-1)?.data.text).toContain('end marker');
    expect(session.events.some(e => e.request_id === 'old-request')).toBe(false);
    expect(logger.getEvents()).toHaveLength(500);
    logger.clear();
    expect(logger.getLiveSession()).toBeNull();
    expect(session.events).toHaveLength(1702);
  });
  it('scrubs API keys, tokens, JWTs, query strings, data URIs, and Luhn PANs', () => {
    const raw =
      'AIzaSyDummyKey123456789012345 sk-abcdefghijklmnopqrstuvwx ' +
      'https://example.com/cb?token=secret123#hash ' +
      'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ ' +
      'card 4111 1111 1111 1111';
    const clean = scrubDebugText(raw);
    expect(clean).not.toContain('AIzaSyDummyKey');
    expect(clean).not.toContain('sk-abcdefghijklmnopqrstuvwx');
    expect(clean).not.toContain('secret123');
    expect(clean).not.toContain('#hash');
    expect(clean).not.toContain('iVBORw0KGgo');
    expect(clean).not.toContain('4111 1111 1111 1111');
    expect(clean).toContain('[REDACTED_PAN]');
    expect(clean).toContain('https://example.com/cb?[redacted]');
  });

  it('does not corrupt internal request IDs whose timestamp digits pass Luhn', () => {
    const reqId = 't_1798107408815_upekg';
    expect(scrubDebugText(reqId)).toBe(reqId);
    const data = sanitizeDebugData({ request_id: reqId, note: `req ${reqId} card 4111-1111-1111-1111` });
    expect(data.request_id).toBe(reqId);
    expect(data.note).toContain(reqId);
    expect(data.note).toContain('[REDACTED_PAN]');
  });

  it('redacts sensitive object keys and bounds recursion depth', () => {
    const data = sanitizeDebugData({
      api_key: 'top-secret',
      credential_id: 'cred_99',
      tool: 'open_url',
      deep: { a: { b: { c: { d: { e: 'hidden' } } } } },
    });
    expect(data.api_key).toBe('[REDACTED]');
    expect(data.credential_id).toBe('[REDACTED]');
    expect(data.tool).toBe('open_url');
    expect(JSON.stringify(data)).toContain('[MAX_DEPTH]');
  });

  it('handles flush failures gracefully without creating feedback loops', async () => {
    const logger = new SessionDebugLog();
    const failingFlush = vi.fn().mockResolvedValue(false);
    logger.setFlushHandler(failingFlush);
    logger.record('live', 'error', 'live_error', { detail: 'socket closed' });

    const ok = await logger.flushNow();
    expect(ok).toBe(false);
    expect(failingFlush).toHaveBeenCalledTimes(1);
    // Original event stays queued (bounded), no extra error events spawned
    expect(logger.getStats().eventCount).toBe(1);
    expect(logger.getStats().pendingCount).toBe(1);
  });

  it('builds an offline Markdown fallback bundle with transcript filtering and backend.log tail', () => {
    const logger = new SessionDebugLog();
    logger.record('live', 'info', 'transcript', { role: 'user', text: 'open edge please' });
    logger.record('ws', 'error', 'ws_closed', { code: 1006 });

    const md = logger.buildOfflineMarkdownBundle({
      reason: 'Bridge crashed',
      model: 'gemini-live-1',
      computerUseModel: 'gemini-3.5-flash-lite',
      cuProvider: 'generate',
      cuSpeedMode: 'turbo',
      safetyMode: 'auto',
      triggerMode: 'vad',
      connectionState: 'error',
      connectionError: 'Connection lost AIzaSyShouldScrub1234567890',
      bridgeConnected: false,
      emergencyStopped: false,
      preemptState: { preempted: false, trigger: null, requiresExplicitResume: false },
      telemetry: {
        totalInputTokens: 100,
        totalCachedTokens: 50,
        totalOutputTokens: 20,
        totalThinkingTokens: 0,
        lastCaptureMs: 25,
        lastInferenceMs: 500,
        lastInjectMs: 10,
        lastModel: 'gemini-3.5-flash-lite',
        lastThinkingLevel: 'low',
        lastSource: 'computer_use',
        turns: 1,
      },
      metrics: {
        connectMs: 120,
        ttfaMs: 300,
        lastToolMs: 40,
        lastCaptureMs: 25,
        cachedTokens: 50,
        totalTokens: 170,
      },
      feed: [
        { id: 'u1', kind: 'user', text: 'open edge please', timestamp: '12:00:00' },
        { id: 's1', kind: 'system', text: 'Bridge disconnected', timestamp: '12:00:01' },
      ],
      includeTranscripts: false,
      includeBackendLog: true,
      backendLogLines: ['ERROR: boom token=hide_me'],
      electronEvents: [{ ts_utc: '2026-12-23T00:00:00Z', level: 'error', event: 'backend_crash_limit', detail: 'exit=1' }],
    });

    expect(md).toContain('Offline Fallback');
    expect(md).toContain('Bridge crashed');
    expect(md).toContain('ws_closed');
    expect(md).toContain('backend_crash_limit');
    expect(md).not.toContain('open edge please');
    expect(md).not.toContain('AIzaSyShouldScrub');
    expect(md).not.toContain('hide_me');
  });

  it('prefers Electron IPC clipboard writer before navigator.clipboard', async () => {
    const ipcWrite = vi.fn().mockResolvedValue({ ok: true });
    const navWrite = vi.fn().mockResolvedValue(undefined);
    const prevWindow = globalThis.window;
    const prevNav = globalThis.navigator;
    Object.defineProperty(globalThis, 'window', {
      value: { pillBridge: { writeClipboardText: ipcWrite } },
      configurable: true,
    });
    Object.defineProperty(globalThis, 'navigator', {
      value: { clipboard: { writeText: navWrite } },
      configurable: true,
    });
    try {
      const ok = await copyTextWithFallback('debug report');
      expect(ok).toBe(true);
      expect(ipcWrite).toHaveBeenCalledWith('debug report');
      expect(navWrite).not.toHaveBeenCalled();
    } finally {
      Object.defineProperty(globalThis, 'window', { value: prevWindow, configurable: true });
      Object.defineProperty(globalThis, 'navigator', { value: prevNav, configurable: true });
    }
  });
});
