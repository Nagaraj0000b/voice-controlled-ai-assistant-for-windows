/**
 * Shared UI state models & canonical outcome types (Phase 0A / v2 contract ready).
 */

import type { RiskLevel } from '../lib/toolSchemas';

export type TerminalRunState =
  | 'succeeded'
  | 'needs_user'
  | 'blocked'
  | 'denied'
  | 'cancelled'
  | 'timed_out'
  | 'partial'
  | 'failed';

export type EffectStatus = 'none' | 'issued' | 'verified' | 'unknown';

export interface RunDiagnostic {
  stage: string;
  error_code: string;
  safe_message: string;
  http_status?: number | null;
  provider_status?: string | null;
  field_path?: string | null;
  quota_bucket?: string | null;
  retry_after_ms?: number | null;
  request_id_from_provider?: string | null;
  retryable?: boolean;
  sdk_error_type?: string | null;
}

export interface RunActionTrace {
  turn: number;
  call_index: number;
  action_id: string;
  action: string;
  intent: string;
  status: string;
  effect: EffectStatus;
  detail?: string;
  evidence?: string | null;
  duration_ms?: number;
}

export interface CanonicalRunTrace {
  runId?: string;
  state: TerminalRunState;
  ok: boolean;
  completed: boolean;
  stoppedReason?: string | null;
  summary: string;
  model?: string;
  mode?: string;
  turns?: number;
  issuedMutations?: number;
  verifiedActions?: number;
  effect?: EffectStatus;
  lastVerified?: string | null;
  pendingAction?: string | null;
  diagnostic?: RunDiagnostic | null;
  phaseTimingsMs?: Record<string, number>;
  actions?: RunActionTrace[];
  loggingHealthy?: boolean;
}

export interface LatencyMetrics {
  connectMs: number | null;
  ttfaMs: number | null;
  lastToolMs: number | null;
  lastCaptureMs: number | null;
  cachedTokens: number | null;
  totalTokens: number | null;
}

export interface SessionTelemetry {
  totalInputTokens: number;
  totalCachedTokens: number;
  totalOutputTokens: number;
  totalThinkingTokens: number;
  lastCaptureMs: number | null;
  lastInferenceMs: number | null;
  lastInjectMs: number | null;
  lastModel: string | null;
  lastThinkingLevel: string | null;
  lastSource: string | null;
  turns: number;
}

export interface WorkflowMacro {
  id: string;
  label: string;
  icon: 'paint' | 'browser' | 'scan' | 'layout' | 'settings' | 'zap';
  prompt: string;
  tool_shortcut?: string | null;
  builtin: boolean;
}

export type FeedItem =
  | {
      id: string;
      kind: 'user' | 'model' | 'system';
      text: string;
      timestamp: string;
      copyable?: boolean;
      metaLabel?: string;
    }
  | {
      id: string;
      kind: 'tool';
      callId: string;
      toolName: string;
      args: Record<string, unknown>;
      risk: RiskLevel;
      status: 'pending_approval' | 'running' | 'completed' | 'needs_user' | 'partial' | 'denied' | 'cancelled' | 'error';
      executionMs?: number;
      summary?: string;
      trace?: CanonicalRunTrace;
      timestamp: string;
    };

export interface PendingApproval {
  callId: string;
  toolName: string;
  args: Record<string, unknown>;
  risk: RiskLevel;
  createdAt: number;
  kind?: 'tool' | 'budget' | 'preempt';
  approveHint?: string;
  denyHint?: string;
}

export interface AuditEntry {
  id: string;
  toolName: string;
  argsPreview: string;
  risk: RiskLevel;
  status: 'ok' | 'denied' | 'cancelled' | 'error';
  executionMs?: number;
  timestamp: string;
}

export type ActionSpeedPreset = 'deliberate' | 'balanced' | 'fast';
export type KeepFocusMode = 'automatic' | 'always_pill' | 'yield_to_target';
export type LanguageMode = 'auto' | 'locked';
export type BrowserChoice = 'default' | 'edge' | 'chrome' | 'brave' | 'firefox';
export type MemoryCategory = 'user_preference' | 'workspace_fact' | 'app_card' | 'procedure' | 'failure_note';
export type MemoryResetScope = 'all' | 'procedures' | 'app_cards' | 'facts';

export interface UserPreferences {
  language_mode: LanguageMode;
  preferred_language_code: string;
  preferred_language_label: string;
  custom_instructions: string;
  action_speed: ActionSpeedPreset;
  keep_focus_mode: KeepFocusMode;
  preferred_browser: BrowserChoice;
  show_ghost_cursor: boolean;
  overlay_bg_color: string;
  overlay_text_color: string;
  overlay_accent_color: string;
  session_budget_usd: number;
  privacy_shield_enabled?: boolean;
  privacy_mask_passwords?: boolean;
  privacy_mask_incognito?: boolean;
  privacy_redaction_mode?: 'mask_rects' | 'pause_frame';
  privacy_blocked_processes?: string[];
  privacy_blocked_title_keywords?: string[];
  privacy_blocked_domains?: string[];
}

export interface MemoryItem {
  id: string;
  category: MemoryCategory;
  canonical_key: string;
  app_process: string;
  title: string;
  content: string;
  metadata: Record<string, unknown>;
  confidence: number;
  hit_count: number;
  created_utc: string;
  updated_utc: string;
  last_used_utc: string | null;
}

export type VoiceApprovalState =
  | 'speaking_prompt'
  | 'listening'
  | 'hearing'
  | 'checking'
  | 'retry'
  | 'approved'
  | 'denied'
  | 'muted'
  | 'fallback';

export interface VoiceApprovalStatus {
  state: VoiceApprovalState;
  transcript?: string;
  message?: string;
}

export interface ErrorLesson {
  id: string;
  signature: string;
  app_process: string;
  domain: string;
  tool_name: string;
  error_pattern: string;
  avoid_rule: string;
  resolution: string;
  occurrence_count: number;
  prevented_count: number;
  severity: 'low' | 'medium' | 'high';
  status: 'active' | 'resolved';
  confidence?: number;
  pinned?: boolean;
  source?: 'tool_error' | 'verifier' | 'trace_miner' | 'user_correction';
  last_verified_utc?: string | null;
  created_utc: string;
  updated_utc: string;
  last_seen_utc: string;
}

export interface InstalledAppEntry {
  id: string;
  display_name: string;
  norm_name: string;
  launch_kind: 'executable' | 'shortcut' | 'aumid' | 'app_uri';
  launch_target: string;
  launch_args: string[];
  working_dir: string;
  exe_path: string;
  process_name: string;
  aumid: string;
  source: string;
  description: string;
  pinned: boolean;
  launch_count: number;
  last_seen_utc: string;
  updated_utc: string;
}

export interface TeachTaskStatus {
  recording: boolean;
  session_id: string;
  task_name: string;
  step_count: number;
  elapsed_s: number;
  recent_steps?: Array<{
    kind: string;
    process_name?: string;
    window_title?: string;
    target_name?: string;
    text?: string;
    keys?: string[];
    redacted?: boolean;
  }>;
}

export interface LogAnalysisSummary {
  scanned_lines: number;
  total_runs: number;
  succeeded_runs: number;
  partial_runs: number;
  failed_runs: number;
  verification_failures: number;
  success_rate_pct: number;
  lessons_created_or_updated: number;
  decayed_lessons: number;
  top_failure_reasons: Array<{ reason: string; count: number }>;
}

export interface PlaybookStep {
  tool_or_action: string;
  label: string;
  args: Record<string, unknown>;
  target_name?: string | null;
  expected_evidence?: string;
  deterministic_step?: RoutineStep | null;
  fallback_goal?: string | null;
}

export interface Playbook {
  id: string;
  canonical_key: string;
  name: string;
  goal_pattern: string;
  trigger_phrases: string[];
  app_process: string;
  domain: string;
  steps: PlaybookStep[];
  verification_summary: string;
  deterministic_ready: boolean;
  success_count: number;
  fail_count: number;
  consecutive_failures: number;
  confidence: number;
  auto_compiled: boolean;
  created_utc: string;
  updated_utc: string;
  last_run_utc: string | null;
}

export interface AppBinding {
  id: string;
  canonical_name: string;
  aliases: string[];
  launch_kind: 'executable' | 'shortcut' | 'aumid' | 'app_uri';
  launch_target: string;
  launch_args: string[];
  working_dir: string;
  process_name: string;
  exe_path: string;
  aumid: string;
  window_class: string;
  window_title_hint: string;
  source: 'demonstration' | 'manual' | 'discovered';
  use_count: number;
  created_utc: string;
  updated_utc: string;
  last_used_utc: string | null;
}

export interface MemoryStats {
  total: number;
  user_preference?: number;
  workspace_fact?: number;
  app_card?: number;
  procedure?: number;
  failure_note?: number;
  error_lesson?: number;
  playbook?: number;
  app_binding?: number;
  installed_app?: number;
}

export interface ReaToolStatus {
  rea_cli_available: boolean;
  npx_available: boolean;
  zword_available: boolean;
  builtin_inspector_ready: boolean;
  recommended_install: string;
}

export interface UserPreemptState {
  preempted: boolean;
  trigger: 'physical_mouse' | 'physical_keyboard' | null;
  requiresExplicitResume: boolean;
}

export interface PrivacyShieldStatus {
  enabled: boolean;
  redacted_count: number;
  reasons: string[];
  frame_paused: boolean;
  last_checked_ms_ago?: number | null;
}

export interface BrowserExtStatus {
  connected: boolean;
  browser: string | null;
  tab_count: number;
  extension_dir: string;
  pairing_token?: string;
}

export interface RoutineStep {
  kind:
    | 'launch_app'
    | 'focus_window'
    | 'open_url'
    | 'web_search'
    | 'browser_switch_tab'
    | 'browser_act'
    | 'media_control'
    | 'click_ui_element'
    | 'uia_set_value'
    | 'keyboard_hotkey'
    | 'keyboard_type'
    | 'wait'
    | 'computer_use_step';
  args: Record<string, unknown>;
  label?: string;
  delay_ms?: number;
  optional?: boolean;
  fallback_goal?: string | null;
}

export interface RoutineParameter {
  name: string;
  description?: string;
  default_value?: string;
  required?: boolean;
}

export interface Routine {
  id: string;
  name: string;
  trigger_phrases: string[];
  steps: RoutineStep[];
  parameters?: RoutineParameter[];
  source?: 'manual' | 'agent' | 'user_demo';
  icon: 'paint' | 'browser' | 'scan' | 'layout' | 'settings' | 'zap';
  run_count: number;
  last_run_utc: string | null;
  created_utc: string;
  updated_utc: string;
}
