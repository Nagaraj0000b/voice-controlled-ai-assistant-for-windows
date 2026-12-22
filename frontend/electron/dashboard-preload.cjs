const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('dashboardBridge', {
  send: (action) => ipcRenderer.send('dashboard:action', action),
  requestState: () => ipcRenderer.send('dashboard:request-state'),
  onState: (callback) => {
    const listener = (_event, state) => callback(state);
    ipcRenderer.on('dashboard:state', listener);
    return () => ipcRenderer.removeListener('dashboard:state', listener);
  },
});
