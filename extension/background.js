/**
 * Voice-Controlled AI Assistant for Windows — MV3 Service Worker (v1.1.1)
 *
 * Maintains an authenticated loopback WebSocket (`ws://127.0.0.1:<port>/ws/browser-ext`)
 * to the local Python bridge so the agent can list/switch tabs, navigate in-place,
 * and execute DOM reads/clicks/types in <100 ms with zero screenshot round-trips.
 * Includes a bounded sanitized debug ring buffer and exponential reconnect backoff
 * so offline retries stay quiet and diagnostics flow into the Pill's session debug log.
 */

const DEFAULT_PORT = 8765;
const ALARM_RECONNECT = 'pill_ext_reconnect';
const ALARM_PING = 'pill_ext_ping';
const LOG_STORAGE_KEY = 'extDebugLogs';
const MAX_LOG_ENTRIES = 80;
const RECONNECT_BACKOFF_MS = [30_000, 60_000, 120_000, 300_000];
const SENSITIVE_KEY_RE = /token|secret|password|auth|key|cookie|pan/i;

let ws = null;
let connecting = false;
let helloAcked = false;
let failedAttempts = 0;
let nextRetryAtMs = 0;
let missedPongs = 0;
let logBuffer = [];
let logLoaded = false;

/**
 * Return the extension manifest version string for telemetry and debug logs.
 * @returns {string}
 */
function getExtVersion() {
  try {
    return String(chrome.runtime.getManifest().version || '1.1.1');
  } catch {
    return '1.1.1';
  }
}

/**
 * Strip query strings/fragments from HTTP(S) URLs before writing them to logs.
 * @param {string} raw
 * @returns {string}
 */
function sanitizeLogString(raw) {
  const s = String(raw || '').slice(0, 220);
  return s.replace(/https?:\/\/[^\s"'<>]+/gi, (match) => {
    try {
      const u = new URL(match);
      const hasTail = Boolean(u.search || u.hash);
      return `${u.origin}${u.pathname}${hasTail ? '?[redacted]' : ''}`;
    } catch {
      return '[url]';
    }
  });
}

/**
 * Recursively redact sensitive fields and bound values in an extension log payload.
 * @param {Record<string, any> | undefined} data
 * @returns {Record<string, any>}
 */
function sanitizeLogData(data) {
  if (!data || typeof data !== 'object') return {};
  const out = {};
  for (const [k, v] of Object.entries(data).slice(0, 12)) {
    if (SENSITIVE_KEY_RE.test(k)) {
      out[k] = '[REDACTED]';
    } else if (typeof v === 'string') {
      out[k] = sanitizeLogString(v);
    } else if (typeof v === 'number' || typeof v === 'boolean' || v === null) {
      out[k] = v;
    } else {
      out[k] = sanitizeLogString(String(v));
    }
  }
  return out;
}

/**
 * Load persisted extension debug logs from `chrome.storage.local` once per SW wakeup.
 * @returns {Promise<Array<object>>}
 */
async function ensureLogLoaded() {
  if (logLoaded) return logBuffer;
  try {
    const saved = await chrome.storage.local.get([LOG_STORAGE_KEY]);
    if (Array.isArray(saved[LOG_STORAGE_KEY])) {
      logBuffer = saved[LOG_STORAGE_KEY].slice(-MAX_LOG_ENTRIES);
    }
  } catch {}
  logLoaded = true;
  return logBuffer;
}

/**
 * Record a sanitized lifecycle/RPC log entry in the local ring buffer and forward it
 * to the bridge WebSocket when connected.
 * @param {'debug' | 'info' | 'warn' | 'error'} level
 * @param {string} event
 * @param {Record<string, any>} [data]
 * @returns {Promise<void>}
 */
async function recordExtLog(level, event, data) {
  await ensureLogLoaded();
  const safeLevel = ['debug', 'info', 'warn', 'error'].includes(level) ? level : 'info';
  const entry = {
    ts: new Date().toISOString(),
    level: safeLevel,
    event: String(event || 'event').slice(0, 48),
    data: sanitizeLogData(data),
  };
  logBuffer.push(entry);
  if (logBuffer.length > MAX_LOG_ENTRIES) {
    logBuffer = logBuffer.slice(-MAX_LOG_ENTRIES);
  }
  try {
    await chrome.storage.local.set({ [LOG_STORAGE_KEY]: logBuffer });
  } catch {}
  if (ws && ws.readyState === WebSocket.OPEN && helloAcked && event !== 'ext_log') {
    try {
      ws.send(JSON.stringify({ type: 'ext_log', ...entry }));
    } catch {}
  }
}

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
      void recordExtLog('debug', 'focus_window', { window_id: windowId, prev_state: 'minimized', next_state: 'normal' });
      return;
    }
    await chrome.windows.update(windowId, { focused: true });
    void recordExtLog('debug', 'focus_window', { window_id: windowId, prev_state: win?.state || 'unknown' });
  } catch (err) {
    void recordExtLog('warn', 'focus_window_error', {
      window_id: windowId,
      error: err instanceof Error ? err.message : String(err),
    });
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
 * Wait briefly for a newly created or navigated tab to settle with a real title or `complete` status.
 * @param {number} tabId
 * @param {number} [timeoutMs=1500]
 * @returns {Promise<{ title: string; status: string }>}
 */
async function waitForTabReady(tabId, timeoutMs = 1500) {
  const isRealTitle = (title) => {
    const t = String(title || '').trim().toLowerCase();
    if (!t || t === 'untitled' || t === 'new tab' || t.startsWith('http://') || t.startsWith('https://')) {
      return false;
    }
    // Chrome sets scheme-less URL strings (e.g. 'us.gamesplanet.com/account/login') while loading.
    if (/^[a-z0-9-]+(\.[a-z0-9-]+)+(\/|\?|#|$)/i.test(t) && !/\s/.test(t)) {
      return false;
    }
    return true;
  };
  try {
    const current = await chrome.tabs.get(tabId);
    if (current && (current.status === 'complete' || isRealTitle(current.title))) {
      return { title: current.title || '', status: current.status || 'complete' };
    }
  } catch {
    return { title: '', status: 'unknown' };
  }
  return await new Promise((resolve) => {
    let done = false;
    const finish = (title, status) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      chrome.tabs.onUpdated.removeListener(onUpdated);
      resolve({ title: String(title || ''), status: String(status || 'loading') });
    };
    const onUpdated = (updatedId, changeInfo, tab) => {
      if (updatedId !== tabId) return;
      const title = changeInfo.title || tab?.title || '';
      const status = changeInfo.status || tab?.status || 'loading';
      if (status === 'complete' || isRealTitle(title)) {
        finish(title, status);
      }
    };
    const timer = setTimeout(async () => {
      try {
        const latest = await chrome.tabs.get(tabId);
        finish(latest?.title || '', latest?.status || 'loading');
      } catch {
        finish('', 'loading');
      }
    }, Math.max(200, timeoutMs));
    chrome.tabs.onUpdated.addListener(onUpdated);
  });
}

/**
 * Handle one RPC request from the Python bridge and return a JSON-serializable result.
 * @param {{ id: string; op: string; params?: Record<string, any> }} msg
 */
async function handleRpc(msg) {
  const op = String(msg.op || '');
  const params = msg.params || {};

  if (op === 'list_tabs') {
    const [tabs, wins] = await Promise.all([
      chrome.tabs.query({}),
      chrome.windows.getAll({}).catch(() => []),
    ]);
    const winMap = new Map();
    for (const w of wins) {
      if (typeof w.id === 'number') {
        winMap.set(w.id, w);
      }
    }
    const safeTabs = tabs
      .filter((t) => !t.incognito)
      .map((t) => {
        const win = winMap.get(t.windowId);
        return {
          tab_id: t.id,
          window_id: t.windowId,
          title: t.title || '',
          url: t.url || '',
          active: Boolean(t.active),
          audible: Boolean(t.audible),
          window_state: win?.state || 'unknown',
          window_focused: Boolean(win?.focused),
        };
      });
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
    let windowId = target.windowId;
    let adoptedWindow = false;
    if (params.adopt_new_window === true) {
      try {
        const adopted = await chrome.windows.create({ tabId: target.id, focused: true });
        if (adopted && typeof adopted.id === 'number') {
          windowId = adopted.id;
          adoptedWindow = true;
          void recordExtLog('info', 'adopt_tab_window', {
            tab_id: target.id,
            prev_window_id: target.windowId ?? null,
            window_id: adopted.id,
          });
        }
      } catch (err) {
        void recordExtLog('warn', 'adopt_tab_window_error', {
          tab_id: target.id,
          error: err instanceof Error ? err.message : String(err),
        });
      }
    }
    await chrome.tabs.update(target.id, { active: true });
    await focusBrowserWindow(windowId);
    return {
      ok: true,
      tab_id: target.id,
      window_id: windowId,
      title: target.title || '',
      url: target.url || '',
      ...(adoptedWindow ? { adopted_window: true } : {}),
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
    const forceNewWindow = params.force_new_window === true;
    // Match backend OpenUrlArgs default (false) so omitting same_tab never overwrites a playing tab.
    const sameTab = params.same_tab === true && !forceNewWindow;
    if (sameTab) {
      const tab = await resolveTab(params.tab_id);
      if (tab && typeof tab.id === 'number' && !tab.incognito) {
        const updated = await chrome.tabs.update(tab.id, { url, active: true });
        await focusBrowserWindow(updated.windowId);
        const ready = await waitForTabReady(updated.id, 1500);
        return {
          ok: true,
          tab_id: updated.id,
          window_id: updated.windowId,
          title: ready.title || updated.title || '',
          url,
          same_tab: true,
          load_status: ready.status,
        };
      }
    }
    if (forceNewWindow) {
      const win = await chrome.windows.create({ url, focused: true });
      const createdTab = Array.isArray(win?.tabs) ? win.tabs[0] : null;
      const ready = typeof createdTab?.id === 'number' ? await waitForTabReady(createdTab.id, 1500) : { title: '', status: 'loading' };
      return {
        ok: true,
        tab_id: createdTab?.id ?? null,
        window_id: win?.id ?? null,
        title: ready.title || createdTab?.title || '',
        url,
        same_tab: false,
        created_window: true,
        load_status: ready.status,
      };
    }
    const createOpts = { url, active: true };
    let reusedWindow = false;
    let matchedVisibleWindow = false;
    if (typeof params.window_id === 'number' && params.window_id > 0) {
      createOpts.windowId = params.window_id;
      reusedWindow = true;
    } else {
      let normalWins = [];
      try {
        normalWins = (await chrome.windows.getAll({ populate: true, windowTypes: ['normal'] }))
          .filter((w) => !w.incognito && typeof w.id === 'number');
      } catch {}
      if (normalWins.length === 0) {
        const win = await chrome.windows.create({ url, focused: true });
        const createdTab = Array.isArray(win?.tabs) ? win.tabs[0] : null;
        const ready = typeof createdTab?.id === 'number' ? await waitForTabReady(createdTab.id, 1500) : { title: '', status: 'loading' };
        return {
          ok: true,
          tab_id: createdTab?.id ?? null,
          window_id: win?.id ?? null,
          title: ready.title || createdTab?.title || '',
          url,
          same_tab: false,
          created_window: true,
          load_status: ready.status,
        };
      }
      let lastFocusedId = null;
      try {
        const lastWin = await chrome.windows.getLastFocused?.({ populate: false, windowTypes: ['normal'] });
        if (lastWin && typeof lastWin.id === 'number') {
          lastFocusedId = lastWin.id;
        }
      } catch {}
      const rankWin = (w) => {
        if (w.focused && w.state !== 'minimized') return 0;
        if (lastFocusedId !== null && w.id === lastFocusedId && w.state !== 'minimized') return 1;
        if (w.state !== 'minimized') return 2;
        return 3;
      };
      normalWins.sort((a, b) => rankWin(a) - rankWin(b));
      const stripBrand = (t) =>
        String(t || '')
          .replace(/\s*[-–—]\s*(google chrome|microsoft edge|brave|mozilla firefox).*$/i, '')
          .replace(/^\(\d+\+?\)\s*/, '')
          .trim()
          .toLowerCase();
      const wantedTitle = stripBrand(params.preferred_window_title);
      const getActiveTitle = (w) => {
        const tabs = Array.isArray(w.tabs) ? w.tabs : [];
        const activeTab = tabs.find((t) => t && t.active) || tabs[0];
        return activeTab ? stripBrand(activeTab.title) : '';
      };
      let matchedByDesktopWin = null;
      if (wantedTitle) {
        // Exact normalized title match first (ordered by focused/lastFocused priority),
        // then safe multi-word substring match (never matching 'youtube' <-> 'youtube music').
        matchedByDesktopWin = normalWins.find((w) => getActiveTitle(w) === wantedTitle) || null;
        if (!matchedByDesktopWin) {
          const wantedWords = wantedTitle.match(/[a-z0-9]{2,}/g) || [];
          if (wantedWords.length > 1) {
            matchedByDesktopWin = normalWins.find((w) => {
              const activeTitle = getActiveTitle(w);
              const activeWords = activeTitle.match(/[a-z0-9]{2,}/g) || [];
              if (activeWords.length <= 1) return false;
              return activeTitle.includes(wantedTitle) || wantedTitle.includes(activeTitle);
            }) || null;
          }
        }
      }
      const preferred =
        matchedByDesktopWin ||
        normalWins[0];
      if (preferred) {
        createOpts.windowId = preferred.id;
        reusedWindow = true;
        matchedVisibleWindow = Boolean(matchedByDesktopWin);
      }
    }
    const created = await chrome.tabs.create(createOpts);
    await focusBrowserWindow(created.windowId);
    const ready = typeof created?.id === 'number' ? await waitForTabReady(created.id, 1500) : { title: '', status: 'loading' };
    return {
      ok: true,
      tab_id: created.id,
      window_id: created.windowId,
      title: ready.title || created.title || '',
      url,
      same_tab: false,
      reused_window: reusedWindow,
      matched_visible_window: matchedVisibleWindow,
      load_status: ready.status,
    };
  }

  if (op === 'get_tab_info') {
    const tab = await resolveTab(params.tab_id);
    if (!tab || typeof tab.id !== 'number' || tab.incognito) {
      return { ok: false, error: 'No non-incognito active tab available.' };
    }
    return {
      ok: true,
      tab_id: tab.id,
      window_id: tab.windowId,
      title: tab.title || '',
      url: tab.url || '',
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

const BACKOFF_STATE_KEY = 'extBackoffState';
let backoffLoaded = false;
let quickReconnectTimer = null;

async function loadBackoffState() {
  if (backoffLoaded) return;
  backoffLoaded = true;
  try {
    const store = chrome.storage.session || chrome.storage.local;
    const saved = await store.get([BACKOFF_STATE_KEY]);
    const st = saved?.[BACKOFF_STATE_KEY];
    if (st && typeof st === 'object') {
      if (typeof st.failedAttempts === 'number' && st.failedAttempts >= 0) {
        failedAttempts = st.failedAttempts;
      }
      if (typeof st.nextRetryAtMs === 'number' && st.nextRetryAtMs > 0) {
        nextRetryAtMs = st.nextRetryAtMs;
      }
    }
  } catch {}
}

async function persistBackoffState() {
  try {
    const store = chrome.storage.session || chrome.storage.local;
    await store.set({ [BACKOFF_STATE_KEY]: { failedAttempts, nextRetryAtMs } });
  } catch {}
}

/**
 * Establish the authenticated loopback WebSocket to the Python bridge with backoff.
 * @param {{ force?: boolean }} [opts]
 */
async function connect(opts = {}) {
  const force = Boolean(opts.force);
  if (connecting || (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING))) {
    return;
  }
  // Claim the connection lock synchronously BEFORE any await so concurrent
  // boot/onInstalled/onStartup/alarm triggers never open duplicate WebSockets.
  connecting = true;
  if (quickReconnectTimer) {
    clearTimeout(quickReconnectTimer);
    quickReconnectTimer = null;
  }
  await loadBackoffState();
  if (!force && Date.now() < nextRetryAtMs) {
    connecting = false;
    return;
  }
  const { port, token } = await getConfig();
  if (!token || token.length < 16) {
    connecting = false;
    await chrome.storage.local.set({ connStatus: 'unpaired' });
    return;
  }
  let opened = false;
  try {
    const sock = new WebSocket(`ws://127.0.0.1:${port}/ws/browser-ext`);
    ws = sock;

    sock.addEventListener('open', async () => {
      if (ws !== sock) return;
      connecting = false;
      opened = true;
      helloAcked = false;
      failedAttempts = 0;
      nextRetryAtMs = 0;
      missedPongs = 0;
      void persistBackoffState();
      await ensureLogLoaded();
      const tabs = await chrome.tabs.query({}).catch(() => []);
      if (ws !== sock || sock.readyState !== WebSocket.OPEN) return;
      const tabCount = tabs.filter((t) => !t.incognito).length;
      const extVersion = getExtVersion();
      sendJson({
        type: 'hello',
        token,
        browser: detectBrowserBrand(),
        tab_count: tabCount,
        ext_version: extVersion,
        recent_logs: logBuffer.slice(-20),
      });
      void recordExtLog('info', 'ws_open', { port, tab_count: tabCount, ext_version: extVersion });
    });

    sock.addEventListener('message', async (event) => {
      if (ws !== sock) return;
      let msg;
      try {
        msg = JSON.parse(String(event.data));
      } catch (err) {
        void recordExtLog('warn', 'ws_invalid_json', { error: String(err?.message || err) });
        return;
      }
      if (msg.type === 'pong' || msg.type === 'hello_ack') {
        missedPongs = 0;
        if (msg.type === 'hello_ack' && msg.ok === false) {
          helloAcked = false;
          await chrome.storage.local.set({ connStatus: 'auth_failed', lastError: String(msg.error || 'auth_failed') });
          void recordExtLog('warn', 'ws_auth_failed', { error: String(msg.error || 'invalid_token') });
          sock.close();
        } else if (msg.type === 'hello_ack') {
          helloAcked = true;
          await chrome.storage.local.set({ connStatus: 'connected', lastConnectedAt: Date.now(), lastError: '' });
          void recordExtLog('info', 'ws_hello_ack', { bridge_version: String(msg.version || '') });
        }
        return;
      }
      if (msg.type === 'rpc' && msg.id) {
        const startedAt = Date.now();
        try {
          const result = await handleRpc(msg);
          sendJson({ type: 'rpc_result', id: msg.id, ...result });
          void recordExtLog(result?.ok === false ? 'warn' : 'debug', 'rpc_done', {
            op: String(msg.op || ''),
            ok: Boolean(result?.ok !== false),
            tab_id: result?.tab_id ?? null,
            window_id: result?.window_id ?? null,
            ms: Date.now() - startedAt,
            ...(result?.error ? { error: String(result.error) } : {}),
          });
        } catch (err) {
          const errMsg = err instanceof Error ? err.message : String(err);
          sendJson({
            type: 'rpc_result',
            id: msg.id,
            ok: false,
            error: errMsg,
          });
          void recordExtLog('error', 'rpc_error', {
            op: String(msg.op || ''),
            error: errMsg,
            ms: Date.now() - startedAt,
          });
        }
      }
    });

    sock.addEventListener('close', async (event) => {
      if (ws === sock) {
        ws = null;
        connecting = false;
        helloAcked = false;
      }
      if (!opened) {
        const delayMs = RECONNECT_BACKOFF_MS[Math.min(failedAttempts, RECONNECT_BACKOFF_MS.length - 1)];
        failedAttempts += 1;
        nextRetryAtMs = Date.now() + delayMs;
        void persistBackoffState();
        await chrome.storage.local.set({
          lastError: `Bridge offline (port ${port}); next retry in ${Math.round(delayMs / 1000)}s`,
        });
        void recordExtLog('debug', 'bridge_offline', {
          port,
          attempt: failedAttempts,
          retry_in_s: Math.round(delayMs / 1000),
          code: event?.code ?? null,
        });
      } else {
        void recordExtLog('info', 'ws_close', { port, code: event?.code ?? null });
      }
      const cur = await chrome.storage.local.get(['connStatus']);
      if (cur.connStatus !== 'auth_failed') {
        await chrome.storage.local.set({ connStatus: 'disconnected' });
        // If an established bridge connection dropped (e.g. clean restart), attempt one
        // quick reconnect instead of stalling 30s until the next alarm tick.
        if (opened && !quickReconnectTimer) {
          quickReconnectTimer = setTimeout(() => {
            quickReconnectTimer = null;
            void connect({ force: true });
          }, 2500);
        }
      }
    });

    sock.addEventListener('error', () => {
      // Leave `connecting` intact until `close` fires so no second socket races in.
    });
  } catch (err) {
    connecting = false;
    void recordExtLog('warn', 'ws_connect_throw', {
      port,
      error: err instanceof Error ? err.message : String(err),
    });
  }
}

chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create(ALARM_RECONNECT, { periodInMinutes: 0.5 });
  chrome.alarms.create(ALARM_PING, { periodInMinutes: 0.33 });
  void recordExtLog('info', 'ext_installed', { ext_version: getExtVersion(), browser: detectBrowserBrand() });
  void connect({ force: true });
});

chrome.runtime.onStartup.addListener(() => {
  void recordExtLog('info', 'ext_startup', { ext_version: getExtVersion(), browser: detectBrowserBrand() });
  void connect({ force: true });
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM_RECONNECT) {
    void connect();
  } else if (alarm.name === ALARM_PING && ws && ws.readyState === WebSocket.OPEN && helloAcked) {
    if (missedPongs >= 2) {
      void recordExtLog('warn', 'ws_ping_timeout', { missed_pongs: missedPongs });
      const stale = ws;
      ws = null;
      missedPongs = 0;
      try { stale.close(); } catch {}
      void connect({ force: true });
      return;
    }
    missedPongs += 1;
    sendJson({ type: 'ping', ts: Date.now() });
  }
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg?.type === 'reconnect') {
    failedAttempts = 0;
    nextRetryAtMs = 0;
    void persistBackoffState();
    if (quickReconnectTimer) {
      clearTimeout(quickReconnectTimer);
      quickReconnectTimer = null;
    }
    if (ws) {
      try {
        ws.close();
      } catch {}
      ws = null;
    }
    connecting = false;
    void connect({ force: true }).then(() => sendResponse({ ok: true }));
    return true;
  }
  if (msg?.type === 'get_logs') {
    void ensureLogLoaded().then((logs) =>
      sendResponse({ ok: true, ext_version: getExtVersion(), browser: detectBrowserBrand(), logs })
    );
    return true;
  }
  if (msg?.type === 'clear_logs') {
    logBuffer = [];
    logLoaded = true;
    void chrome.storage.local.set({ [LOG_STORAGE_KEY]: [] }).then(() => sendResponse({ ok: true }));
    return true;
  }
  return false;
});

void recordExtLog('debug', 'sw_boot', { ext_version: getExtVersion(), browser: detectBrowserBrand() });
void connect();
