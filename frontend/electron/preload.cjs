/**
 * Secure Electron preload script exposing minimal typed Pill window controls.
 */

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('pillBridge', {
  isElectron: true,
  voiceApproval: (id, prompt, listen) => ipcRenderer.invoke('pill:voice-approval', id, prompt, Boolean(listen)),
  cancelVoiceApproval: (id) => ipcRenderer.invoke('pill:cancel-voice-approval', id),
  setExpanded: (expanded) => ipcRenderer.invoke('pill:set-expanded', Boolean(expanded)),
  setAlertMode: (alert) => ipcRenderer.invoke('pill:set-alert-mode', Boolean(alert)),
  setDock: (position) => ipcRenderer.invoke('pill:set-dock', position === 'bottom' ? 'bottom' : 'top'),
  moveBy: (dx, dy) => ipcRenderer.invoke('pill:move-by', dx, dy),
  hide: () => ipcRenderer.invoke('pill:hide'),
  quit: () => ipcRenderer.invoke('pill:quit'),
  resetPosition: () => ipcRenderer.invoke('pill:reset-position'),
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
});
