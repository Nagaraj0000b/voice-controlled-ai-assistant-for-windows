/**
 * Ambient TypeScript declarations for the Electron `window.pillBridge` API.
 */

import type { PillBarProps } from '../components/PillBar';
import type { PendingApproval, VoiceApprovalStatus } from './app';

export type PillSnapshot = Omit<PillBarProps, 'isSpeakingRef' | 'micRmsRef' | 'speakerRmsRef' | 'expanded' | 'compactOnly' | 'onStartStop' | 'onToggleMute' | 'onPttDown' | 'onPttUp' | 'onToggleVision' | 'onToggleExpand' | 'onOpenSetup' | 'onOpenDashboard' | 'onCancelComputerUse' | 'onResumePreempt' | 'onRearmEmergencyStop' | 'onHidePill'> & {
  dockPosition: 'top' | 'bottom';
  approval: PendingApproval | null;
  voiceStatus: VoiceApprovalStatus | null;
};

export type PillMeter = { mic: number; speaker: number; speaking: boolean };
export type GlassTone = 'dark' | 'light';
export type GlassSurfaceState = { native: boolean; pillTone: GlassTone; approvalTone: GlassTone };
export type GlassClientRect = { x: number; y: number; width: number; height: number };
export type GlassRectsPayload = { pill: GlassClientRect | null; approval: GlassClientRect | null };
export type WindowVisibility = { dashboard: boolean; pill: boolean };
export type AudioDuckingState = { supported: boolean; value: number; label: string; isDefault: boolean };
export type PillAction =
  | { type: 'start-stop' | 'mute' | 'ptt-down' | 'ptt-up' | 'vision' | 'cancel' | 'resume' | 'rearm' }
  | { type: 'approve'; callId: string }
  | { type: 'deny'; callId: string };

export interface PillBridgeAPI {
  isElectron: boolean;
  role: 'dashboard' | 'pill';
  openDashboard: () => Promise<void>;
  minimizeDashboard: () => Promise<void>;
  publishPillState: (state: PillSnapshot) => void;
  publishPillMeter: (meter: PillMeter) => void;
  requestPillState: () => void;
  getGlassState?: () => Promise<GlassSurfaceState>;
  onGlassState?: (callback: (state: GlassSurfaceState) => void) => () => void;
  setGlassRects?: (rects: GlassRectsPayload) => void;
  getWindowVisibility: () => Promise<WindowVisibility>;
  onWindowVisibility: (callback: (visibility: WindowVisibility) => void) => () => void;
  sendPillAction: (action: PillAction) => void;
  onPillState: (callback: (state: PillSnapshot) => void) => () => void;
  onPillMeter: (callback: (meter: PillMeter) => void) => () => void;
  onPillAction: (callback: (action: PillAction) => void) => () => void;
  onDashboardBlur: (callback: () => void) => () => void;
  voiceApproval: (id: string, prompt: string, listen: boolean) => Promise<{ id: string; decision: 'approve' | 'deny' | 'unavailable' }>;
  cancelVoiceApproval: (id: string) => Promise<void>;
  setExpanded: (expanded: boolean) => Promise<{ expanded: boolean }>;
  setAlertMode: (alert: boolean) => Promise<{ alert: boolean }>;
  setDock: (position: 'top' | 'bottom') => Promise<{ dock: 'top' | 'bottom' }>;
  dragStart?: () => Promise<void>;
  dragMove?: () => Promise<void>;
  dragEnd?: () => Promise<void>;
  moveBy: (dx: number, dy: number) => Promise<void>;
  hide: () => Promise<void>;
  quit: () => Promise<void>;
  resetPosition: () => Promise<void>;
  getAutostart?: () => Promise<{ enabled: boolean }>;
  setAutostart?: (enabled: boolean) => Promise<{ enabled: boolean }>;
  installShortcuts?: () => Promise<{ ok: boolean; message: string }>;
  writeClipboardText?: (text: string) => Promise<{ ok: boolean }>;
  readBackendLogTail?: () => Promise<{ ok: boolean; lines: string[]; path?: string }>;
  getElectronEvents?: () => Promise<Array<{ ts_utc: string; level: string; event: string; detail?: string }>>;
  saveCrashSnapshot?: (content: string) => Promise<{ ok: boolean; path?: string }>;
  getAudioDucking?: () => Promise<AudioDuckingState>;
  setAudioDuckingDoNothing?: () => Promise<{ ok: boolean; value: number; label: string; error?: string }>;
  openSoundCommunications?: () => Promise<{ ok: boolean }>;
  onHotkey: (
    cb: (action: 'toggle_mic' | 'emergency_stop' | 'toggle_voice_text' | 'ptt_down' | 'ptt_up' | 'toggle_session') => void
  ) => () => void;
  onState: (cb: (state: { expanded?: boolean }) => void) => () => void;
  onBackendStatus?: (cb: (status: { status: 'running' | 'restarting' | 'crashed'; detail?: string; attempt?: number }) => void) => () => void;
}

declare global {
  interface Window {
    pillBridge?: PillBridgeAPI;
  }
}

export {};
