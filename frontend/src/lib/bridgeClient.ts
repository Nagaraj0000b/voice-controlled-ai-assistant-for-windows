/**
 * Typed REST + WebSocket client communicating with the local Python Windows
 * Control Bridge on `127.0.0.1:8765` (single-origin when hosted by FastAPI).
 */

import { z } from 'zod';
import { LiveBackendReportSchema } from './liveReport';

const isServedByBridge =
  typeof window !== 'undefined' &&
  (window.location.hostname === '127.0.0.1' || window.location.hostname === 'localhost') &&
  window.location.port !== '5173' &&
  window.location.port !== '4173';

export const BRIDGE_HTTP_URL = isServedByBridge
  ? window.location.origin
  : 'http://127.0.0.1:8765';
export const BRIDGE_WS_URL = isServedByBridge
  ? `${window.location.protocol === 'https:' ? 'wss:' : 'ws:'}//${window.location.host}/ws/control`
  : 'ws://127.0.0.1:8765/ws/control';

export const MonitorInfoSchema = z.object({
  index: z.number().int(),
  left: z.number().int(),
  top: z.number().int(),
  width: z.number().int(),
  height: z.number().int(),
  is_primary: z.boolean(),
});
export type MonitorInfo = z.infer<typeof MonitorInfoSchema>;

export const WindowInfoSchema = z.object({
  hwnd: z.number().int(),
  title: z.string(),
  process_name: z.string(),
  pid: z.number().int(),
  is_active: z.boolean(),
  is_minimized: z.boolean(),
  is_maximized: z.boolean(),
  left: z.number().int(),
  top: z.number().int(),
  width: z.number().int(),
  height: z.number().int(),
  executable_path: z.string().optional(),
  window_class: z.string().optional(),
});
export type WindowInfo = z.infer<typeof WindowInfoSchema>;

export const VoicePresetSchema = z.object({
  name: z.string(),
  label: z.string(),
  description: z.string().default(''),
});
export type VoicePreset = z.infer<typeof VoicePresetSchema>;

export const VoicesResponseSchema = z.object({
  valid: z.boolean(),
  voices: z.array(VoicePresetSchema),
  source: z.enum(['api', 'fallback']),
  message: z.string(),
});
export type VoicesResponse = z.infer<typeof VoicesResponseSchema>;

export const EphemeralTokenResponseSchema = z.object({
  token: z.string(),
  model: z.string(),
  expires_at: z.string(),
  api_version: z.string(),
});
export type EphemeralTokenResponse = z.infer<typeof EphemeralTokenResponseSchema>;

export interface ToolResultPayload {
  request_id: string;
  tool_name: string;
  ok: boolean;
  execution_ms: number;
  data: Record<string, unknown>;
  error?: string | null;
  image_base64?: string | null;
}

export interface ScreenFrameEvent {
  data: string;
  width: number;
  height: number;
  monitor_index: number;
  capture_ms: number;
  hd?: boolean;
}

export interface ComputerUseAcceptedEvent {
  request_id: string;
  run_id: string;
  task_id: string;
  seq: number;
  revision: number;
  deadline_ms: number;
}

export interface ComputerUseProgressEvent {
  request_id: string;
  run_id?: string;
  seq?: number;
  revision?: number;
  step: number;
  turn?: number;
  max_steps: number;
  phase: string;
  action?: string;
  effect?: 'none' | 'issued' | 'verified' | 'unknown';
  elapsed_ms?: number;
  intent: string;
  model?: string;
  mode?: string;
}

const ComputerUseProgressSchema = z.object({
  request_id: z.string().min(1).max(80),
  run_id: z.string().max(80).optional(),
  seq: z.number().int().nonnegative().optional(),
  revision: z.number().int().nonnegative().optional(),
  step: z.number().int().nonnegative(),
  turn: z.number().int().nonnegative().optional(),
  max_steps: z.number().int().nonnegative(),
  phase: z.string().max(256),
  action: z.string().max(500).optional(),
  effect: z.enum(['none', 'issued', 'verified', 'unknown']).optional(),
  elapsed_ms: z.number().nonnegative().optional(),
  intent: z.string().max(4000),
  model: z.string().max(256).optional(),
  mode: z.string().max(256).optional(),
});

export interface ComputerUseConfirmEvent {
  request_id: string;
  run_id?: string;
  seq?: number;
  revision?: number;
  confirm_id: string;
  action_id?: string;
  action: string;
  explanation: string;
  expires_in_ms?: number;
  args: Record<string, unknown>;
}

import type {
  AppBinding,
  BrowserExtStatus,
  ErrorLesson,
  InstalledAppEntry,
  LogAnalysisSummary,
  MemoryItem,
  MemoryResetScope,
  MemoryStats,
  Playbook,
  PrivacyShieldStatus,
  ReaToolStatus,
  Routine,
  RoutineStep,
  TeachTaskStatus,
  UserPreferences,
  WorkflowMacro,
} from '../types/app';
import type { VoiceApprovalClassifyResult } from './voiceApproval';
import type { CursorPhase, SurfaceIsolation, SurfaceKind } from './cursorStore';
import {
  DebugBundleResponseSchema,
  DebugStatusSchema,
  sessionDebugLog,
  type DebugBundleOptions,
  type DebugBundleResponse,
  type DebugLogEvent,
  type DebugStatusResponse,
} from './sessionDebugLog';

export interface SurfaceBoundEvent {
  run_id: string;
  revision: number;
  surface_id: string;
  kind: SurfaceKind;
  isolation: SurfaceIsolation;
  epoch: number;
  input_space: 'css' | 'physical_px';
  width: number;
  height: number;
}

export interface CursorUpdateWireEvent {
  surface_id: string;
  epoch: number;
  frame_id: string;
  cursor_seq: number;
  action_id: string | null;
  space: 'css' | 'physical_px';
  x: number;
  y: number;
  phase: CursorPhase;
  buttons: string[];
  semantic_label?: string;
}

export interface SurfaceFrameWireEvent {
  run_id?: string;
  surface_id: string;
  epoch: number;
  frame_id: string;
  data: string;
}

export interface EffectObservedEvent {
  run_id?: string;
  surface_id: string;
  predicate: string;
  result: string;
  detail?: string;
}

export interface TelemetryUpdateEvent {
  source?: string;
  model?: string | null;
  thinking_level?: string | null;
  input_tokens?: number | null;
  cached_tokens?: number | null;
  output_tokens?: number | null;
  thinking_tokens?: number | null;
  inference_ms?: number | null;
  capture_ms?: number | null;
  inject_ms?: number | null;
  turn?: number | null;
}

export type GlobalHotkeyAction =
  | 'toggle_mic'
  | 'emergency_stop'
  | 'ptt_down'
  | 'ptt_up'
  | 'toggle_session';

export interface BridgeListeners {
  onConnectionChange?: (connected: boolean) => void;
  onReady?: (
    monitors: MonitorInfo[],
    hotkeys: Record<string, boolean>,
    volumePercent: number | null,
    isMuted: boolean | null,
    meta?: {
      emergencyStopped?: boolean;
      credentialId?: string | null;
      hasSavedCredential?: boolean;
      agentBrowserAvailable?: boolean;
      version?: string;
      preferences?: UserPreferences;
      memoryStats?: MemoryStats;
      reaTools?: ReaToolStatus;
    }
  ) => void;
  onScreenFrame?: (frame: ScreenFrameEvent) => void;
  onWindowsSnapshot?: (
    windows: WindowInfo[],
    volumePercent: number | null,
    isMuted: boolean | null
  ) => void;
  onVolumeState?: (volumePercent: number, isMuted: boolean) => void;
  onGlobalHotkey?: (action: GlobalHotkeyAction) => void;
  onComputerUseAccepted?: (ev: ComputerUseAcceptedEvent) => void;
  onComputerUseProgress?: (progress: ComputerUseProgressEvent) => void;
  onComputerUseConfirm?: (confirm: ComputerUseConfirmEvent) => void;
  onComputerUseConfirmDone?: (confirmId: string, requestId?: string, approved?: boolean) => void;
  onHeartbeat?: (runId: string, revision: number, seq: number, elapsedMs: number) => void;
  onSurfaceBound?: (ev: SurfaceBoundEvent) => void;
  onCursorUpdate?: (ev: CursorUpdateWireEvent) => void;
  onSurfaceFrame?: (ev: SurfaceFrameWireEvent) => void;
  onEffectObserved?: (ev: EffectObservedEvent) => void;
  onTelemetryUpdate?: (ev: TelemetryUpdateEvent) => void;
  onUserPreempted?: (trigger: 'physical_mouse' | 'physical_keyboard', requiresExplicitResume: boolean) => void;
  onUserResumed?: (reason: string) => void;
  onDoubleEscStop?: (runId: string | null) => void;
  onPreferencesUpdated?: (prefs: UserPreferences) => void;
  onBrowserExtStatus?: (status: BrowserExtStatus) => void;
  onTeachStatus?: (status: TeachTaskStatus) => void;
  onError?: (message: string) => void;
  onDebugEvent?: (level: 'info' | 'warn' | 'error', event: string, data?: Record<string, unknown>) => void;
}

export class WindowsBridgeClient {
  private ws: WebSocket | null = null;
  private listeners: BridgeListeners;
  private pending = new Map<
    string,
    {
      resolve: (res: ToolResultPayload) => void;
      reject: (err: Error) => void;
      timer: number;
      timeoutMs: number;
      toolName: string;
    }
  >();
  private confirmToRequestId = new Map<string, string>();
  private reconnectTimer: number | null = null;
  private pingTimer: number | null = null;
  private reconnectAttempt = 0;
  private missedPongs = 0;
  private closedManually = false;

  constructor(listeners: BridgeListeners) {
    this.listeners = listeners;
  }

  private stopPingWatchdog(): void {
    if (this.pingTimer !== null) {
      window.clearInterval(this.pingTimer);
      this.pingTimer = null;
    }
    this.missedPongs = 0;
  }

  private startPingWatchdog(sock: WebSocket): void {
    this.stopPingWatchdog();
    this.pingTimer = window.setInterval(() => {
      if (this.ws !== sock || sock.readyState !== WebSocket.OPEN) {
        this.stopPingWatchdog();
        return;
      }
      if (this.missedPongs >= 2) {
        this.listeners.onDebugEvent?.('warn', 'ws_ping_timeout', { missed_pongs: this.missedPongs });
        this.stopPingWatchdog();
        try { sock.close(); } catch {}
        return;
      }
      this.missedPongs += 1;
      try {
        sock.send(JSON.stringify({ v: 2, type: 'ping', ts: Date.now() }));
      } catch {}
    }, 15000);
  }

  connect(): void {
    this.closedManually = false;
    if (this.ws && (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)) {
      return;
    }

    const ws = new WebSocket(BRIDGE_WS_URL);
    this.ws = ws;

    ws.onopen = () => {
      if (this.ws !== ws) return;
      this.reconnectAttempt = 0;
      this.missedPongs = 0;
      this.startPingWatchdog(ws);
      this.listeners.onConnectionChange?.(true);
      this.requestWindowsSnapshot();
    };

    ws.onmessage = (event: MessageEvent<string>) => {
      if (this.ws !== ws) return;
      this.missedPongs = 0;
      try {
        const msg = JSON.parse(event.data) as Record<string, unknown>;
        const type = String(msg.type ?? '');

        if (type === 'bridge_ready') {
          const monitors = z.array(MonitorInfoSchema).safeParse(msg.monitors);
          const hotkeys = (msg.hotkeys as Record<string, boolean>) ?? {};
          const cred = (msg.credential as { credential_id?: string | null; has_saved?: boolean } | undefined) ?? {};
          this.listeners.onReady?.(
            monitors.success ? monitors.data : [],
            hotkeys,
            typeof msg.volume_percent === 'number' ? msg.volume_percent : null,
            typeof msg.is_muted === 'boolean' ? msg.is_muted : null,
            {
              emergencyStopped: Boolean(msg.emergency_stopped),
              credentialId: cred.credential_id ?? null,
              hasSavedCredential: Boolean(cred.has_saved),
              agentBrowserAvailable: Boolean(msg.agent_browser_available),
              version: typeof msg.version === 'string' ? msg.version : undefined,
              preferences: msg.preferences as UserPreferences | undefined,
              memoryStats: msg.memory_stats as MemoryStats | undefined,
              reaTools: msg.rea_tools as ReaToolStatus | undefined,
            }
          );
        } else if (type === 'computer_use_accepted') {
          this.listeners.onComputerUseAccepted?.({
            request_id: String(msg.request_id ?? ''),
            run_id: String(msg.run_id ?? ''),
            task_id: String(msg.task_id ?? ''),
            seq: Number(msg.seq ?? 1),
            revision: Number(msg.revision ?? 1),
            deadline_ms: Number(msg.deadline_ms ?? 150000),
          });
        } else if (type === 'run_heartbeat') {
          this.listeners.onHeartbeat?.(
            String(msg.run_id ?? ''),
            Number(msg.revision ?? 1),
            Number(msg.seq ?? 0),
            Number(msg.elapsed_ms ?? 0)
          );
        } else if (type === 'tool_result') {
          const reqId = String(msg.request_id ?? '');
          const inflight = this.pending.get(reqId);
          if (inflight) {
            window.clearTimeout(inflight.timer);
            this.pending.delete(reqId);
            inflight.resolve({
              request_id: reqId,
              tool_name: String(msg.tool_name ?? ''),
              ok: Boolean(msg.ok),
              execution_ms: Number(msg.execution_ms ?? 0),
              data: (msg.data as Record<string, unknown>) ?? {},
              error: msg.error ? String(msg.error) : null,
              image_base64: msg.image_base64 ? String(msg.image_base64) : null,
            });
          }
        } else if (type === 'screen_frame') {
          this.listeners.onScreenFrame?.({
            data: String(msg.data ?? ''),
            width: Number(msg.width ?? 0),
            height: Number(msg.height ?? 0),
            monitor_index: Number(msg.monitor_index ?? 1),
            capture_ms: Number(msg.capture_ms ?? 0),
            hd: Boolean(msg.hd),
          });
        } else if (type === 'windows_snapshot') {
          const parsed = z.array(WindowInfoSchema).safeParse(msg.windows);
          if (parsed.success) {
            this.listeners.onWindowsSnapshot?.(
              parsed.data,
              typeof msg.volume_percent === 'number' ? msg.volume_percent : null,
              typeof msg.is_muted === 'boolean' ? msg.is_muted : null
            );
          }
        } else if (type === 'volume_state') {
          this.listeners.onVolumeState?.(
            Number(msg.volume_percent ?? 0),
            Boolean(msg.is_muted)
          );
        } else if (type === 'hotkey') {
          const raw = String(msg.action ?? '');
          const action =
            raw === 'emergency_stop' ||
            raw === 'ptt_down' ||
            raw === 'ptt_up' ||
            raw === 'toggle_session'
              ? raw
              : 'toggle_mic';
          this.listeners.onGlobalHotkey?.(action);
        } else if (type === 'computer_use_progress') {
          const progress = ComputerUseProgressSchema.safeParse({
            request_id: msg.request_id,
            run_id: msg.run_id ? String(msg.run_id) : undefined,
            seq: typeof msg.seq === 'number' ? msg.seq : undefined,
            revision: typeof msg.revision === 'number' ? msg.revision : undefined,
            step: Number(msg.step ?? msg.action_index ?? 1),
            turn: typeof msg.turn === 'number' ? msg.turn : undefined,
            max_steps: Number(msg.max_steps ?? 14),
            phase: String(msg.phase ?? 'thinking'),
            action: msg.action ? String(msg.action) : undefined,
            effect: (typeof msg.effect === 'string' ? msg.effect : 'none') as ComputerUseProgressEvent['effect'],
            elapsed_ms: typeof msg.elapsed_ms === 'number' ? msg.elapsed_ms : undefined,
            intent: String(msg.detail ?? msg.intent ?? '').slice(0, 4000),
            model: msg.model ? String(msg.model) : undefined,
            mode: msg.mode ? String(msg.mode) : undefined,
          });
          if (progress.success) this.listeners.onComputerUseProgress?.(progress.data);
        } else if (type === 'computer_use_confirm') {
          const confirmId = String(msg.confirm_id ?? '');
          const reqId = String(msg.request_id ?? '');
          const expiresInMs = typeof msg.expires_in_ms === 'number' ? msg.expires_in_ms : 45000;
          if (confirmId && reqId) {
            this.confirmToRequestId.set(confirmId, reqId);
          }
          const inflight = reqId ? this.pending.get(reqId) : undefined;
          if (inflight) {
            window.clearTimeout(inflight.timer);
            inflight.timer = this.scheduleToolTimeout(
              reqId,
              inflight.toolName,
              Math.max(expiresInMs + 25000, inflight.timeoutMs)
            );
          }
          this.listeners.onComputerUseConfirm?.({
            request_id: reqId,
            run_id: msg.run_id ? String(msg.run_id) : undefined,
            seq: typeof msg.seq === 'number' ? msg.seq : undefined,
            revision: typeof msg.revision === 'number' ? msg.revision : undefined,
            confirm_id: confirmId,
            action_id: msg.action_id ? String(msg.action_id) : undefined,
            action: String(msg.action ?? 'action'),
            explanation: String(msg.effect_preview ?? msg.explanation ?? 'Confirm sensitive action'),
            expires_in_ms: expiresInMs,
            args: (msg.args as Record<string, unknown>) ?? {},
          });
        } else if (type === 'computer_use_confirm_done') {
          const confirmId = String(msg.confirm_id ?? '');
          const reqId = String(msg.request_id ?? '') || this.confirmToRequestId.get(confirmId) || '';
          this.confirmToRequestId.delete(confirmId);
          const inflight = reqId ? this.pending.get(reqId) : undefined;
          if (inflight) {
            window.clearTimeout(inflight.timer);
            inflight.timer = this.scheduleToolTimeout(reqId, inflight.toolName, inflight.timeoutMs);
          }
          this.listeners.onComputerUseConfirmDone?.(
            confirmId,
            reqId || undefined,
            typeof msg.approved === 'boolean' ? msg.approved : undefined
          );
        } else if (type === 'surface_bound') {
          this.listeners.onSurfaceBound?.({
            run_id: String(msg.run_id ?? ''),
            revision: Number(msg.revision ?? 1),
            surface_id: String(msg.surface_id ?? ''),
            kind: (msg.kind as SurfaceKind) ?? 'browser',
            isolation: (msg.isolation as SurfaceIsolation) ?? 'independent',
            epoch: Number(msg.epoch ?? 1),
            input_space: msg.input_space === 'physical_px' ? 'physical_px' : 'css',
            width: Number(msg.width ?? 1440),
            height: Number(msg.height ?? 900),
          });
        } else if (type === 'cursor_update') {
          this.listeners.onCursorUpdate?.({
            surface_id: String(msg.surface_id ?? ''),
            epoch: Number(msg.epoch ?? 1),
            frame_id: String(msg.frame_id ?? ''),
            cursor_seq: Number(msg.cursor_seq ?? 0),
            action_id: msg.action_id ? String(msg.action_id) : null,
            space: msg.space === 'physical_px' ? 'physical_px' : 'css',
            x: Number(msg.x ?? 0),
            y: Number(msg.y ?? 0),
            phase: (msg.phase as CursorPhase) ?? 'idle',
            buttons: Array.isArray(msg.buttons) ? msg.buttons.map(String) : [],
            semantic_label: typeof msg.semantic_label === 'string' ? msg.semantic_label : undefined,
          });
        } else if (type === 'surface_frame') {
          this.listeners.onSurfaceFrame?.({
            run_id: msg.run_id ? String(msg.run_id) : undefined,
            surface_id: String(msg.surface_id ?? ''),
            epoch: Number(msg.epoch ?? 1),
            frame_id: String(msg.frame_id ?? ''),
            data: String(msg.data ?? ''),
          });
        } else if (type === 'effect_observed') {
          this.listeners.onEffectObserved?.({
            run_id: msg.run_id ? String(msg.run_id) : undefined,
            surface_id: String(msg.surface_id ?? ''),
            predicate: String(msg.predicate ?? ''),
            result: String(msg.result ?? ''),
            detail: typeof msg.detail === 'string' ? msg.detail : undefined,
          });
        } else if (type === 'telemetry_update') {
          this.listeners.onTelemetryUpdate?.({
            source: typeof msg.source === 'string' ? msg.source : undefined,
            model: typeof msg.model === 'string' ? msg.model : null,
            thinking_level: typeof msg.thinking_level === 'string' ? msg.thinking_level : null,
            input_tokens: typeof msg.input_tokens === 'number' ? msg.input_tokens : null,
            cached_tokens: typeof msg.cached_tokens === 'number' ? msg.cached_tokens : null,
            output_tokens: typeof msg.output_tokens === 'number' ? msg.output_tokens : null,
            thinking_tokens: typeof msg.thinking_tokens === 'number' ? msg.thinking_tokens : null,
            inference_ms: typeof msg.inference_ms === 'number' ? msg.inference_ms : null,
            capture_ms: typeof msg.capture_ms === 'number' ? msg.capture_ms : null,
            inject_ms: typeof msg.inject_ms === 'number' ? msg.inject_ms : null,
            turn: typeof msg.turn === 'number' ? msg.turn : null,
          });
        } else if (type === 'user_preempted') {
          const trig = msg.trigger === 'physical_keyboard' ? 'physical_keyboard' : 'physical_mouse';
          this.listeners.onUserPreempted?.(trig, Boolean(msg.requires_explicit_resume));
        } else if (type === 'user_resumed') {
          this.listeners.onUserResumed?.(String(msg.reason ?? 'resumed'));
        } else if (type === 'double_esc_stop') {
          this.listeners.onDoubleEscStop?.(msg.run_id ? String(msg.run_id) : null);
        } else if (type === 'browser_ext_status') {
          this.listeners.onBrowserExtStatus?.({
            connected: Boolean(msg.connected),
            browser: typeof msg.browser === 'string' ? msg.browser : null,
            tab_count: Number(msg.tab_count ?? 0),
            extension_dir: String(msg.extension_dir ?? ''),
          });
        } else if (type === 'preferences_updated' && msg.preferences) {
          this.listeners.onPreferencesUpdated?.(msg.preferences as UserPreferences);
        } else if (type === 'teach_status') {
          this.listeners.onTeachStatus?.({
            recording: Boolean(msg.recording),
            session_id: String(msg.session_id ?? ''),
            task_name: String(msg.task_name ?? ''),
            step_count: Number(msg.step_count ?? 0),
            elapsed_s: Number(msg.elapsed_s ?? 0),
            recent_steps: Array.isArray(msg.recent_steps)
              ? (msg.recent_steps as TeachTaskStatus['recent_steps'])
              : undefined,
          });
        } else if (type === 'error') {
          this.listeners.onError?.(String(msg.message ?? 'Bridge error'));
        }
      } catch {
        this.listeners.onError?.('Malformed message from local Windows bridge.');
      }
    };

    ws.onclose = (ev) => {
      if (this.ws !== ws) return;
      this.ws = null;
      this.stopPingWatchdog();
      this.listeners.onConnectionChange?.(false);
      this.listeners.onDebugEvent?.('warn', 'ws_closed', {
        code: ev?.code ?? null,
        reason: ev?.reason || null,
        manual: this.closedManually,
      });
      this.confirmToRequestId.clear();
      for (const [id, entry] of this.pending.entries()) {
        window.clearTimeout(entry.timer);
        entry.reject(new Error('Windows bridge disconnected.'));
        this.pending.delete(id);
      }
      if (!this.closedManually) {
        const baseDelay = Math.min(6000, 800 * Math.pow(2, this.reconnectAttempt));
        const jitter = Math.round(Math.random() * 250);
        this.reconnectAttempt = Math.min(this.reconnectAttempt + 1, 5);
        this.reconnectTimer = window.setTimeout(() => {
          this.reconnectTimer = null;
          this.connect();
        }, baseDelay + jitter);
      }
    };

    ws.onerror = () => {
      // onclose handles reconnect cleanly
    };
  }

  disconnect(): void {
    this.closedManually = true;
    this.stopPingWatchdog();
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    const current = this.ws;
    this.ws = null;
    current?.close();
  }

  isConnected(): boolean {
    return this.ws?.readyState === WebSocket.OPEN;
  }

  executeTool(
    toolName: string,
    args: Record<string, unknown>,
    options?: {
      requestId?: string;
      liveCallId?: string;
      timeoutMs?: number;
      credentialId?: string | null;
      apiKey?: string;
      safetyMode?: 'tiered' | 'auto' | 'confirm_all';
    } | number
  ): Promise<ToolResultPayload> {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
      return Promise.reject(new Error('Bridge offline.'));
    }

    // Phase 1 client deadline: 155 s for CU (5 s above backend 150 s deadline)
    const defaultTimeout =
      toolName === 'computer_use'
        ? 155000
        : toolName === 'browser_task' || toolName === 'draw_in_canvas'
          ? 120000
          : 20000;
    const timeoutMs =
      typeof options === 'number' ? options : (options?.timeoutMs ?? defaultTimeout);
    const opts = typeof options === 'object' ? options : undefined;

    const requestId = opts?.requestId || `t_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`;
    const direct = !opts?.liveCallId;
    if (direct) {
      sessionDebugLog.record('tool', 'info', 'tool_dispatch', { tool: toolName, inputs: args }, { requestId });
    }
    const result = new Promise<ToolResultPayload>((resolve, reject) => {
      const timer = this.scheduleToolTimeout(requestId, toolName, timeoutMs);

      this.pending.set(requestId, { resolve, reject, timer, timeoutMs, toolName });
      const payload: Record<string, unknown> = {
        v: 2,
        type: 'execute_tool',
        request_id: requestId,
        tool_name: toolName,
        args,
        ...(opts?.liveCallId ? { live_call_id: opts.liveCallId } : {}),
        ...(opts?.safetyMode ? { safety_mode: opts.safetyMode } : {}),
      };
      const needsKey = ['computer_use', 'draw_in_canvas', 'browser_task', 'quick_read_screen', 'deep_think'].includes(toolName);
      if (opts?.credentialId) {
        payload.credential_id = opts.credentialId;
      } else if (opts?.apiKey && needsKey) {
        payload.api_key = opts.apiKey.trim();
      }
      this.ws?.send(JSON.stringify(payload));
    });
    if (!direct) return result;
    return result.then((response) => {
      sessionDebugLog.record('tool', response.ok ? 'info' : 'error', 'tool_response', {
        tool: toolName, ok: response.ok, execution_ms: response.execution_ms,
        error: response.error,
      }, { requestId });
      return response;
    }, (error: unknown) => {
      sessionDebugLog.record('tool', 'error', 'tool_dispatch_error', { tool: toolName, error: String(error) }, { requestId });
      throw error;
    });
  }

  /**
   * Schedule or reschedule a client-side tool execution timeout, ensuring
   * interactive automation runs emit a targeted stop when a deadline expires.
   *
   * @param requestId - Unique in-flight tool request identifier.
   * @param toolName - Name of the tool executing on the bridge.
   * @param timeoutMs - Timeout duration in milliseconds.
   * @returns Browser timer handle for cancellation or rescheduling.
   */
  private scheduleToolTimeout(requestId: string, toolName: string, timeoutMs: number): number {
    return window.setTimeout(() => {
      const inflight = this.pending.get(requestId);
      if (!inflight) return;
      this.pending.delete(requestId);
      // Phase 1: NEVER abandon an active CU worker on client timeout — send targeted stop + query state!
      if (toolName === 'computer_use' || toolName === 'browser_task' || toolName === 'draw_in_canvas') {
        this.cancelComputerUse({ requestId, reason: 'client_timeout' });
        this.getRun(requestId, 0);
      } else {
        this.cancelComputerUse({ requestId, reason: 'client_timeout' });
      }
      inflight.reject(
        new Error(`${toolName} timed out (${timeoutMs}ms) — targeted stop sent; stop unconfirmed until acknowledged.`)
      );
    }, timeoutMs);
  }

  cancelComputerUse(opts?: { requestId?: string; runId?: string; revision?: number; reason?: string }): void {
    if (!this.isConnected()) return;
    this.ws?.send(
      JSON.stringify({
        v: 2,
        type: 'cancel_computer_use',
        request_id: opts?.requestId ?? null,
        run_id: opts?.runId ?? null,
        revision: opts?.revision ?? null,
        reason: opts?.reason ?? 'user_stop',
      })
    );
  }

  steerComputerUse(runId: string, revision: number, instruction: string): void {
    if (!this.isConnected()) return;
    this.ws?.send(
      JSON.stringify({
        v: 2,
        type: 'steer_computer_use',
        run_id: runId,
        revision,
        instruction,
      })
    );
  }

  getRun(requestId: string, afterSeq = 0): void {
    if (!this.isConnected()) return;
    this.ws?.send(
      JSON.stringify({
        v: 2,
        type: 'get_run',
        request_id: requestId,
        after_seq: afterSeq,
      })
    );
  }

  replyComputerUseConfirm(confirmId: string, approved: boolean, runId?: string, revision?: number): void {
    if (!this.isConnected()) return;
    this.ws?.send(
      JSON.stringify({
        v: 2,
        type: 'computer_use_confirm_reply',
        confirm_id: confirmId,
        approved: Boolean(approved),
        ...(runId ? { run_id: runId } : {}),
        ...(revision !== undefined ? { revision } : {}),
      })
    );
  }

  rearmEmergencyStop(): void {
    if (!this.isConnected()) return;
    this.ws?.send(JSON.stringify({ v: 2, type: 'rearm_emergency_stop' }));
  }

  pauseRun(): void {
    if (!this.isConnected()) return;
    this.ws?.send(JSON.stringify({ v: 2, type: 'pause_run' }));
  }

  resumeRun(): void {
    if (!this.isConnected()) return;
    this.ws?.send(JSON.stringify({ v: 2, type: 'resume_run' }));
  }

  takeOverSurface(): void {
    if (!this.isConnected()) return;
    this.ws?.send(JSON.stringify({ v: 2, type: 'take_over' }));
  }

  returnSurfaceControl(): void {
    if (!this.isConnected()) return;
    this.ws?.send(JSON.stringify({ v: 2, type: 'return_control' }));
  }

  resumePreempt(): void {
    if (!this.isConnected()) return;
    this.ws?.send(JSON.stringify({ v: 2, type: 'resume_preempt' }));
  }

  setPillTextFocused(focused: boolean): void {
    if (!this.isConnected()) return;
    this.ws?.send(JSON.stringify({ v: 2, type: 'set_pill_text_focused', focused: Boolean(focused) }));
  }

  async getPreferences(): Promise<UserPreferences | null> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/preferences`);
    if (!res.ok) return null;
    const body = (await res.json()) as { preferences?: UserPreferences };
    return body.preferences ?? null;
  }

  async updatePreferences(patch: Partial<UserPreferences>): Promise<UserPreferences> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/preferences`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(String((detail as { detail?: string }).detail ?? res.statusText));
    }
    const body = (await res.json()) as { preferences: UserPreferences };
    return body.preferences;
  }

  async listMemory(opts?: { category?: string; q?: string; limit?: number }): Promise<{ items: MemoryItem[]; stats: MemoryStats }> {
    const params = new URLSearchParams();
    if (opts?.category) params.set('category', opts.category);
    if (opts?.q) params.set('q', opts.q);
    if (opts?.limit) params.set('limit', String(opts.limit));
    const qs = params.toString();
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/memory${qs ? `?${qs}` : ''}`);
    if (!res.ok) return { items: [], stats: { total: 0 } };
    const body = (await res.json()) as { items?: MemoryItem[]; stats?: MemoryStats };
    return { items: body.items ?? [], stats: body.stats ?? { total: 0 } };
  }

  async saveMemory(input: { category?: string; title: string; content: string; app_process?: string }): Promise<{ item: MemoryItem; stats: MemoryStats }> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/memory`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(input),
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(String((detail as { detail?: string }).detail ?? res.statusText));
    }
    return (await res.json()) as { item: MemoryItem; stats: MemoryStats };
  }

  async deleteMemory(id: string): Promise<MemoryStats | null> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/memory/${encodeURIComponent(id)}`, { method: 'DELETE' });
    if (!res.ok) return null;
    const body = (await res.json()) as { stats?: MemoryStats };
    return body.stats ?? null;
  }

  async resetMemory(scope: MemoryResetScope = 'all'): Promise<{ deleted_count: number; stats: MemoryStats }> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/memory/reset`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ scope }),
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(String((detail as { detail?: string }).detail ?? res.statusText));
    }
    return (await res.json()) as { deleted_count: number; stats: MemoryStats };
  }

  async inspectAppCard(titleOrProcess?: string, deep = false): Promise<{ report: Record<string, unknown>; stats: MemoryStats }> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/app-cards/inspect`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title_or_process: titleOrProcess || null, deep, save_to_memory: true }),
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(String((detail as { detail?: string }).detail ?? res.statusText));
    }
    return (await res.json()) as { report: Record<string, unknown>; stats: MemoryStats };
  }

  async getReaDiagnostics(): Promise<{ tools: ReaToolStatus; default_browser: string; memory_stats: MemoryStats } | null> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/diagnostics/rea`);
    if (!res.ok) return null;
    return (await res.json()) as { tools: ReaToolStatus; default_browser: string; memory_stats: MemoryStats };
  }

  async getPrivacyShield(): Promise<{ config: Record<string, unknown>; status: PrivacyShieldStatus } | null> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/privacy`);
    if (!res.ok) return null;
    return (await res.json()) as { config: Record<string, unknown>; status: PrivacyShieldStatus };
  }

  async getBrowserExtStatus(): Promise<BrowserExtStatus | null> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/browser-ext/status`);
    if (!res.ok) return null;
    return (await res.json()) as BrowserExtStatus;
  }

  async rotateBrowserExtToken(): Promise<BrowserExtStatus> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/browser-ext/rotate-token`, { method: 'POST' });
    if (!res.ok) {
      throw new Error(`Token rotation failed (${res.status}).`);
    }
    return (await res.json()) as BrowserExtStatus;
  }

  async classifyVoiceApproval(input: {
    audioBase64: string;
    mimeType?: 'audio/wav' | 'audio/pcm;rate=16000';
    actionSummary: string;
    languageHint?: string;
    credentialId?: string | null;
    apiKey?: string;
  }): Promise<VoiceApprovalClassifyResult> {
    const headers: Record<string, string> = { 'Content-Type': 'application/json' };
    if (input.credentialId) {
      headers['X-Credential-Id'] = input.credentialId;
    } else if (input.apiKey?.trim()) {
      headers['X-Gemini-Api-Key'] = input.apiKey.trim();
    }
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/voice-approval/classify`, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        audio_base64: input.audioBase64,
        mime_type: input.mimeType ?? 'audio/wav',
        action_summary: input.actionSummary.slice(0, 300),
        ...(input.languageHint ? { language_hint: input.languageHint } : {}),
      }),
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(String((detail as { detail?: string }).detail ?? res.statusText));
    }
    return (await res.json()) as VoiceApprovalClassifyResult;
  }

  async getMemoryBrief(opts?: { q?: string; appProcess?: string; domain?: string; maxChars?: number }): Promise<{ brief: string; stats: MemoryStats }> {
    const params = new URLSearchParams();
    if (opts?.q) params.set('q', opts.q);
    if (opts?.appProcess) params.set('app_process', opts.appProcess);
    if (opts?.domain) params.set('domain', opts.domain);
    if (opts?.maxChars) params.set('max_chars', String(opts.maxChars));
    const qs = params.toString();
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/memory/brief${qs ? `?${qs}` : ''}`);
    if (!res.ok) return { brief: '', stats: { total: 0 } };
    const body = (await res.json()) as { brief?: string; stats?: MemoryStats };
    return { brief: body.brief ?? '', stats: body.stats ?? { total: 0 } };
  }

  async listErrorLessons(limit = 50): Promise<ErrorLesson[]> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/lessons?limit=${encodeURIComponent(String(limit))}`);
    if (!res.ok) return [];
    const body = (await res.json()) as { lessons?: ErrorLesson[] };
    return Array.isArray(body.lessons) ? body.lessons : [];
  }

  async deleteErrorLesson(id: string): Promise<void> {
    await fetch(`${BRIDGE_HTTP_URL}/api/lessons/${encodeURIComponent(id)}`, { method: 'DELETE' });
  }

  async listPlaybooks(limit = 50): Promise<Playbook[]> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/playbooks?limit=${encodeURIComponent(String(limit))}`);
    if (!res.ok) return [];
    const body = (await res.json()) as { playbooks?: Playbook[] };
    return Array.isArray(body.playbooks) ? body.playbooks : [];
  }

  async runPlaybook(id: string): Promise<{ ok: boolean; summary: string; elapsed_ms?: number }> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/playbooks/${encodeURIComponent(id)}/run`, {
      method: 'POST',
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(String((detail as { detail?: string }).detail ?? res.statusText));
    }
    return (await res.json()) as { ok: boolean; summary: string; elapsed_ms?: number };
  }

  async promotePlaybook(id: string): Promise<Routine> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/playbooks/${encodeURIComponent(id)}/promote`, {
      method: 'POST',
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(String((detail as { detail?: string }).detail ?? res.statusText));
    }
    const body = (await res.json()) as { routine: Routine };
    return body.routine;
  }

  async deletePlaybook(id: string): Promise<void> {
    await fetch(`${BRIDGE_HTTP_URL}/api/playbooks/${encodeURIComponent(id)}`, { method: 'DELETE' });
  }

  /** Fetch all persisted user-taught Windows App Bindings. */
  async listAppBindings(limit = 50): Promise<AppBinding[]> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/app-bindings?limit=${encodeURIComponent(String(limit))}`);
    if (!res.ok) return [];
    const body = (await res.json()) as { bindings?: AppBinding[] };
    return Array.isArray(body.bindings) ? body.bindings : [];
  }

  /** Delete a persisted App Binding by ID, canonical name, or alias. */
  async deleteAppBinding(id: string): Promise<MemoryStats | null> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/app-bindings/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    });
    if (!res.ok) return null;
    const body = (await res.json()) as { stats?: MemoryStats };
    return body.stats ?? null;
  }

  async listRoutines(): Promise<Routine[]> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/routines`);
    if (!res.ok) return [];
    const body = (await res.json()) as { routines?: Routine[] };
    return Array.isArray(body.routines) ? body.routines : [];
  }

  async saveRoutine(input: {
    id?: string;
    name: string;
    trigger_phrases?: string[];
    steps: RoutineStep[];
    icon?: Routine['icon'];
  }): Promise<Routine> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/routines`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(input),
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(String((detail as { detail?: string }).detail ?? res.statusText));
    }
    const body = (await res.json()) as { routine: Routine };
    return body.routine;
  }

  async deleteRoutine(id: string): Promise<void> {
    await fetch(`${BRIDGE_HTTP_URL}/api/routines/${encodeURIComponent(id)}`, { method: 'DELETE' });
  }

  async runRoutine(
    id: string,
    params?: Record<string, string>
  ): Promise<{ ok: boolean; summary: string; elapsed_ms?: number; healed_steps?: number; missing_parameters?: string[] }> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/routines/${encodeURIComponent(id)}/run`, {
      method: 'POST',
      headers: params && Object.keys(params).length > 0 ? { 'Content-Type': 'application/json' } : undefined,
      body: params && Object.keys(params).length > 0 ? JSON.stringify({ params }) : undefined,
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(String((detail as { detail?: string }).detail ?? res.statusText));
    }
    return (await res.json()) as {
      ok: boolean;
      summary: string;
      elapsed_ms?: number;
      healed_steps?: number;
      missing_parameters?: string[];
    };
  }

  async listInstalledApps(query = ''): Promise<InstalledAppEntry[]> {
    const qs = query.trim() ? `?q=${encodeURIComponent(query.trim())}` : '';
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/apps/catalog${qs}`);
    if (!res.ok) return [];
    const body = (await res.json()) as { apps?: InstalledAppEntry[] };
    return Array.isArray(body.apps) ? body.apps : [];
  }

  async rescanInstalledApps(): Promise<{ total: number; added: number; updated: number; removed: number }> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/apps/rescan`, { method: 'POST' });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(String((detail as { detail?: string }).detail ?? res.statusText));
    }
    return (await res.json()) as { total: number; added: number; updated: number; removed: number };
  }

  async pinInstalledApp(appId: string, pinned: boolean): Promise<InstalledAppEntry> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/apps/catalog/${encodeURIComponent(appId)}/pin`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ pinned }),
    });
    if (!res.ok) throw new Error(res.statusText);
    const body = (await res.json()) as { app: InstalledAppEntry };
    return body.app;
  }

  async bindInstalledAppAlias(input: {
    canonical_name: string;
    aliases: string[];
    launch_target: string;
    launch_kind: 'executable' | 'shortcut' | 'aumid' | 'app_uri';
  }): Promise<AppBinding | null> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/apps/bindings`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        canonical_name: input.canonical_name,
        aliases: input.aliases,
        launch_target: input.launch_target,
        launch_kind: input.launch_kind,
        source: 'manual',
      }),
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(String((detail as { detail?: string }).detail ?? res.statusText));
    }
    const body = (await res.json()) as { binding?: AppBinding };
    return body.binding ?? null;
  }

  async getTeachStatus(): Promise<TeachTaskStatus> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/teach/status`);
    if (!res.ok) return { recording: false, session_id: '', task_name: '', step_count: 0, elapsed_s: 0 };
    return (await res.json()) as TeachTaskStatus;
  }

  async startTeachTask(taskName: string, narration = ''): Promise<TeachTaskStatus & { ok: boolean; error?: string }> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/teach/start`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ task_name: taskName, narration }),
    });
    if (!res.ok) throw new Error(res.statusText);
    return (await res.json()) as TeachTaskStatus & { ok: boolean; error?: string };
  }

  async stopTeachTask(taskName?: string): Promise<{ ok: boolean; summary?: string; routine?: Routine; error?: string }> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/teach/stop`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(taskName ? { task_name: taskName } : {}),
    });
    if (!res.ok) throw new Error(res.statusText);
    return (await res.json()) as { ok: boolean; summary?: string; routine?: Routine; error?: string };
  }

  async cancelTeachTask(): Promise<void> {
    await fetch(`${BRIDGE_HTTP_URL}/api/teach/cancel`, { method: 'POST' }).catch(() => undefined);
  }

  async analyzeErrorLogs(): Promise<{ analysis: LogAnalysisSummary; lessons: ErrorLesson[] }> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/lessons/analyze`, { method: 'POST' });
    if (!res.ok) throw new Error(res.statusText);
    return (await res.json()) as { analysis: LogAnalysisSummary; lessons: ErrorLesson[] };
  }

  async updateErrorLesson(
    lessonId: string,
    patch: { pinned?: boolean; status?: 'active' | 'resolved'; avoid_rule?: string; resolution?: string }
  ): Promise<ErrorLesson> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/lessons/${encodeURIComponent(lessonId)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    });
    if (!res.ok) throw new Error(res.statusText);
    const body = (await res.json()) as { lesson: ErrorLesson };
    return body.lesson;
  }

  async recordCorrection(input: {
    mistake: string;
    correct_behavior: string;
    preferred_browser?: 'default' | 'edge' | 'chrome' | 'brave' | 'firefox';
  }): Promise<{ ok: boolean; summary?: string }> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/corrections`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(input),
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(String((detail as { detail?: string }).detail ?? res.statusText));
    }
    return (await res.json()) as { ok: boolean; summary?: string };
  }

  async listWorkflows(): Promise<WorkflowMacro[]> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/workflows`);
    if (!res.ok) return [];
    const body = (await res.json()) as { workflows?: WorkflowMacro[] };
    return Array.isArray(body.workflows) ? body.workflows : [];
  }

  async createWorkflow(input: { label: string; icon: WorkflowMacro['icon']; prompt: string }): Promise<WorkflowMacro> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/workflows`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(input),
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(String((detail as { detail?: string }).detail ?? res.statusText));
    }
    const body = (await res.json()) as { workflow: WorkflowMacro };
    return body.workflow;
  }

  async deleteWorkflow(id: string): Promise<void> {
    await fetch(`${BRIDGE_HTTP_URL}/api/workflows/${encodeURIComponent(id)}`, { method: 'DELETE' });
  }

  async storeCredential(apiKey: string, remember: boolean): Promise<{ credential_id: string; remembered: boolean; has_saved: boolean }> {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/credentials`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ api_key: apiKey.trim(), remember }),
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(String((detail as { detail?: string }).detail ?? res.statusText));
    }
    return (await res.json()) as { credential_id: string; remembered: boolean; has_saved: boolean };
  }

  async forgetCredential(): Promise<void> {
    await fetch(`${BRIDGE_HTTP_URL}/api/credentials`, { method: 'DELETE' }).catch(() => undefined);
  }

  startScreenStream(monitorIndex: number, fps: number, options?: { adaptiveFps?: boolean }): void {
    if (!this.isConnected()) return;
    this.ws?.send(
      JSON.stringify({
        type: 'start_screen_stream',
        config: {
          monitor_index: monitorIndex,
          fps,
          max_width: 960,
          jpeg_quality: 62,
          skip_if_unchanged: true,
          adaptive_fps: options?.adaptiveFps ?? true,
        },
      })
    );
  }

  stopScreenStream(): void {
    if (!this.isConnected()) return;
    this.ws?.send(JSON.stringify({ type: 'stop_screen_stream' }));
  }

  captureScreen(monitorIndex: number): void {
    if (!this.isConnected()) return;
    this.ws?.send(
      JSON.stringify({
        type: 'capture_screen',
        config: { monitor_index: monitorIndex, max_width: 1024 },
      })
    );
  }

  clearOverlay(): void {
    if (!this.isConnected()) return;
    this.ws?.send(JSON.stringify({ type: 'clear_overlay' }));
  }

  requestWindowsSnapshot(): void {
    if (!this.isConnected()) return;
    this.ws?.send(JSON.stringify({ type: 'list_windows' }));
  }

  setVolume(volumePercent: number): void {
    if (!this.isConnected()) return;
    this.ws?.send(
      JSON.stringify({
        type: 'set_volume',
        volume_percent: Math.max(0, Math.min(100, Math.round(volumePercent))),
      })
    );
  }

  triggerEmergencyStop(): void {
    if (!this.isConnected()) return;
    this.ws?.send(JSON.stringify({ type: 'emergency_stop' }));
  }

  clearEmergencyStop(): void {
    if (!this.isConnected()) return;
    this.ws?.send(JSON.stringify({ type: 'clear_emergency_stop' }));
  }

  async mintEphemeralToken(
    apiKey: string,
    model: string,
    credentialId?: string | null
  ): Promise<EphemeralTokenResponse> {
    const headers: Record<string, string> = { 'Content-Type': 'application/json' };
    if (credentialId) {
      headers['X-Credential-Id'] = credentialId;
    } else if (apiKey.trim()) {
      headers['X-Gemini-Api-Key'] = apiKey.trim();
    }
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/auth/ephemeral-token`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ model }),
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(String((detail as { detail?: string }).detail ?? res.statusText));
    }
    return EphemeralTokenResponseSchema.parse(await res.json());
  }

  async verifyKeyAndFetchVoices(apiKey: string, credentialId?: string | null): Promise<VoicesResponse> {
    const headers: Record<string, string> = {};
    if (credentialId) {
      headers['X-Credential-Id'] = credentialId;
    } else if (apiKey.trim()) {
      headers['X-Gemini-Api-Key'] = apiKey.trim();
    }
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/voices`, {
      method: 'POST',
      headers,
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({ detail: res.statusText }));
      throw new Error(String((detail as { detail?: string }).detail ?? res.statusText));
    }
    return VoicesResponseSchema.parse(await res.json());
  }

  /**
   * Upload a bounded batch of sanitized client/Live/Electron debug events to the local bridge.
   * Never throws or logs on failure to prevent infinite debug-logging feedback loops.
   */
  async postDebugEvents(events: DebugLogEvent[]): Promise<boolean> {
    if (!events.length) return true;
    try {
      const res = await fetch(`${BRIDGE_HTTP_URL}/api/debug/events`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ events: events.slice(0, 50) }),
      });
      return res.ok;
    } catch {
      return false;
    }
  }

  /** Fetch compact live counters for the active backend session debug recorder. */
  async getSessionDebugStatus(): Promise<DebugStatusResponse | null> {
    try {
      const res = await fetch(`${BRIDGE_HTTP_URL}/api/debug/status`);
      if (!res.ok) return null;
      return DebugStatusSchema.parse(await res.json());
    } catch {
      return null;
    }
  }

  /**
   * Fetch a complete, sanitized, paste-ready session debug bundle from the local bridge.
   * Throws when the bridge is unreachable so callers can cleanly invoke offline fallback.
   */
  async getSessionDebugLog(options: DebugBundleOptions = {}): Promise<DebugBundleResponse> {
    const params = new URLSearchParams({
      format: options.format ?? 'markdown',
      include_transcripts: String(options.includeTranscripts ?? true),
      include_backend_log: String(options.includeBackendLog ?? true),
      session_only: String(options.sessionOnly ?? true),
      max_events: String(options.maxEvents ?? 300),
    });
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/debug/session-log?${params.toString()}`);
    if (!res.ok) {
      throw new Error(`Debug log fetch failed (${res.status})`);
    }
    return DebugBundleResponseSchema.parse(await res.json());
  }

  async getLiveReport(requestIds: string[], startedAt: string, cutoff: string) {
    const res = await fetch(`${BRIDGE_HTTP_URL}/api/debug/live-report`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ request_ids: requestIds, started_at: startedAt, cutoff }),
      signal: AbortSignal.timeout(8000),
    });
    if (!res.ok) throw new Error(`Report unavailable (${res.status})`);
    return LiveBackendReportSchema.parse(await res.json());
  }

  /** Rotate the backend session flight recorder to a fresh logical session ID. */
  async startNewDebugSession(reason = 'manual'): Promise<DebugStatusResponse | null> {
    try {
      const res = await fetch(`${BRIDGE_HTTP_URL}/api/debug/session-log/new`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ reason }),
      });
      if (!res.ok) return null;
      return DebugStatusSchema.parse(await res.json());
    } catch {
      return null;
    }
  }

  /** Clear in-memory events on the backend without deleting rotating JSONL files. */
  async clearSessionDebugLog(): Promise<DebugStatusResponse | null> {
    try {
      const res = await fetch(`${BRIDGE_HTTP_URL}/api/debug/session-log/clear`, { method: 'POST' });
      if (!res.ok) return null;
      return DebugStatusSchema.parse(await res.json());
    } catch {
      return null;
    }
  }
}
