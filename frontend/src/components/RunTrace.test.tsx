import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import type { FeedItem } from '../types/app';
import { buildSanitizedCopyPayload, RunTrace } from './RunTrace';

type ToolFeedItem = Extract<FeedItem, { kind: 'tool' }>;

describe('RunTrace component and sanitized trace serialization (Phase 0 & 6)', () => {
  it('renders failure reason visibly, hides raw args, and surfaces HTTP/retry diagnostics', () => {
    const item: ToolFeedItem = {
      id: 'f1',
      kind: 'tool',
      callId: 'q1',
      toolName: 'computer_use',
      args: { api_key: 'SHOULD_NOT_APPEAR', text: 'secret' },
      risk: 'safe',
      status: 'error',
      executionMs: 3510,
      summary: 'Friends tab selected. The picker is still closed.',
      timestamp: new Date().toISOString(),
      trace: {
        runId: 'r1',
        state: 'failed',
        ok: false,
        completed: false,
        stoppedReason: 'rate_limited',
        summary: 'Friends tab selected. The picker is still closed.',
        model: 'gemini-3.5-flash-lite',
        mode: 'generate_cu',
        turns: 2,
        issuedMutations: 1,
        verifiedActions: 1,
        effect: 'verified',
        lastVerified: 'Friends tab selected',
        pendingAction: 'click friend',
        phaseTimingsMs: { capture: 42, request_start: 1850 },
        loggingHealthy: true,
        diagnostic: {
          stage: 'predict',
          error_code: 'rate_limited',
          http_status: 429,
          provider_status: 'RESOURCE_EXHAUSTED',
          retry_after_ms: 60000,
          retryable: true,
          safe_message: 'The next prediction was rate-limited.',
        },
      },
    };

    const html = renderToStaticMarkup(<RunTrace item={item} />);
    expect(html).toContain('Friends tab selected. The picker is still closed.');
    expect(html).toContain('HTTP 429');
    expect(html).toContain('retry in 60s');
    expect(html).toContain('last verified: Friends tab selected');
    expect(html).toContain('bg-red-500');
    expect(html).not.toContain('SHOULD_NOT_APPEAR');

    const copied = buildSanitizedCopyPayload(item);
    expect(copied).not.toContain('SHOULD_NOT_APPEAR');
    const parsed = JSON.parse(copied) as Record<string, unknown>;
    expect(parsed.state).toBe('failed');
    expect(parsed.ok).toBe(false);
    expect(parsed.stopped_reason).toBe('rate_limited');
  });

  it('renders succeeded item with emerald indicator and no red error banner', () => {
    const item: ToolFeedItem = {
      id: 'f2',
      kind: 'tool',
      callId: 'q2',
      toolName: 'open_url',
      args: { url: 'https://chess.com' },
      risk: 'safe',
      status: 'completed',
      executionMs: 42,
      summary: 'Opened chess.com in Edge',
      timestamp: new Date().toISOString(),
    };

    const html = renderToStaticMarkup(<RunTrace item={item} />);
    expect(html).toContain('bg-emerald-500');
    expect(html).toContain('open_url');
    expect(html).toContain('42ms');
    expect(html).not.toContain('border-red-500');
  });
});
