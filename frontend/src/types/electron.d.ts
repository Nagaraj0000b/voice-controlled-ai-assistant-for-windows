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
  moveBy: (dx: number, dy: number) => Promise<void>;
  hide: () => Promise<void>;
  quit: () => Promise<void>;
  resetPosition: () => Promise<void>;
  onHotkey: (cb: (action: 'toggle_mic' | 'emergency_stop' | 'toggle_voice_text') => void) => () => void;
  onState: (cb: (state: { expanded?: boolean }) => void) => () => void;
}

declare global {
  interface Window {
    pillBridge?: PillBridgeAPI;
  }
}

export {};
