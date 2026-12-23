import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { DebugLogPanel } from './DebugLogPanel';

describe('DebugLogPanel', () => {
  it('renders counters, primary copy CTA, format actions, and privacy toggles', () => {
    const html = renderToStaticMarkup(
      <DebugLogPanel
        sessionId="abc123def456"
        eventCount={42}
        errorCount={3}
        warnCount={2}
        loggingHealthy={true}
        onCopy={vi.fn(async () => ({ ok: true, byteSize: 1024, mode: 'online' as const }))}
        onDownload={vi.fn(async () => {})}
        onFetchPreview={vi.fn(async () => '# preview')}
        onNewSession={vi.fn()}
        onClear={vi.fn()}
      />
    );

    expect(html).toContain('debug-log-panel');
    expect(html).toContain('id:abc123def456');
    expect(html).toContain('42 events');
    expect(html).toContain('3 errors');
    expect(html).toContain('2 warns');
    expect(html).toContain('disk ok');
    expect(html).toContain('Copy Debug Log');
    expect(html).toContain('JSON');
    expect(html).toContain('.md');
    expect(html).toContain('Transcripts');
    expect(html).toContain('backend.log');
    expect(html).toContain('This session');
  });

  it('shows offline indicator and disk fault warning when unhealthy', () => {
    const html = renderToStaticMarkup(
      <DebugLogPanel
        sessionId={null}
        eventCount={5}
        errorCount={0}
        warnCount={0}
        loggingHealthy={false}
        onCopy={vi.fn(async () => ({ ok: true, byteSize: 200, mode: 'offline' as const }))}
        onDownload={vi.fn(async () => {})}
        onFetchPreview={vi.fn(async () => '')}
        onNewSession={vi.fn()}
        onClear={vi.fn()}
      />
    );

    expect(html).toContain('offline buffer');
    expect(html).toContain('disk fault');
  });
});
