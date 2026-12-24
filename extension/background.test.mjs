import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const BACKGROUND_JS = fs.readFileSync(path.join(__dirname, 'background.js'), 'utf8');

function createHarness({ initialLocal = {}, initialSession = {}, windows = [], tabs = [] } = {}) {
  const localStore = { ...initialLocal };
  const sessionStore = { ...initialSession };
  const sockets = [];
  const createdTabs = [];
  const createdWindows = [];
  const listeners = {
    onInstalled: [],
    onStartup: [],
    onAlarm: [],
    onMessage: [],
    onTabUpdated: [],
  };

  class FakeWebSocket {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSING = 2;
    static CLOSED = 3;

    constructor(url) {
      this.url = url;
      this.readyState = FakeWebSocket.CONNECTING;
      this.sent = [];
      this._handlers = { open: [], message: [], close: [], error: [] };
      sockets.push(this);
    }

    addEventListener(type, fn) {
      if (this._handlers[type]) this._handlers[type].push(fn);
    }

    send(raw) {
      this.sent.push(JSON.parse(raw));
    }

    close(code = 1000) {
      if (this.readyState === FakeWebSocket.CLOSED) return;
      this.readyState = FakeWebSocket.CLOSED;
      for (const fn of this._handlers.close) fn({ code });
    }

    emitOpen() {
      this.readyState = FakeWebSocket.OPEN;
      for (const fn of this._handlers.open) fn({});
    }

    emitMessage(obj) {
      for (const fn of this._handlers.message) fn({ data: JSON.stringify(obj) });
    }

    emitErrorAndClose(code = 1006) {
      this.readyState = FakeWebSocket.CLOSED;
      for (const fn of this._handlers.error) fn({});
      for (const fn of this._handlers.close) fn({ code });
    }
  }

  const makeStorage = (backing) => ({
    async get(keys) {
      if (!keys) return { ...backing };
      const list = Array.isArray(keys) ? keys : [keys];
      const out = {};
      for (const k of list) {
        if (k in backing) out[k] = backing[k];
      }
      return out;
    },
    async set(obj) {
      Object.assign(backing, obj);
    },
  });

  const chromeMock = {
    runtime: {
      getManifest: () => ({ version: '1.1.1' }),
      onInstalled: { addListener: (fn) => listeners.onInstalled.push(fn) },
      onStartup: { addListener: (fn) => listeners.onStartup.push(fn) },
      onMessage: { addListener: (fn) => listeners.onMessage.push(fn) },
    },
    storage: {
      local: makeStorage(localStore),
      session: makeStorage(sessionStore),
    },
    alarms: {
      create: () => {},
      onAlarm: { addListener: (fn) => listeners.onAlarm.push(fn) },
    },
    windows: {
      async getAll() {
        return windows;
      },
      async get(id) {
        return windows.find((w) => w.id === id) || { id, state: 'normal' };
      },
      async update(id, opts) {
        return { id, ...opts };
      },
      async create(opts) {
        const win = { id: 9000 + createdWindows.length, tabs: [{ id: 8000 + createdWindows.length, title: '', url: opts.url }] };
        createdWindows.push(opts);
        return win;
      },
    },
    tabs: {
      async query() {
        return tabs;
      },
      async get(id) {
        const found = createdTabs.find((t) => t.id === id) || tabs.find((t) => t.id === id);
        return found || { id, title: 'YouTube', status: 'complete' };
      },
      async create(opts) {
        const tab = { id: 7000 + createdTabs.length, windowId: opts.windowId, url: opts.url, title: 'YouTube', status: 'complete' };
        createdTabs.push(tab);
        return tab;
      },
      async update(id, opts) {
        return { id, windowId: 100, ...opts };
      },
      onUpdated: {
        addListener: (fn) => listeners.onTabUpdated.push(fn),
        removeListener: (fn) => {
          const i = listeners.onTabUpdated.indexOf(fn);
          if (i >= 0) listeners.onTabUpdated.splice(i, 1);
        },
      },
    },
  };

  const sandbox = {
    chrome: chromeMock,
    WebSocket: FakeWebSocket,
    navigator: { userAgent: 'Mozilla/5.0 Chrome/130.0.0.0' },
    URL,
    Date,
    Math,
    JSON,
    Promise,
    String,
    Number,
    Boolean,
    Array,
    Object,
    RegExp,
    Error,
    setTimeout,
    clearTimeout,
    console,
  };
  vm.createContext(sandbox);
  vm.runInContext(BACKGROUND_JS, sandbox, { filename: 'background.js' });

  return { sandbox, sockets, localStore, sessionStore, createdTabs, createdWindows, listeners };
}

const flush = () => new Promise((r) => setTimeout(r, 20));

test('connect() is single-flight and never opens duplicate WebSockets concurrently', async () => {
  const h = createHarness({
    initialLocal: { bridgePort: 8765, pairingToken: 'a'.repeat(32) },
  });
  // Top-level boot already invoked connect(); trigger onInstalled + onStartup concurrently.
  for (const fn of h.listeners.onInstalled) fn();
  for (const fn of h.listeners.onStartup) fn();
  await flush();

  assert.equal(h.sockets.length, 1, 'Expected exactly 1 WebSocket across concurrent connect triggers');
});

test('ALARM_PING never sends ping before hello_ack succeeds (prevents Expected hello auth_failed)', async () => {
  const h = createHarness({
    initialLocal: { bridgePort: 8765, pairingToken: 'b'.repeat(32) },
  });
  await flush();
  assert.equal(h.sockets.length, 1);
  const sock = h.sockets[0];

  // Open socket: hello is queued asynchronously after storage/tabs queries.
  sock.emitOpen();
  // Fire ping alarm immediately BEFORE hello_ack arrives.
  for (const fn of h.listeners.onAlarm) fn({ name: 'pill_ext_ping' });
  await flush();

  assert.equal(sock.sent.length, 1);
  assert.equal(sock.sent[0].type, 'hello');
  assert.notEqual(h.localStore.connStatus, 'connected', 'Must not mark connected before hello_ack');

  // Now bridge replies hello_ack ok:true -> status becomes connected and ping is allowed.
  sock.emitMessage({ type: 'hello_ack', ok: true, version: '1.12.0' });
  await flush();
  assert.equal(h.localStore.connStatus, 'connected');

  for (const fn of h.listeners.onAlarm) fn({ name: 'pill_ext_ping' });
  const pings = sock.sent.filter((m) => m.type === 'ping');
  assert.equal(pings.length, 1);
});

test('navigate_tab opens new tab in visible window matching preferred_window_title instead of hidden window', async () => {
  const h = createHarness({
    initialLocal: { bridgePort: 8765, pairingToken: 'c'.repeat(32) },
    windows: [
      {
        id: 1859136974,
        incognito: false,
        focused: false,
        state: 'maximized',
        tabs: [{ id: 1, active: true, title: 'Old Hidden Desktop Tab' }],
      },
      {
        id: 1859137035,
        incognito: false,
        focused: false,
        state: 'maximized',
        tabs: [{ id: 2, active: true, title: 'YouTube Music' }],
      },
    ],
  });
  await flush();
  const sock = h.sockets[0];
  sock.emitOpen();
  await flush();
  sock.emitMessage({ type: 'hello_ack', ok: true, version: '1.12.0' });
  await flush();

  sock.emitMessage({
    type: 'rpc',
    id: 'rpc_nav_1',
    op: 'navigate_tab',
    params: {
      url: 'https://www.youtube.com/',
      same_tab: false,
      preferred_window_title: 'YouTube Music - Google Chrome',
    },
  });
  await flush();

  assert.equal(h.createdWindows.length, 0, 'Must open a new tab in existing visible window, not a new window');
  assert.equal(h.createdTabs.length, 1);
  assert.equal(h.createdTabs[0].windowId, 1859137035, 'Must target the visible desktop window, not the hidden window');

  const rpcReply = sock.sent.find((m) => m.type === 'rpc_result' && m.id === 'rpc_nav_1');
  assert.ok(rpcReply);
  assert.equal(rpcReply.ok, true);
  assert.equal(rpcReply.window_id, 1859137035);
  assert.equal(rpcReply.reused_window, true);
  assert.equal(rpcReply.matched_visible_window, true);
});

test('failed connection persists backoff state and honors backoff on subsequent alarm ticks', async () => {
  const h = createHarness({
    initialLocal: { bridgePort: 8765, pairingToken: 'd'.repeat(32) },
  });
  await flush();
  assert.equal(h.sockets.length, 1);

  h.sockets[0].emitErrorAndClose(1006);
  await flush();

  assert.equal(h.sessionStore.extBackoffState.failedAttempts, 1);
  assert.ok(h.sessionStore.extBackoffState.nextRetryAtMs > Date.now());

  // Reconnect alarm while inside backoff window must NOT open a second failing socket.
  for (const fn of h.listeners.onAlarm) fn({ name: 'pill_ext_reconnect' });
  await flush();
  assert.equal(h.sockets.length, 1);
});

test('navigate_tab prefers focused/lastFocused window when two windows share the same active tab title', async () => {
  const h = createHarness({
    initialLocal: { bridgePort: 8765, pairingToken: 'e'.repeat(32) },
    windows: [
      {
        id: 1859137846,
        incognito: false,
        focused: false,
        state: 'normal',
        tabs: [{ id: 10, active: true, title: 'YouTube' }],
      },
      {
        id: 1859137989,
        incognito: false,
        focused: true,
        state: 'maximized',
        tabs: [{ id: 20, active: true, title: '(1) YouTube' }],
      },
    ],
  });
  await flush();
  const sock = h.sockets[0];
  sock.emitOpen();
  await flush();
  sock.emitMessage({ type: 'hello_ack', ok: true, version: '1.14.2' });
  await flush();

  sock.emitMessage({
    type: 'rpc',
    id: 'rpc_nav_dup_title',
    op: 'navigate_tab',
    params: {
      url: 'https://music.youtube.com/',
      same_tab: false,
      preferred_window_title: '(1) YouTube - Google Chrome',
    },
  });
  await flush();

  assert.equal(h.createdTabs.length, 1);
  assert.equal(
    h.createdTabs[0].windowId,
    1859137989,
    'Must open YouTube Music in the focused foreground Chrome window, not the older background YouTube window'
  );
  const rpcReply = sock.sent.find((m) => m.type === 'rpc_result' && m.id === 'rpc_nav_dup_title');
  assert.equal(rpcReply?.ok, true);
  assert.equal(rpcReply?.window_id, 1859137989);
  assert.equal(rpcReply?.matched_visible_window, true);
});

test('navigate_tab never confuses single-word YouTube with YouTube Music when matching preferred_window_title', async () => {
  const h = createHarness({
    initialLocal: { bridgePort: 8765, pairingToken: 'f'.repeat(32) },
    windows: [
      {
        id: 101,
        incognito: false,
        focused: false,
        state: 'normal',
        tabs: [{ id: 1, active: true, title: 'YouTube Music' }],
      },
    ],
  });
  await flush();
  const sock = h.sockets[0];
  sock.emitOpen();
  await flush();
  sock.emitMessage({ type: 'hello_ack', ok: true, version: '1.14.2' });
  await flush();

  sock.emitMessage({
    type: 'rpc',
    id: 'rpc_nav_sibling',
    op: 'navigate_tab',
    params: {
      url: 'https://music.youtube.com/',
      same_tab: false,
      preferred_window_title: '(1) YouTube - Google Chrome',
    },
  });
  await flush();

  const rpcReply = sock.sent.find((m) => m.type === 'rpc_result' && m.id === 'rpc_nav_sibling');
  assert.equal(rpcReply?.ok, true);
  assert.equal(rpcReply?.matched_visible_window, false);
});
