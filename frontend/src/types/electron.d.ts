/**
 * Ambient TypeScript declarations for the Electron `window.pillBridge` API.
 */

export interface PillBridgeAPI {
  isElectron: boolean;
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
