/**
 * Secure Electron preload script exposing minimal typed Pill window controls.
 */

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('pillBridge', {
  isElectron: true,
  role: process.argv.includes('--gemini-dashboard') ? 'dashboard' : 'pill',
  openDashboard: () => ipcRenderer.invoke('dashboard:open'),
  minimizeDashboard: () => ipcRenderer.invoke('dashboard:minimize'),
  publishPillState: (state) => ipcRenderer.send('pill:publish', state),
  publishPillMeter: (meter) => ipcRenderer.send('pill:meter', meter),
  requestPillState: () => ipcRenderer.send('pill:request'),
  getGlassState: () => ipcRenderer.invoke('pill:get-glass-state'),
  onGlassState: (callback) => {
    const listener = (_event, state) => callback(state);
    ipcRenderer.on('pill:glass-state', listener);
    return () => ipcRenderer.removeListener('pill:glass-state', listener);
  },
  setGlassRects: (rects) => ipcRenderer.send('pill:glass-rects', rects),
  getWindowVisibility: () => ipcRenderer.invoke('windows:get-visibility'),
  onWindowVisibility: (callback) => {
    const listener = (_event, visibility) => callback(visibility);
    ipcRenderer.on('windows:visibility', listener);
    return () => ipcRenderer.removeListener('windows:visibility', listener);
  },
  sendPillAction: (action) => ipcRenderer.send('pill:action', action),
  onPillState: (callback) => {
    const listener = (_event, state) => callback(state);
    ipcRenderer.on('pill:snapshot', listener);
    return () => ipcRenderer.removeListener('pill:snapshot', listener);
  },
  onPillMeter: (callback) => {
    const listener = (_event, state) => callback(state);
    ipcRenderer.on('pill:meter', listener);
    return () => ipcRenderer.removeListener('pill:meter', listener);
  },
  onPillAction: (callback) => {
    const listener = (_event, action) => callback(action);
    ipcRenderer.on('pill:action', listener);
    return () => ipcRenderer.removeListener('pill:action', listener);
  },
  onDashboardBlur: (callback) => {
    const listener = () => callback();
    ipcRenderer.on('dashboard:blur', listener);
    return () => ipcRenderer.removeListener('dashboard:blur', listener);
  },
  voiceApproval: (id, prompt, listen) => ipcRenderer.invoke('pill:voice-approval', id, prompt, Boolean(listen)),
  cancelVoiceApproval: (id) => ipcRenderer.invoke('pill:cancel-voice-approval', id),
  setExpanded: (expanded) => ipcRenderer.invoke('pill:set-expanded', Boolean(expanded)),
  setAlertMode: (alert) => ipcRenderer.invoke('pill:set-alert-mode', Boolean(alert)),
  setDock: (position) => ipcRenderer.invoke('pill:set-dock', position === 'bottom' ? 'bottom' : 'top'),
  dragStart: () => ipcRenderer.invoke('pill:drag-start'),
  dragMove: () => ipcRenderer.invoke('pill:drag-move'),
  dragEnd: () => ipcRenderer.invoke('pill:drag-end'),
  moveBy: (dx, dy) => ipcRenderer.invoke('pill:move-by', dx, dy),
  hide: () => ipcRenderer.invoke('pill:hide'),
  quit: () => ipcRenderer.invoke('pill:quit'),
  resetPosition: () => ipcRenderer.invoke('pill:reset-position'),
  getAutostart: () => ipcRenderer.invoke('pill:get-autostart'),
  setAutostart: (enabled) => ipcRenderer.invoke('pill:set-autostart', Boolean(enabled)),
  installShortcuts: () => ipcRenderer.invoke('pill:install-shortcuts'),
  writeClipboardText: (text) => ipcRenderer.invoke('debug:write-clipboard', text),
  readBackendLogTail: () => ipcRenderer.invoke('debug:read-backend-log'),
  getElectronEvents: () => ipcRenderer.invoke('debug:get-electron-events'),
  saveCrashSnapshot: (content) => ipcRenderer.invoke('debug:save-crash-snapshot', content),
  getAudioDucking: () => ipcRenderer.invoke('audio:get-ducking-preference'),
  setAudioDuckingDoNothing: () => ipcRenderer.invoke('audio:set-ducking-do-nothing'),
  openSoundCommunications: () => ipcRenderer.invoke('audio:open-sound-communications'),
  onHotkey: (callback) => {
    const listener = (_event, action) => callback(action);
    ipcRenderer.on('pill:hotkey', listener);
    return () => ipcRenderer.removeListener('pill:hotkey', listener);
  },
  onState: (callback) => {
    const listener = (_event, state) => callback(state);
    ipcRenderer.on('pill:state', listener);
    return () => ipcRenderer.removeListener('pill:state', listener);
  },
  onBackendStatus: (callback) => {
    const listener = (_event, status) => callback(status);
    ipcRenderer.on('pill:backend-status', listener);
    return () => ipcRenderer.removeListener('pill:backend-status', listener);
  },
});
