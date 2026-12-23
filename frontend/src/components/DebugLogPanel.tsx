/**
 * Compact Diagnostics & Session Debug Log panel for the Setup tab (v1.11.0).
 *
 * Lets the user copy a complete, secret-scrubbed, agent-ready Markdown (or JSON)
 * report in one click, download it, toggle transcripts / `backend.log` tail, start
 * a fresh logical session, clear buffered events, or inspect a live preview.
 */

import { Bug, Check, Copy, Download, Eye, EyeOff, RotateCcw, Trash2 } from 'lucide-react';
import { useState } from 'react';
import type { DebugBundleOptions } from '../lib/sessionDebugLog';

export interface DebugLogPanelProps {
  sessionId: string | null;
  eventCount: number;
  errorCount: number;
  warnCount: number;
  loggingHealthy: boolean;
  onCopy: (opts: DebugBundleOptions) => Promise<{ ok: boolean; byteSize: number; mode: 'online' | 'offline' }>;
  onDownload: (opts: DebugBundleOptions) => Promise<void>;
  onFetchPreview: (opts: DebugBundleOptions) => Promise<string>;
  onNewSession: () => Promise<void> | void;
  onClear: () => Promise<void> | void;
}

/**
 * Format a byte count into a short human-readable string (`1.2 KB`, `420 B`).
 * @param bytes Byte length.
 */
function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  return `${(bytes / 1024).toFixed(1)} KB`;
}

/**
 * Session Debug Log panel providing one-click agent-ready log export and live preview.
 */
export function DebugLogPanel({
  sessionId,
  eventCount,
  errorCount,
  warnCount,
  loggingHealthy,
  onCopy,
  onDownload,
  onFetchPreview,
  onNewSession,
  onClear,
}: DebugLogPanelProps) {
  const [includeTranscripts, setIncludeTranscripts] = useState(true);
  const [includeBackendLog, setIncludeBackendLog] = useState(true);
  const [sessionOnly, setSessionOnly] = useState(true);
  const [copiedFormat, setCopiedFormat] = useState<'markdown' | 'json' | null>(null);
  const [lastSummary, setLastSummary] = useState<string | null>(null);
  const [previewOpen, setPreviewOpen] = useState(false);
  const [previewText, setPreviewText] = useState('');
  const [busy, setBusy] = useState(false);

  const opts = (format: 'markdown' | 'json' = 'markdown'): DebugBundleOptions => ({
    format,
    includeTranscripts,
    includeBackendLog,
    sessionOnly,
    maxEvents: 300,
  });

  const handleCopy = async (format: 'markdown' | 'json') => {
    setBusy(true);
    try {
      const res = await onCopy(opts(format));
      if (res.ok) {
        setCopiedFormat(format);
        setLastSummary(
          `Copied ${format === 'json' ? 'JSON' : 'Markdown'} (${formatBytes(res.byteSize)}${res.mode === 'offline' ? ', offline fallback' : ''})`
        );
        window.setTimeout(() => setCopiedFormat(null), 1800);
      } else {
        setLastSummary('Clipboard copy failed — try Download .md');
      }
    } finally {
      setBusy(false);
    }
  };

  const handleTogglePreview = async () => {
    if (previewOpen) {
      setPreviewOpen(false);
      return;
    }
    setBusy(true);
    try {
      const text = await onFetchPreview(opts('markdown'));
      setPreviewText(text);
      setPreviewOpen(true);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      data-testid="debug-log-panel"
      className="space-y-2 rounded-lg border border-white/[0.08] bg-zinc-900/70 p-2.5 text-[10px]"
    >
      <div className="flex items-center justify-between gap-2">
        <span className="inline-flex items-center gap-1.5 font-medium uppercase tracking-wider text-zinc-300">
          <Bug className="h-3.5 w-3.5 text-cyan-400" />
          Session Debug Log
        </span>
        <span className="truncate font-mono text-[9px] text-zinc-500" title="Active debug session ID">
          {sessionId ? `id:${sessionId}` : 'offline buffer'}
        </span>
      </div>

      <div className="flex flex-wrap items-center gap-1.5 font-mono text-[9px]">
        <span className="rounded bg-white/[0.06] px-1.5 py-0.5 text-zinc-300">
          {eventCount} events
        </span>
        <span
          className={`rounded px-1.5 py-0.5 ${
            errorCount > 0 ? 'bg-red-500/20 text-red-300' : 'bg-white/[0.06] text-zinc-400'
          }`}
        >
          {errorCount} errors
        </span>
        <span
          className={`rounded px-1.5 py-0.5 ${
            warnCount > 0 ? 'bg-amber-500/20 text-amber-300' : 'bg-white/[0.06] text-zinc-400'
          }`}
        >
          {warnCount} warns
        </span>
        <span
          className={`rounded px-1.5 py-0.5 ${
            loggingHealthy ? 'bg-emerald-500/15 text-emerald-300' : 'bg-amber-500/20 text-amber-300'
          }`}
        >
          {loggingHealthy ? 'disk ok' : 'disk fault'}
        </span>
      </div>

      <div className="flex flex-wrap items-center gap-1.5">
        <button
          type="button"
          disabled={busy}
          onClick={() => void handleCopy('markdown')}
          className="inline-flex flex-1 items-center justify-center gap-1 rounded-md bg-white px-2.5 py-1.5 text-[10px] font-semibold text-zinc-950 hover:bg-zinc-200 disabled:opacity-50"
        >
          {copiedFormat === 'markdown' ? <Check className="h-3 w-3 text-emerald-600" /> : <Copy className="h-3 w-3" />}
          {copiedFormat === 'markdown' ? 'Copied!' : 'Copy Debug Log'}
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => void handleCopy('json')}
          title="Copy structured JSON bundle"
          className="inline-flex items-center gap-1 rounded-md border border-white/10 bg-white/[0.05] px-2 py-1.5 text-[10px] text-zinc-200 hover:bg-white/10 disabled:opacity-50"
        >
          {copiedFormat === 'json' ? <Check className="h-3 w-3 text-emerald-400" /> : <Copy className="h-3 w-3" />}
          JSON
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => void onDownload(opts('markdown'))}
          title="Download Markdown report"
          className="inline-flex items-center gap-1 rounded-md border border-white/10 bg-white/[0.05] px-2 py-1.5 text-[10px] text-zinc-200 hover:bg-white/10 disabled:opacity-50"
        >
          <Download className="h-3 w-3" />
          .md
        </button>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2 text-[9.5px] text-zinc-400">
        <label className="flex cursor-pointer items-center gap-1">
          <input
            type="checkbox"
            checked={includeTranscripts}
            onChange={(e) => setIncludeTranscripts(e.target.checked)}
            className="h-3 w-3 accent-cyan-400"
          />
          <span>Transcripts</span>
        </label>
        <label className="flex cursor-pointer items-center gap-1">
          <input
            type="checkbox"
            checked={includeBackendLog}
            onChange={(e) => setIncludeBackendLog(e.target.checked)}
            className="h-3 w-3 accent-cyan-400"
          />
          <span>backend.log</span>
        </label>
        <label className="flex cursor-pointer items-center gap-1">
          <input
            type="checkbox"
            checked={sessionOnly}
            onChange={(e) => setSessionOnly(e.target.checked)}
            className="h-3 w-3 accent-cyan-400"
          />
          <span>This session</span>
        </label>
      </div>

      <div className="flex items-center justify-between gap-1 border-t border-white/[0.06] pt-1.5">
        <button
          type="button"
          disabled={busy}
          onClick={() => void handleTogglePreview()}
          className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[9.5px] text-zinc-300 hover:bg-white/10"
        >
          {previewOpen ? <EyeOff className="h-3 w-3" /> : <Eye className="h-3 w-3" />}
          {previewOpen ? 'Hide Preview' : 'Preview'}
        </button>
        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={() => {
              void onNewSession();
              setPreviewOpen(false);
              setLastSummary('Started fresh debug session.');
            }}
            title="Start a new logical debug session"
            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[9.5px] text-zinc-400 hover:bg-white/10 hover:text-zinc-200"
          >
            <RotateCcw className="h-3 w-3" />
            New
          </button>
          <button
            type="button"
            onClick={() => {
              void onClear();
              setPreviewText('');
              setPreviewOpen(false);
              setLastSummary('Cleared in-memory debug buffer.');
            }}
            title="Clear buffered events (keeps disk logs)"
            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[9.5px] text-zinc-400 hover:bg-red-500/15 hover:text-red-300"
          >
            <Trash2 className="h-3 w-3" />
            Clear
          </button>
        </div>
      </div>

      {lastSummary && (
        <p className="font-mono text-[9px] text-emerald-300/90">{lastSummary}</p>
      )}

      {previewOpen && (
        <pre className="max-h-48 overflow-auto rounded border border-white/[0.08] bg-zinc-950 p-2 font-mono text-[9px] leading-relaxed text-zinc-300 select-text whitespace-pre-wrap break-words">
          {previewText || '(empty)'}
        </pre>
      )}
    </div>
  );
}
