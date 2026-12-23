import { describe, expect, it } from 'vitest';
import { buildLiveReport, copyLiveReport } from './liveReport';
import { SessionDebugLog } from './sessionDebugLog';

describe('Live session report', () => {
  it('marks missing backend coverage and preserves individual attempts', () => {
    const log = new SessionDebugLog();
    log.beginLiveSession();
    log.record('live', 'info', 'tool_dispatch', {tool: 'computer_use'}, {requestId: 'req'});
    log.record('cu', 'warn', 'cu_progress', {seq: 1, effect: 'unknown', detail: 'verification timeout'}, {requestId: 'req', runId: 'run'});
    log.record('cu', 'info', 'cu_progress', {seq: 2, effect: 'verified'}, {requestId: 'req', runId: 'run'});
    const snapshot = log.snapshotLiveSession()!;
    const report = buildLiveReport(snapshot, null, new Date().toISOString());
    expect(report.partial).toBe(true);
    expect(report.content).toContain('verification timeout');
    expect(report.content).toContain('verified');
    expect(report.content).toContain('Client snapshot only');
    expect(report.content).toContain('Client events: 3');
  });

  it('returns an explicit oversized result without writing a partial clipboard report', async () => {
    expect(await copyLiveReport('a'.repeat(524_289))).toBe('oversize');
  });
});
