/**
 * Popup controller for pairing and viewing sanitized logs for the MV3 Companion Extension.
 */
document.addEventListener('DOMContentLoaded', async () => {
  const portEl = document.getElementById('port');
  const tokenEl = document.getElementById('token');
  const statusEl = document.getElementById('status');
  const versionEl = document.getElementById('version');
  const noteEl = document.getElementById('note');
  const saveBtn = document.getElementById('save');
  const copyLogsBtn = document.getElementById('copyLogs');
  const clearLogsBtn = document.getElementById('clearLogs');

  try {
    versionEl.textContent = `v${chrome.runtime.getManifest().version}`;
  } catch {}

  function renderStatus(st) {
    statusEl.textContent = st || 'unpaired';
    statusEl.className = 'badge';
    if (st === 'connected') statusEl.classList.add('ok');
    else if (st === 'auth_failed') statusEl.classList.add('err');
  }

  const saved = await chrome.storage.local.get(['bridgePort', 'pairingToken', 'connStatus', 'lastError']);
  if (saved.bridgePort) portEl.value = String(saved.bridgePort);
  if (saved.pairingToken) tokenEl.value = String(saved.pairingToken);
  renderStatus(saved.connStatus);
  if (saved.lastError) noteEl.textContent = String(saved.lastError);

  chrome.storage.onChanged.addListener((changes) => {
    if (changes.connStatus) renderStatus(changes.connStatus.newValue);
    if (changes.lastError) noteEl.textContent = String(changes.lastError.newValue || '');
  });

  saveBtn.addEventListener('click', async () => {
    const port = Number.parseInt(portEl.value, 10) || 8765;
    const token = String(tokenEl.value || '').trim();
    await chrome.storage.local.set({ bridgePort: port, pairingToken: token, connStatus: 'connecting', lastError: '' });
    renderStatus('connecting');
    noteEl.textContent = 'Connecting...';
    chrome.runtime.sendMessage({ type: 'reconnect' });
  });

  copyLogsBtn.addEventListener('click', () => {
    chrome.runtime.sendMessage({ type: 'get_logs' }, async (res) => {
      if (!res?.ok) {
        noteEl.textContent = 'Could not read logs.';
        return;
      }
      const header = `# Voice-Controlled AI Assistant for Windows — Browser Companion v${res.ext_version} (${res.browser}) — ${res.logs.length} log entries`;
      const lines = (res.logs || []).map(
        (e) => `[${e.ts}] [${String(e.level || 'info').toUpperCase()}] ${e.event} ${JSON.stringify(e.data || {})}`
      );
      try {
        await navigator.clipboard.writeText([header, ...lines].join('\n'));
        noteEl.textContent = `Copied ${res.logs.length} sanitized log entries.`;
      } catch {
        noteEl.textContent = 'Clipboard write denied.';
      }
    });
  });

  clearLogsBtn.addEventListener('click', () => {
    chrome.runtime.sendMessage({ type: 'clear_logs' }, () => {
      noteEl.textContent = 'Extension logs cleared.';
    });
  });
});
