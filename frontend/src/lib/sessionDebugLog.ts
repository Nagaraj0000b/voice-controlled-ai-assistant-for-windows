/**
 * Client-side unified session debug logger, secret scrubber, batched uploader,
 * clipboard helper, and offline Markdown/JSON bundle formatter (v1.11.0).
 *
 * Security & Reliability:
 * - Scrubs API keys (`AIza...`, `sk-...`, `ghp_...`, `xox...`), bearer tokens,
 *   JWTs, PEM blocks, capability secrets, credential handles, URL query strings,
 *   data URIs, and Luhn-valid payment PANs immediately upon capture.
 * - Maintains a bounded ring buffer (500 events) so long sessions never bloat RAM.
 * - Never logs failures from its own `/api/debug/events` flush calls (zero feedback loops).
 * - Falls back seamlessly to a local offline bundle when the Python bridge is down or crashed.
 */

import { z } from 'zod';
import { productName as APP_NAME } from '../../package.json';
import type { FeedItem, LatencyMetrics, SessionTelemetry, UserPreemptState } from '../types/app';

export const DebugEventSourceSchema = z.enum([
  'backend',
  'cu',
  'tool',
  'ws',
  'frontend',
  'live',
  'electron',
  'hotkey',
  'privacy',
  'browser_ext',
  'teach',
]);
export type DebugEventSource = z.infer<typeof DebugEventSourceSchema>;

export const DebugEventLevelSchema = z.enum(['debug', 'info', 'warn', 'error']);
export type DebugEventLevel = z.infer<typeof DebugEventLevelSchema>;

export const DebugStatusSchema = z.object({
  session_id: z.string(),
  started_utc: z.string(),
  event_count: z.number().int().nonnegative(),
  error_count: z.number().int().nonnegative(),
  warn_count: z.number().int().nonnegative(),
  failed_run_count: z.number().int().nonnegative().optional(),
  redaction_count: z.number().int().nonnegative().optional(),
  logging_healthy: z.boolean(),
  log_error: z.string().nullable().optional(),
});
export type DebugStatusResponse = z.infer<typeof DebugStatusSchema>;

export const DebugBundleResponseSchema = z.object({
  ok: z.boolean(),
  format: z.enum(['markdown', 'json']),
  session_id: z.string(),
  started_utc: z.string(),
  generated_utc: z.string(),
  event_count: z.number().int().nonnegative(),
  error_count: z.number().int().nonnegative(),
  warn_count: z.number().int().nonnegative(),
  redaction_count: z.number().int().nonnegative(),
  byte_size: z.number().int().nonnegative(),
  truncated: z.boolean(),
  logging_healthy: z.boolean(),
  content: z.string(),
});
export type DebugBundleResponse = z.infer<typeof DebugBundleResponseSchema>;

export interface DebugLogEvent {
  source: DebugEventSource;
  level: DebugEventLevel;
  event: string;
  ts_utc: string;
  run_id?: string;
  request_id?: string;
  data: Record<string, unknown>;
}

export interface LiveSessionSnapshot {
  id: string;
  startedAt: string;
  endedAt: string | null;
  events: readonly DebugLogEvent[];
  omitted: number;
}

export interface DebugBundleOptions {
  format?: 'markdown' | 'json';
  includeTranscripts?: boolean;
  includeBackendLog?: boolean;
  sessionOnly?: boolean;
  maxEvents?: number;
}

export interface OfflineSnapshotInput {
  reason: string;
  model: string;
  computerUseModel: string;
  cuProvider: string;
  cuSpeedMode: string;
  safetyMode: string;
  triggerMode: string;
  connectionState: string;
  connectionError: string | null;
  bridgeConnected: boolean;
  emergencyStopped: boolean;
  preemptState: UserPreemptState;
  telemetry: SessionTelemetry;
  metrics: LatencyMetrics;
  feed: FeedItem[];
  includeTranscripts: boolean;
  includeBackendLog: boolean;
  backendLogLines?: string[];
  electronEvents?: Array<{ ts_utc: string; level: string; event: string; detail?: string }>;
}

const SENSITIVE_KEY_SUBSTRINGS = [
  'password',
  'passwd',
  'pwd',
  'secret',
  'token',
  'api_key',
  'apikey',
  'credential',
  'authorization',
  'cookie',
  'capability',
  'private_key',
  'image_base64',
  'base64_jpeg',
  'base64_png',
  'screenshot',
  'audio_b64',
  'pcm',
  'thought_signature',
  'thoughts',
  'raw_audio',
  'raw_image',
];
const SENSITIVE_EXACT_KEYS = new Set(['pan', 'cvv', 'cvc', 'card', 'otp', 'passcode', 'pin', 'raw_image']);
const URL_KEY_NAMES = new Set(['url', 'uri', 'href', 'target_url', 'page_url', 'origin_url']);

const MAX_BUFFER_EVENTS = 500;
const MAX_PENDING_EVENTS = 200;
const MAX_BATCH_SIZE = 50;
const MAX_OFFLINE_BYTES = 120_000;

/**
 * Validate a candidate numeric string against the Luhn checksum (payment card PAN guard).
 * @param digits Digits-only string.
 * @returns True if length is 13–19 and Luhn checksum passes.
 */
function passesLuhn(digits: string): boolean {
  if (!/^\d{13,19}$/.test(digits)) return false;
  let sum = 0;
  let alt = false;
  for (let i = digits.length - 1; i >= 0; i -= 1) {
    let n = digits.charCodeAt(i) - 48;
    if (alt) {
      n *= 2;
      if (n > 9) n -= 9;
    }
    sum += n;
    alt = !alt;
  }
  return sum % 10 === 0;
}

/**
 * Strip query strings and fragments from an HTTP(S) URL so signed tokens never leak into logs.
 * @param rawUrl Candidate URL string.
 * @returns Sanitized URL preserving scheme, host, and path only.
 */
function stripUrlQuery(rawUrl: string): string {
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return rawUrl;
    const hadTail = Boolean(parsed.search || parsed.hash);
    const clean = `${parsed.origin}${parsed.pathname}`;
    return hadTail ? `${clean}?[redacted]` : clean;
  } catch {
    return '[REDACTED_URL]';
  }
}

/**
 * Return true when an object key may hold credentials, capability headers, PANs, or raw media.
 * @param key Object property name.
 */
export function isSensitiveDebugKey(key: string): boolean {
  const low = key.trim().toLowerCase();
  if (!low) return false;
  if (SENSITIVE_EXACT_KEYS.has(low)) return true;
  return SENSITIVE_KEY_SUBSTRINGS.some((sub) => low.includes(sub));
}

/**
 * Scrub secrets, keys, tokens, JWTs, data URIs, URL query strings, and Luhn PANs from text.
 * @param input Raw text string.
 * @param maxLen Maximum output length (default 400).
 * @param key Optional field name owning the text.
 * @returns Sanitized string safe for clipboard export and backend ingestion.
 */
export function scrubDebugText(input: unknown, maxLen = 400, key = ''): string {
  if (input === null || input === undefined) return '';
  let text = String(input);

  // Redact embedded base64 data URIs first
  text = text.replace(/data:[a-z0-9/+.-]+;base64,[A-Za-z0-9+/=]{24,}/gi, '[REDACTED_DATA_URI]');

  // Strip query strings / fragments from HTTP(S) URLs
  if (URL_KEY_NAMES.has(key.toLowerCase()) && /^https?:\/\//i.test(text.trim())) {
    text = stripUrlQuery(text.trim());
  } else if (/https?:\/\//i.test(text)) {
    text = text.replace(/https?:\/\/[^\s"'<>]+/gi, (m) => stripUrlQuery(m));
  }

  text = text
    .replace(/-----BEGIN\s+[A-Z ]*PRIVATE KEY-----[\s\S]*?-----END\s+[A-Z ]*PRIVATE KEY-----/g, '[REDACTED_PRIVATE_KEY]')
    .replace(/AIza[0-9A-Za-z\-_]{16,}/g, '[REDACTED_KEY]')
    .replace(/\bsk-[A-Za-z0-9\-_]{16,}/g, '[REDACTED_KEY]')
    .replace(/\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}/g, '[REDACTED_TOKEN]')
    .replace(/\bxox[baprs]-[A-Za-z0-9\-]{16,}/g, '[REDACTED_TOKEN]')
    .replace(/eyJ[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{8,}/g, '[REDACTED_JWT]')
    .replace(/(bearer\s+)[A-Za-z0-9\-._~+/]+=*/gi, '$1[REDACTED_TOKEN]')
    .replace(
      /(x-goog-api-key|x-pill-capability|authorization|api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;"'&]+/gi,
      '$1=[REDACTED]'
    )
    .replace(/([?&](?:key|api_key|token|auth|sig|signature|access_token)=)[^&\s]+/gi, '$1[REDACTED]')
    .replace(/(?<![A-Za-z0-9_/.-])[A-Za-z0-9+/_=-]{48,}(?![A-Za-z0-9_/.-])/g, '[REDACTED_BLOB]')
    .replace(/(?<![A-Za-z0-9_])(?:\d[ -]?){13,19}(?![A-Za-z0-9_])/g, (candidate) => {
      const digits = candidate.replace(/\D/g, '');
      return passesLuhn(digits) ? '[REDACTED_PAN]' : candidate;
    })
    .replace(/\s+/g, ' ')
    .trim();

  if (text.length > maxLen) {
    return `${text.slice(0, Math.max(1, maxLen - 1))}…`;
  }
  return text;
}

/**
 * Recursively sanitize and bound an arbitrary debug payload before storing or uploading.
 * @param value Raw value.
 * @param key Owning field name.
 * @param depth Current recursion depth (capped at 4).
 */
export function sanitizeDebugValue(value: unknown, key = '', depth = 0): unknown {
  if (key && isSensitiveDebugKey(key)) return '[REDACTED]';
  if (value === null || value === undefined) return value ?? null;
  if (typeof value === 'boolean' || typeof value === 'number') {
    return typeof value === 'number' && !Number.isFinite(value) ? null : value;
  }
  if (typeof value === 'string') {
    return scrubDebugText(value, 400, key);
  }
  if (depth >= 4) return '[MAX_DEPTH]';
  if (Array.isArray(value)) {
    const out = value.slice(0, 16).map((item) => sanitizeDebugValue(item, key, depth + 1));
    if (value.length > 16) out.push(`[+${value.length - 16} more]`);
    return out;
  }
  if (typeof value === 'object') {
    const entries = Object.entries(value as Record<string, unknown>);
    const out: Record<string, unknown> = {};
    for (let i = 0; i < Math.min(entries.length, 24); i += 1) {
      const [k, v] = entries[i];
      const safeKey = k.slice(0, 64);
      out[safeKey] = isSensitiveDebugKey(safeKey) ? '[REDACTED]' : sanitizeDebugValue(v, safeKey, depth + 1);
    }
    if (entries.length > 24) out._truncated_keys = entries.length - 24;
    return out;
  }
  return scrubDebugText(value, 240, key);
}

/**
 * Convert arbitrary input to a sanitized flat string record suitable for `DebugLogEvent.data`.
 */
export function sanitizeDebugData(data?: Record<string, unknown>): Record<string, unknown> {
  if (!data || typeof data !== 'object') return {};
  const cleaned = sanitizeDebugValue(data);
  return cleaned && typeof cleaned === 'object' && !Array.isArray(cleaned)
    ? (cleaned as Record<string, unknown>)
    : {};
}

/**
 * Copy text to the system clipboard preferring Electron's native IPC clipboard bridge
 * (works even when unfocused), then Web Clipboard API, then hidden textarea fallback.
 * @param text Sanitized text payload to copy.
 * @returns True if at least one clipboard mechanism succeeded.
 */
export async function copyTextWithFallback(text: string): Promise<boolean> {
  if (typeof window !== 'undefined' && window.pillBridge?.writeClipboardText) {
    try {
      const res = await window.pillBridge.writeClipboardText(text);
      if (res?.ok) return true;
    } catch {
      // Fall through to navigator.clipboard
    }
  }
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to legacy textarea fallback
    }
  }
  if (typeof document !== 'undefined') {
    try {
      const el = document.createElement('textarea');
      el.value = text;
      el.setAttribute('readonly', 'true');
      el.style.position = 'fixed';
      el.style.top = '-9999px';
      el.style.opacity = '0';
      document.body.appendChild(el);
      el.select();
      const ok = document.execCommand('copy');
      document.body.removeChild(el);
      return ok;
    } catch {
      return false;
    }
  }
  return false;
}

/**
 * Trigger a browser/Electron download of the sanitized debug report file.
 * @param content Serialized report text.
 * @param filename Suggested filename (e.g. `voice-controlled-ai-assistant-for-windows-debug-abc123.md`).
 * @param mimeType MIME type (`text/markdown` or `application/json`).
 */
export function downloadDebugReport(
  content: string,
  filename: string,
  mimeType: 'text/markdown' | 'application/json'
): void {
  if (typeof document === 'undefined' || typeof URL === 'undefined') return;
  const blob = new Blob([content], { type: `${mimeType};charset=utf-8` });
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/**
 * Bounded client-side session flight recorder with non-looping batched upload to `/api/debug/events`.
 */
export class SessionDebugLog {
  private liveSession: LiveSessionSnapshot | null = null;
  private liveRequests = new Set<string>();
  private progressKeys = new Set<string>();
  private liveRevision = 0;
  private liveListeners = new Set<() => void>();

  subscribeLive = (listener: () => void): (() => void) => {
    this.liveListeners.add(listener);
    return () => { this.liveListeners.delete(listener); };
  };

  getLiveRevision = (): number => this.liveRevision;

  private notifyLive(): void {
    this.liveRevision += 1;
    for (const listener of this.liveListeners) listener();
  }

  beginLiveSession(): void {
    this.liveRequests.clear();
    this.progressKeys.clear();
    this.liveSession = { id: crypto.randomUUID(), startedAt: new Date().toISOString(), endedAt: null, events: [], omitted: 0 };
    this.notifyLive();
  }

  endLiveSession(): void {
    if (!this.liveSession || this.liveSession.endedAt) return;
    this.liveSession.endedAt = new Date().toISOString();
    this.notifyLive();
  }

  getLiveSession(): LiveSessionSnapshot | null {
    return this.liveSession;
  }

  snapshotLiveSession(pending?: { kind: string; text: string } | null): LiveSessionSnapshot | null {
    if (!this.liveSession) return null;
    const snapshot = { ...this.liveSession, events: [...this.liveSession.events] };
    if (!snapshot.endedAt && pending?.text.trim()) {
      snapshot.events.push({
        source: 'live', level: 'info', event: 'transcript', ts_utc: new Date().toISOString(),
        data: { role: scrubDebugText(pending.kind, 16), text: scrubDebugText(pending.text, 100_000), partial_turn: true },
      });
      if (pending.text.length > 100_000) snapshot.omitted += 1;
    }
    return snapshot;
  }

  private captureLive(entry: DebugLogEvent, raw?: Record<string, unknown>): void {
    const session = this.liveSession;
    if (!session) return;
    if (entry.request_id && entry.event === 'tool_dispatch' && !session.endedAt) this.liveRequests.add(entry.request_id);
    if (entry.request_id && !this.liveRequests.has(entry.request_id)) return;
    if (session.endedAt && !entry.request_id) return;
    if (entry.event === 'cu_progress' && entry.run_id && typeof entry.data.seq === 'number') {
      const key = entry.run_id + ':' + entry.data.seq;
      if (this.progressKeys.has(key)) return;
      this.progressKeys.add(key);
    }
    // Retain sanitized transcripts in full for the scoped report. The legacy
    // diagnostic buffer deliberately uses short strings and a smaller ring.
    const data = entry.event === 'transcript' && typeof raw?.text === 'string'
      ? { ...entry.data, text: scrubDebugText(raw.text, 100_000) }
      : entry.data;
    const events = session.events as DebugLogEvent[];
    if (events.length >= 20_000) {
      session.omitted += 1;
    } else {
      events.push({ ...entry, data });
      if (entry.event === 'transcript' && typeof raw?.text === 'string' && raw.text.length > 100_000) session.omitted += 1;
    }
    this.notifyLive();
  }

  private buffer: DebugLogEvent[] = [];
  private pending: DebugLogEvent[] = [];
  private errorCount = 0;
  private warnCount = 0;
  private flushTimer: number | null = null;
  private errorFlushTimer: number | null = null;
  private flushing = false;
  private flushFn: ((batch: DebugLogEvent[]) => Promise<boolean>) | null = null;

  /** Record a sanitized client-side event into the local ring buffer and upload queue. */
  record(
    source: DebugEventSource,
    level: DebugEventLevel,
    event: string,
    data?: Record<string, unknown>,
    refs?: { runId?: string; requestId?: string }
  ): DebugLogEvent {
    const entry: DebugLogEvent = {
      source,
      level,
      event: scrubDebugText(event, 80) || 'event',
      ts_utc: new Date().toISOString(),
      ...(refs?.runId ? { run_id: scrubDebugText(refs.runId, 80) } : {}),
      ...(refs?.requestId ? { request_id: scrubDebugText(refs.requestId, 80) } : {}),
      data: sanitizeDebugData(data),
    };
    this.captureLive(entry, data);
    this.buffer.push(entry);
    if (this.buffer.length > MAX_BUFFER_EVENTS) {
      this.buffer.splice(0, this.buffer.length - MAX_BUFFER_EVENTS);
    }
    this.pending.push(entry);
    if (this.pending.length > MAX_PENDING_EVENTS) {
      this.pending.splice(0, this.pending.length - MAX_PENDING_EVENTS);
    }
    if (level === 'error') {
      this.errorCount += 1;
      this.scheduleErrorFlush();
    } else if (level === 'warn') {
      this.warnCount += 1;
    }
    return entry;
  }

  /** Register the async uploader callback (`bridge.postDebugEvents`). */
  setFlushHandler(fn: ((batch: DebugLogEvent[]) => Promise<boolean>) | null): void {
    this.flushFn = fn;
  }

  /** Start periodic background batch flushing (idempotent). */
  startAutoFlush(intervalMs = 2000): void {
    if (this.flushTimer !== null || typeof window === 'undefined') return;
    this.flushTimer = window.setInterval(() => {
      void this.flushNow();
    }, intervalMs);
  }

  /** Stop background timers cleanly on unmount. */
  stopAutoFlush(): void {
    if (typeof window !== 'undefined') {
      if (this.flushTimer !== null) {
        window.clearInterval(this.flushTimer);
        this.flushTimer = null;
      }
      if (this.errorFlushTimer !== null) {
        window.clearTimeout(this.errorFlushTimer);
        this.errorFlushTimer = null;
      }
    }
  }

  private scheduleErrorFlush(): void {
    if (this.errorFlushTimer !== null || !this.flushFn || typeof window === 'undefined') return;
    this.errorFlushTimer = window.setTimeout(() => {
      this.errorFlushTimer = null;
      void this.flushNow();
    }, 120);
  }

  /**
   * Flush up to 50 buffered events to the local bridge.
   * Silently retains events (bounded) on failure — never logs its own upload error.
   */
  async flushNow(): Promise<boolean> {
    if (this.flushing || !this.flushFn || this.pending.length === 0) return false;
    this.flushing = true;
    const batch = this.pending.splice(0, MAX_BATCH_SIZE);
    try {
      const ok = await this.flushFn(batch);
      if (!ok) {
        // Re-queue at head while honoring the hard pending cap
        this.pending = [...batch, ...this.pending].slice(-MAX_PENDING_EVENTS);
      }
      return ok;
    } catch {
      this.pending = [...batch, ...this.pending].slice(-MAX_PENDING_EVENTS);
      return false;
    } finally {
      this.flushing = false;
    }
  }

  /** Return a shallow snapshot of buffered events and counters. */
  getStats(): { eventCount: number; errorCount: number; warnCount: number; pendingCount: number } {
    return {
      eventCount: this.buffer.length,
      errorCount: this.errorCount,
      warnCount: this.warnCount,
      pendingCount: this.pending.length,
    };
  }

  /** Return all currently buffered frontend events (copies array). */
  getEvents(): DebugLogEvent[] {
    return [...this.buffer];
  }

  /** Clear local ring buffer and counters (does not touch backend JSONL history). */
  clear(): void {
    this.liveSession = null;
    this.liveRequests.clear();
    this.progressKeys.clear();
    this.notifyLive();
    this.buffer = [];
    this.pending = [];
    this.errorCount = 0;
    this.warnCount = 0;
  }

  /**
   * Attach idempotent listeners for uncaught `window.error` and `unhandledrejection` events.
   * @returns Cleanup function removing both listeners.
   */
  installGlobalErrorHooks(): () => void {
    if (typeof window === 'undefined') return () => {};
    const onError = (ev: ErrorEvent) => {
      this.record('frontend', 'error', 'window_error', {
        message: scrubDebugText(ev.message || 'Uncaught error', 300),
        filename: scrubDebugText(ev.filename || '', 160),
        line: ev.lineno,
        col: ev.colno,
        stack: scrubDebugText(ev.error?.stack || '', 360),
      });
    };
    const onRejection = (ev: PromiseRejectionEvent) => {
      const reason = ev.reason instanceof Error ? `${ev.reason.message} | ${ev.reason.stack ?? ''}` : String(ev.reason);
      this.record('frontend', 'error', 'unhandled_rejection', {
        reason: scrubDebugText(reason, 360),
      });
    };
    window.addEventListener('error', onError);
    window.addEventListener('unhandledrejection', onRejection);
    return () => {
      window.removeEventListener('error', onError);
      window.removeEventListener('unhandledrejection', onRejection);
    };
  }

  /**
   * Build a standalone paste-ready Markdown bundle directly in the renderer when
   * the local Python bridge is offline, crashed, or timed out.
   */
  buildOfflineMarkdownBundle(snapshot: OfflineSnapshotInput): string {
    const events = this.buffer.filter((e) => snapshot.includeTranscripts || e.event !== 'transcript');
    const feedLines = snapshot.feed
      .filter((item) => snapshot.includeTranscripts || item.kind === 'tool' || item.kind === 'system')
      .slice(-80)
      .map((item) => {
        if (item.kind === 'tool') {
          const st = item.trace?.state ?? item.status;
          const diag = item.trace?.diagnostic ? ` err=${item.trace.diagnostic.error_code}:${scrubDebugText(item.trace.diagnostic.safe_message, 160)}` : '';
          return `[${item.timestamp}] [TOOL] ${item.toolName} status=${st} ms=${item.executionMs ?? '-'} summary="${scrubDebugText(item.trace?.summary ?? item.summary ?? '', 180)}"${diag}`;
        }
        return `[${item.timestamp}] [${item.kind.toUpperCase()}] ${scrubDebugText(item.text, 220)}`;
      });

    const env = {
      mode: 'offline_client_fallback',
      reason: scrubDebugText(snapshot.reason, 200),
      generated_utc: new Date().toISOString(),
      model: snapshot.model,
      computer_use_model: snapshot.computerUseModel,
      cu_provider: snapshot.cuProvider,
      cu_speed_mode: snapshot.cuSpeedMode,
      safety_mode: snapshot.safetyMode,
      trigger_mode: snapshot.triggerMode,
      connection_state: snapshot.connectionState,
      connection_error: snapshot.connectionError ? scrubDebugText(snapshot.connectionError, 260) : null,
      bridge_connected: snapshot.bridgeConnected,
      emergency_stopped: snapshot.emergencyStopped,
      preempted: snapshot.preemptState.preempted,
      telemetry: snapshot.telemetry,
      metrics: snapshot.metrics,
    };

    const parts: string[] = [
      `# ${APP_NAME} — Session Debug Log (Offline Fallback)`,
      '',
      `> ${scrubDebugText(snapshot.reason, 200)} All secrets, tokens, PANs, URL queries, and raw images have been redacted.`,
      '',
      '## Client Environment Snapshot',
      '```json',
      JSON.stringify(env, null, 2),
      '```',
      '',
      '## Frontend Event Timeline',
      '```text',
      ...(events.length
        ? events.map(
            (e) =>
              `[${e.ts_utc}] [${e.source}] [${e.level.toUpperCase()}] ${e.event} ${JSON.stringify(e.data)}`
          )
        : ['(no frontend events recorded)']),
      '```',
      '',
      '## Recent Session Feed',
      '```text',
      ...(feedLines.length ? feedLines : ['(feed empty)']),
      '```',
    ];

    if (snapshot.electronEvents && snapshot.electronEvents.length > 0) {
      parts.push(
        '',
        '## Electron Main Process Events',
        '```text',
        ...snapshot.electronEvents.map(
          (e) => `[${e.ts_utc}] [${e.level.toUpperCase()}] ${scrubDebugText(e.event, 80)}${e.detail ? ` — ${scrubDebugText(e.detail, 220)}` : ''}`
        ),
        '```'
      );
    }

    if (snapshot.includeBackendLog && snapshot.backendLogLines && snapshot.backendLogLines.length > 0) {
      parts.push(
        '',
        '## Bridge stderr Tail (`backend.log`)',
        '```text',
        ...snapshot.backendLogLines.map((l) => scrubDebugText(l, 320)),
        '```'
      );
    }

    let content = parts.join('\n') + '\n';
    if (content.length > MAX_OFFLINE_BYTES) {
      content = content.slice(0, MAX_OFFLINE_BYTES - 80) + '\n\n[... offline bundle truncated ...]\n';
    }
    return content;
  }
}

/** Shared singleton recorder used by `App.tsx`, `bridgeClient.ts`, and `DebugLogPanel.tsx`. */
export const sessionDebugLog = new SessionDebugLog();
