/**
 * Gemini Live Pill — MV3 Service Worker (v1.1.0)
 *
 * Maintains an authenticated loopback WebSocket (`ws://127.0.0.1:<port>/ws/browser-ext`)
 * to the local Python bridge so the agent can list/switch tabs, navigate in-place,
 * and execute DOM reads/clicks/types in <100 ms with zero screenshot round-trips.
 */

const DEFAULT_PORT = 8765;
const ALARM_RECONNECT = 'pill_ext_reconnect';
const ALARM_PING = 'pill_ext_ping';

let ws = null;
let connecting = false;

/**
 * Detect browser brand from userAgent for status display.
 * @returns {string}
 */
function detectBrowserBrand() {
  const ua = navigator.userAgent || '';
  if (ua.includes('Edg/')) return 'edge';
  if (ua.includes('Brave/')) return 'brave';
  if (ua.includes('Chrome/')) return 'chrome';
  return 'chromium';
}

/**
 * Read saved pairing configuration from extension local storage.
 * @returns {Promise<{ port: number; token: string }>}
 */
async function getConfig() {
  const data = await chrome.storage.local.get(['bridgePort', 'pairingToken']);
  const port = Number.parseInt(String(data.bridgePort || DEFAULT_PORT), 10);
  return {
    port: Number.isFinite(port) && port >= 1024 && port <= 65535 ? port : DEFAULT_PORT,
    token: String(data.pairingToken || '').trim(),
  };
}

/**
 * Safely send JSON payload across the active bridge WebSocket.
 * @param {object} obj
 */
function sendJson(obj) {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify(obj));
  }
}

/**
 * Send a command to a tab's content script, injecting `content.js` on demand if needed.
 * @param {number} tabId
 * @param {object} payload
 */
async function sendToTab(tabId, payload) {
  try {
    return await chrome.tabs.sendMessage(tabId, payload);
  } catch {
    await chrome.scripting.executeScript({ target: { tabId }, files: ['content.js'] });
    return await chrome.tabs.sendMessage(tabId, payload);
  }
}

/**
 * Reliably un-minimize and focus a Chrome browser window without clobbering its size.
 *
 * Strategy:
 * - On Windows, calling `chrome.windows.update(id, { focused: true, state: 'maximized' })`
 *   unconditionally maximizes non-maximized or PWA app windows over other visible windows
 *   and can fail to restore minimized windows cleanly.
 * - Only restore to `'normal'` when the window is currently `'minimized'`; otherwise
 *   focus in place so the user's existing window geometry is preserved.
 *
 * @param {number | null | undefined} windowId
 * @returns {Promise<void>}
 */
async function focusBrowserWindow(windowId) {
  if (typeof windowId !== 'number') return;
  try {
    const win = await chrome.windows.get(windowId);
    if (win && win.state === 'minimized') {
      await chrome.windows.update(windowId, { state: 'normal', focused: true });
      return;
    }
    await chrome.windows.update(windowId, { focused: true });
  } catch {
    try {
      await chrome.windows.update(windowId, { focused: true });
    } catch {}
  }
}

/**
 * Return the target tab (explicit `tabId` or active tab in last-focused normal window).
 * @param {number | null | undefined} tabId
 */
async function resolveTab(tabId) {
  if (typeof tabId === 'number' && tabId > 0) {
    return await chrome.tabs.get(tabId);
  }
  const tabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  return tabs[0] || null;
}

/**
 * Score tab title/URL token overlap for fuzzy switching.
 * @param {string} query
 * @param {chrome.tabs.Tab} tab
 * @returns {number}
 */
function scoreTab(query, tab) {
  const q = query.trim().toLowerCase();
  const title = (tab.title || '').toLowerCase();
  const url = (tab.url || '').toLowerCase();
  const hay = `${title} ${url}`;
  if (!q) return 0;
  if (title === q) return 100;
  if (title.includes(q) || url.includes(q)) return 85;
  const tokens = q.split(/[^a-z0-9]+/).filter((t) => t.length >= 2);
  if (!tokens.length) return 0;
  const hits = tokens.filter((t) => hay.includes(t)).length;
  return hits > 0 ? Math.round((hits / tokens.length) * 70) : 0;
}

/**
 * Handle one RPC request from the Python bridge and return a JSON-serializable result.
 * @param {{ id: string; op: string; params?: Record<string, any> }} msg
 */
async function handleRpc(msg) {
  const op = String(msg.op || '');
  const params = msg.params || {};

  if (op === 'list_tabs') {
    const tabs = await chrome.tabs.query({});
    const safeTabs = tabs
      .filter((t) => !t.incognito)
      .map((t) => ({
        tab_id: t.id,
        window_id: t.windowId,
        title: t.title || '',
        url: t.url || '',
        active: Boolean(t.active),
        audible: Boolean(t.audible),
      }));
    return { ok: true, tabs: safeTabs, count: safeTabs.length };
  }

  if (op === 'switch_tab') {
    const allTabs = (await chrome.tabs.query({})).filter((t) => !t.incognito);
    let target = null;
    if (typeof params.tab_id === 'number') {
      target = allTabs.find((t) => t.id === params.tab_id) || null;
    } else if (params.query) {
      let bestScore = 0;
      for (const tab of allTabs) {
        const s = scoreTab(String(params.query), tab);
        if (s > bestScore) {
          bestScore = s;
          target = tab;
        }
      }
      if (bestScore < 30) target = null;
    }
    if (!target || typeof target.id !== 'number') {
      return { ok: false, error: `No open tab matching '${params.query || params.tab_id}'.` };
    }
    await chrome.tabs.update(target.id, { active: true });
    await focusBrowserWindow(target.windowId);
    return {
      ok: true,
      tab_id: target.id,
      window_id: target.windowId,
      title: target.title || '',
      url: target.url || '',
    };
  }

  if (op === 'close_tab') {
    const allTabs = (await chrome.tabs.query({})).filter((t) => !t.incognito);
    let target = null;
    if (typeof params.tab_id === 'number') {
      target = allTabs.find((t) => t.id === params.tab_id) || null;
    } else if (params.query) {
      let bestScore = 0;
      for (const tab of allTabs) {
        const s = scoreTab(String(params.query), tab);
        if (s > bestScore) {
          bestScore = s;
          target = tab;
        }
      }
      if (bestScore < 30) target = null;
    } else {
      target = await resolveTab(null);
    }
    if (!target || typeof target.id !== 'number') {
      return { ok: false, error: 'No matching tab found to close.' };
    }
    await chrome.tabs.remove(target.id);
    return { ok: true, closed_tab_id: target.id, title: target.title || '' };
  }

  if (op === 'navigate_tab') {
    const url = String(params.url || '').trim();
    if (!url || !/^https?:\/\//i.test(url)) {
      return { ok: false, error: 'Only http:// and https:// URLs are permitted.' };
    }
    // Match backend OpenUrlArgs default (false) so omitting same_tab never overwrites a playing tab.
    const sameTab = params.same_tab === true;
    if (sameTab) {
      const tab = await resolveTab(params.tab_id);
      if (tab && typeof tab.id === 'number' && !tab.incognito) {
        const updated = await chrome.tabs.update(tab.id, { url, active: true });
        await focusBrowserWindow(updated.windowId);
        return {
          ok: true,
          tab_id: updated.id,
          window_id: updated.windowId,
          title: updated.title || '',
          url,
          same_tab: true,
        };
      }
    }
    const createOpts = { url, active: true };
    if (typeof params.window_id === 'number' && params.window_id > 0) {
      createOpts.windowId = params.window_id;
    } else {
      try {
        const normalWins = (await chrome.windows.getAll({ windowTypes: ['normal'] }))
          .filter((w) => !w.incognito && typeof w.id === 'number');
        const preferred = normalWins.find((w) => w.focused) || normalWins[0] || null;
        if (preferred) {
          createOpts.windowId = preferred.id;
        }
      } catch {}
    }
    const created = await chrome.tabs.create(createOpts);
    await focusBrowserWindow(created.windowId);
    return {
      ok: true,
      tab_id: created.id,
      window_id: created.windowId,
      title: created.title || '',
      url,
      same_tab: false,
    };
  }

  if (op === 'read_dom' || op === 'dom_click' || op === 'dom_type') {
    const tab = await resolveTab(params.tab_id);
    if (!tab || typeof tab.id !== 'number' || tab.incognito) {
      return { ok: false, error: 'No non-incognito active tab available.' };
    }
    const tabUrl = String(tab.url || '');
    if (!/^https?:\/\//i.test(tabUrl)) {
      return { ok: false, error: 'Cannot script internal browser pages.' };
    }
    await focusBrowserWindow(tab.windowId);
    return await sendToTab(tab.id, { op, ...params });
  }

  return { ok: false, error: `Unsupported extension op: ${op}` };
}

/**
 * Establish the authenticated loopback WebSocket to the Python bridge.
 */
async function connect() {
  if (connecting || (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING))) {
    return;
  }
  const { port, token } = await getConfig();
  if (!token || token.length < 16) {
    await chrome.storage.local.set({ connStatus: 'unpaired' });
    return;
  }
  connecting = true;
  try {
    const sock = new WebSocket(`ws://127.0.0.1:${port}/ws/browser-ext`);
    ws = sock;

    sock.addEventListener('open', async () => {
      connecting = false;
      const tabs = await chrome.tabs.query({}).catch(() => []);
      sendJson({
        type: 'hello',
        token,
        browser: detectBrowserBrand(),
        tab_count: tabs.filter((t) => !t.incognito).length,
      });
      await chrome.storage.local.set({ connStatus: 'connected', lastConnectedAt: Date.now() });
    });

    sock.addEventListener('message', async (event) => {
      let msg;
      try {
        msg = JSON.parse(String(event.data));
      } catch {
        return;
      }
      if (msg.type === 'pong' || msg.type === 'hello_ack') {
        if (msg.type === 'hello_ack' && msg.ok === false) {
          await chrome.storage.local.set({ connStatus: 'auth_failed' });
          sock.close();
        }
        return;
      }
      if (msg.type === 'rpc' && msg.id) {
        try {
          const result = await handleRpc(msg);
          sendJson({ type: 'rpc_result', id: msg.id, ...result });
        } catch (err) {
          sendJson({
            type: 'rpc_result',
            id: msg.id,
            ok: false,
            error: err instanceof Error ? err.message : String(err),
          });
        }
      }
    });

    sock.addEventListener('close', async () => {
      connecting = false;
      if (ws === sock) ws = null;
      const cur = await chrome.storage.local.get(['connStatus']);
      if (cur.connStatus !== 'auth_failed') {
        await chrome.storage.local.set({ connStatus: 'disconnected' });
      }
    });

    sock.addEventListener('error', () => {
      connecting = false;
    });
  } catch {
    connecting = false;
  }
}

chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create(ALARM_RECONNECT, { periodInMinutes: 0.5 });
  chrome.alarms.create(ALARM_PING, { periodInMinutes: 0.33 });
  void connect();
});

chrome.runtime.onStartup.addListener(() => {
  void connect();
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM_RECONNECT) {
    void connect();
  } else if (alarm.name === ALARM_PING && ws && ws.readyState === WebSocket.OPEN) {
    sendJson({ type: 'ping', ts: Date.now() });
  }
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg?.type === 'reconnect') {
    if (ws) {
      try {
        ws.close();
      } catch {}
      ws = null;
    }
    void connect().then(() => sendResponse({ ok: true }));
    return true;
  }
  return false;
});

void connect();
