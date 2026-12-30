import { z } from 'zod';
import { name as APP_SLUG, productName as APP_NAME } from '../../package.json';
import {
  copyTextWithFallback, downloadDebugReport, sanitizeDebugData, scrubDebugText,
  type DebugLogEvent, type LiveSessionSnapshot,
} from './sessionDebugLog';

export const LiveBackendReportSchema = z.object({
  records: z.array(z.object({
    ts_utc: z.string(),
    source: z.string(),
    event: z.string(),
    level: z.string(),
    run_id: z.string().optional(),
    request_id: z.string().optional(),
    data: z.record(z.string(), z.unknown()),
  })),
  missing_request_ids: z.array(z.string()),
  incomplete: z.boolean(),
});

export type LiveBackendReport = z.infer<typeof LiveBackendReportSchema>;

export function isStep(event: DebugLogEvent): boolean {
  return ['tool_dispatch', 'tool_response', 'tool_dispatch_error', 'cu_progress', 'cu_action', 'approval_decision', 'approval_requested'].includes(event.event);
}

export function stepLabel(event: DebugLogEvent): string {
  const data = event.data;
  if (event.event === 'cu_progress' || event.event === 'cu_action') {
    return String(data.action || data.phase || 'Computer use').replaceAll('_', ' ');
  }
  return String(data.tool || event.event).replaceAll('_', ' ');
}

export function buildLiveReport(session: LiveSessionSnapshot, backend: LiveBackendReport | null, cutoff: string, extraGap = false): { content: string; partial: boolean } {
  const partial = session.omitted > 0 || !backend || backend.incomplete || extraGap;
  const lines = [
    `# ${APP_NAME} — Session Report`,
    '',
    `Session: ${session.id}`,
    `Started: ${session.startedAt}`,
    `Ended: ${session.endedAt ?? 'Still active'}`,
    `Snapshot: ${cutoff}`,
    `Coverage: ${partial ? 'Partial — missing or unavailable records' : 'All retained correlated records'}`,
    `Client events: ${session.events.length}; backend events: ${backend?.records.length ?? 0}`,
    `Client records omitted: ${session.omitted}`,
    ...(backend ? [`Unmatched request IDs: ${backend.missing_request_ids.length}`] : ['Backend unavailable. Client snapshot only.']),
    '',
    '## Conversation and client events',
    '',
  ];
  session.events.forEach((event, index) => {
    lines.push(`### ${index + 1}. ${event.ts_utc} · ${event.event} · ${event.level}`);
    if (event.run_id) lines.push(`Run: ${event.run_id}`);
    if (event.request_id) lines.push(`Request: ${event.request_id}`);
    // These fields have already been sanitized at recording time. Preserve
    // the full captured transcript rather than reapplying the debug ring cap.
    lines.push(JSON.stringify(event.data, null, 2), '');
  });
  lines.push('## Correlated backend events', '');
  for (const event of backend?.records ?? []) {
    lines.push(`### ${scrubDebugText(event.ts_utc)} · ${scrubDebugText(event.event)} · ${scrubDebugText(event.level)}`,
      JSON.stringify(sanitizeDebugData(event), null, 2), '');
  }
  return { content: lines.join('\n'), partial };
}

export async function copyLiveReport(content: string): Promise<'copied' | 'oversize' | 'failed'> {
  if (content.length > 524_288) return 'oversize';
  return await copyTextWithFallback(content) ? 'copied' : 'failed';
}

export function saveLiveReport(content: string, id: string): void {
  downloadDebugReport(content, `${APP_SLUG}-session-${id}.md`, 'text/markdown');
}
