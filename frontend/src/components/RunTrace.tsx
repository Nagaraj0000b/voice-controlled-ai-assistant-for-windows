/**
 * Expandable, selectable, sanitized RunTrace card for tool & Computer Use outcomes (Phase 0A).
 *
 * - Never hides failures behind a green dot or one-line ellipsis truncation.
 * - Never displays raw tool arguments by default (keeps sensitive input out of sight).
 * - Exposes last verified effect, pending action, phase timings, retry delay,
 *   actionable diagnostic reason, and a sanitized 1-click Copy button.
 */

import { Check, ChevronDown, ChevronRight, Copy } from 'lucide-react';
import { useState } from 'react';
import type { CanonicalRunTrace, FeedItem } from '../types/app';

type ToolFeedItem = Extract<FeedItem, { kind: 'tool' }>;

export interface RunTraceProps {
  item: ToolFeedItem;
}

export function buildSanitizedCopyPayload(item: ToolFeedItem): string {
  const t = item.trace;
  if (!t) {
    return JSON.stringify(
      {
        tool: item.toolName,
        status: item.status,
        executionMs: item.executionMs ?? null,
        summary: item.summary ?? null,
      },
      null,
      2
    );
  }
  return JSON.stringify(
    {
      run_id: t.runId ?? null,
      tool: item.toolName,
      state: t.state,
      ok: t.ok,
      stopped_reason: t.stoppedReason ?? null,
      model: t.model ?? null,
      mode: t.mode ?? null,
      turns: t.turns ?? null,
      issued_mutations: t.issuedMutations ?? null,
      verified_actions: t.verifiedActions ?? null,
      effect: t.effect ?? null,
      last_verified: t.lastVerified ?? null,
      pending_action: t.pendingAction ?? null,
      execution_ms: item.executionMs ?? null,
      phase_timings_ms: t.phaseTimingsMs ?? {},
      summary: t.summary,
      diagnostic: t.diagnostic ?? null,
    },
    null,
    2
  );
}

function stateDotClass(status: ToolFeedItem['status']): string {
  switch (status) {
    case 'completed':
      return 'bg-emerald-500';
    case 'running':
    case 'pending_approval':
    case 'needs_user':
    case 'partial':
      return 'bg-amber-400';
    default:
      return 'bg-red-500';
  }
}

function stateBadgeLabel(status: ToolFeedItem['status'], trace?: CanonicalRunTrace): string {
  if (trace?.state) return trace.state.replace(/_/g, ' ');
  return status.replace(/_/g, ' ');
}

export function RunTrace({ item }: RunTraceProps) {
  const isFailureLike =
    item.status === 'error' ||
    item.status === 'partial' ||
    item.status === 'needs_user' ||
    item.status === 'denied' ||
    item.status === 'cancelled';

  const [open, setOpen] = useState<boolean>(isFailureLike && Boolean(item.trace));
  const [copied, setCopied] = useState(false);
  const trace = item.trace;

  const headerSummary =
    trace?.summary ||
    item.summary ||
    (item.status === 'running' ? 'Running…' : item.status === 'pending_approval' ? 'Awaiting confirmation…' : 'Done');

  const handleCopy = () => {
    const payload = buildSanitizedCopyPayload(item);
    void navigator.clipboard?.writeText(payload).then(() => {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    });
  };

  return (
    <div
      className={`rounded-lg border px-2.5 py-1.5 text-[11px] ${
        item.status === 'error'
          ? 'border-red-500/35 bg-red-950/25'
          : item.status === 'needs_user' || item.status === 'partial'
            ? 'border-amber-500/30 bg-amber-950/20'
            : 'border-white/[0.07] bg-white/[0.03]'
      }`}
    >
      <div className="flex items-center justify-between gap-2">
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          className="flex min-w-0 flex-1 items-center gap-1.5 text-left outline-none"
          title="Toggle details"
        >
          {open ? (
            <ChevronDown className="h-3 w-3 shrink-0 text-zinc-500" />
          ) : (
            <ChevronRight className="h-3 w-3 shrink-0 text-zinc-500" />
          )}
          <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${stateDotClass(item.status)}`} />
          <span className="shrink-0 font-mono font-medium text-zinc-200">{item.toolName}</span>
          <span className="truncate font-mono text-[10px] text-zinc-400">{headerSummary}</span>
        </button>

        <div className="flex shrink-0 items-center gap-1.5">
          <span className="tabular font-mono text-[10px] text-zinc-500">
            {item.executionMs !== undefined ? `${item.executionMs}ms` : stateBadgeLabel(item.status, trace)}
          </span>
          <button
            type="button"
            onClick={handleCopy}
            title="Copy sanitized trace"
            className="rounded p-0.5 text-zinc-500 hover:bg-white/10 hover:text-zinc-200"
          >
            {copied ? <Check className="h-3 w-3 text-emerald-400" /> : <Copy className="h-3 w-3" />}
          </button>
        </div>
      </div>

      {/* Always keep failure reason visible even when collapsed */}
      {!open && isFailureLike && headerSummary && (
        <p className="mt-1 select-text whitespace-pre-wrap break-words pl-4 font-mono text-[10px] leading-snug text-red-200/90">
          {headerSummary}
        </p>
      )}

      {open && (
        <div className="mt-2 space-y-1.5 border-t border-white/[0.06] pt-2 pl-4 font-mono text-[10px] text-zinc-300 select-text">
          <div className="whitespace-pre-wrap break-words text-zinc-100">{headerSummary}</div>

          {trace && (
            <>
              <div className="flex flex-wrap gap-x-3 gap-y-0.5 text-zinc-400">
                <span>state: {trace.state}</span>
                {trace.stoppedReason && <span>reason: {trace.stoppedReason}</span>}
                {trace.model && <span>model: {trace.model}</span>}
                {trace.mode && <span>route: {trace.mode}</span>}
                {trace.turns !== undefined && (
                  <span>
                    turns: {trace.turns} · issued: {trace.issuedMutations ?? 0} · verified: {trace.verifiedActions ?? 0}
                  </span>
                )}
              </div>

              {trace.lastVerified && (
                <div className="text-emerald-300/90">last verified: {trace.lastVerified}</div>
              )}

              {trace.pendingAction && (
                <div className="text-amber-300/90">pending: {trace.pendingAction}</div>
              )}

              {trace.diagnostic && (
                <div className="rounded border border-red-500/25 bg-black/30 p-1.5 text-red-200">
                  <div className="flex flex-wrap gap-x-2 text-[10px] text-red-300">
                    <span>stage: {trace.diagnostic.stage}</span>
                    <span>code: {trace.diagnostic.error_code}</span>
                    {trace.diagnostic.http_status && <span>HTTP {trace.diagnostic.http_status}</span>}
                    {trace.diagnostic.field_path && <span>field: {trace.diagnostic.field_path}</span>}
                    {trace.diagnostic.retry_after_ms ? (
                      <span>retry in {Math.max(1, Math.round(trace.diagnostic.retry_after_ms / 1000))}s</span>
                    ) : null}
                  </div>
                  <div className="mt-0.5 whitespace-pre-wrap break-words text-red-100/90">
                    {trace.diagnostic.safe_message}
                  </div>
                </div>
              )}

              {trace.phaseTimingsMs && Object.keys(trace.phaseTimingsMs).length > 0 && (
                <div className="text-zinc-500">
                  timings:{' '}
                  {Object.entries(trace.phaseTimingsMs)
                    .map(([k, v]) => `${k}=${v}ms`)
                    .join(' · ')}
                </div>
              )}

              {trace.loggingHealthy === false && (
                <div className="text-amber-400">Warning: local trace log writer reported an I/O fault.</div>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}
