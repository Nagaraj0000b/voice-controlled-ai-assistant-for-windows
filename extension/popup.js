/**
 * Popup controller for pairing the MV3 Companion Extension with the local Pill bridge.
 */
document.addEventListener('DOMContentLoaded', async () => {
  const portEl = document.getElementById('port');
  const tokenEl = document.getElementById('token');
  const statusEl = document.getElementById('status');
  const saveBtn = document.getElementById('save');

  function renderStatus(st) {
    statusEl.textContent = st || 'unpaired';
    statusEl.className = 'badge';
    if (st === 'connected') statusEl.classList.add('ok');
    else if (st === 'auth_failed') statusEl.classList.add('err');
  }

  const saved = await chrome.storage.local.get(['bridgePort', 'pairingToken', 'connStatus']);
  if (saved.bridgePort) portEl.value = String(saved.bridgePort);
  if (saved.pairingToken) tokenEl.value = String(saved.pairingToken);
  renderStatus(saved.connStatus);

  chrome.storage.onChanged.addListener((changes) => {
    if (changes.connStatus) renderStatus(changes.connStatus.newValue);
  });

  saveBtn.addEventListener('click', async () => {
    const port = Number.parseInt(portEl.value, 10) || 8765;
    const token = String(tokenEl.value || '').trim();
    await chrome.storage.local.set({ bridgePort: port, pairingToken: token, connStatus: 'connecting' });
    renderStatus('connecting');
    chrome.runtime.sendMessage({ type: 'reconnect' });
  });
});
