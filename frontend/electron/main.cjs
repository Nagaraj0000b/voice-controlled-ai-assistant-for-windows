/**
 * Electron main process for the Gemini Live floating Pill desktop app.
 *
 * Architecture:
 * - Single-origin serving: spawns the local Python FastAPI/Win32 bridge hidden
 *   on 127.0.0.1:8765 (if not already running) and loads the built Pill UI from
 *   the same origin for zero CORS overhead and instant cold start.
 * - Frameless, transparent, always-on-top Pill window morphing cleanly between
 *   compact Pill (348×68 px with shadow margin) and expanded Command Sheet
 *   (436×600 px) while preserving edge anchoring (top-center or bottom-center).
 * - Disables renderer/background throttling so AudioWorklet mic/speaker streams
 *   never stall when the user works in other fullscreen/maximized apps.
 * - Native globalShortcut + System Tray + clean child process tree teardown.
 */

const { app, BrowserWindow, Tray, Menu, globalShortcut, ipcMain, screen, session, nativeImage } = require('electron');
const { spawn } = require('node:child_process');
const http = require('node:http');
const path = require('node:path');
const fs = require('node:fs');
const zlib = require('node:zlib');
const { z } = require('zod');

const net = require('node:net');
const crypto = require('node:crypto');

// Dedicated userData path & disable flaky Windows GPU shader disk-cache lock
app.setPath('userData', path.join(app.getPath('appData'), 'gemini-live-pill'));
app.commandLine.appendSwitch('disable-gpu-shader-disk-cache');
// Prevent Chromium from throttling AudioWorklets when the Pill loses focus
app.commandLine.appendSwitch('disable-background-timer-throttling');
app.commandLine.appendSwitch('disable-renderer-backgrounding');
app.commandLine.appendSwitch('autoplay-policy', 'no-user-gesture-required');

const MIN_BRIDGE_MAJOR = 1;
const MIN_BRIDGE_MINOR = 9;

/**
 * Return true when the running backend bridge reports a compatible 1.x version
 * (`>= 1.9.0`), preventing the dashboard from loading an older UI bundle.
 */
function isCompatibleBridgeVersion(version) {
  if (typeof version !== 'string') return false;
  const parts = version.trim().split('.').map((p) => Number.parseInt(p, 10));
  if (parts.length < 2 || parts.some((n) => Number.isNaN(n))) return false;
  return parts[0] === MIN_BRIDGE_MAJOR && parts[1] >= MIN_BRIDGE_MINOR;
}
const LAUNCH_CAPABILITY = crypto.randomBytes(32).toString('base64url');
let bridgePort = 8765;
let bridgeUrl = `http://127.0.0.1:${bridgePort}`;
const DEV_URL = 'http://localhost:5173';
const IS_DEV = process.env.NODE_ENV === 'development';
const START_HIDDEN = process.argv.includes('--start-hidden');
const FRONTEND_DIR = path.resolve(__dirname, '..');
const REPO_ROOT = path.resolve(__dirname, '..', '..');
const BACKEND_LOG_DIR = path.join(process.env.LOCALAPPDATA || app.getPath('appData'), 'GeminiLiveWindows', 'logs');
const BACKEND_LOG_PATH = path.join(BACKEND_LOG_DIR, 'backend.log');
const MAX_BACKEND_LOG_BYTES = 2 * 1024 * 1024;
const WATCHDOG_WINDOW_MS = 5 * 60 * 1000;
const WATCHDOG_MAX_RESTARTS = 5;
const WATCHDOG_BACKOFF_MS = [1000, 2000, 5000, 5000, 5000];

const PILL_SIZE = { width: 380, height: 84 };        // includes soft drop-shadow padding
const ALERT_SIZE = { width: 428, height: 128 };      // compact hands-free voice approval HUD
const EXPANDED_SIZE = { width: 484, height: 648 };   // full 5-tab Command Sheet with clean shadow margin
const DASHBOARD_SIZE = { width: 460, height: 620 };
const DASHBOARD_MARGIN = 8;

let mainWindow = null;
let dashboardWindow = null;
let latestPillState = null;
let tray = null;
let backendProc = null;
let backendRestartTimer = null;
let backendRestartTimestamps = [];
let manualBackendStop = false;
let isExpanded = false;
let isAlertMode = false;
let dockPosition = 'top'; // 'top' | 'bottom'
let userMoved = false;
let anchorX = null;
let anchorTopY = null;
let anchorBottomY = null;
let quitting = false;
let dragState = null;
let savePosTimer = null;

const WINDOW_POS_PATH = path.join(app.getPath('userData'), 'window-position.json');

/**
 * Load persisted window anchor if it is valid and intersects an active display.
 */
function loadSavedWindowPosition() {
  try {
    if (!fs.existsSync(WINDOW_POS_PATH)) return;
    const raw = JSON.parse(fs.readFileSync(WINDOW_POS_PATH, 'utf8'));
    if (!raw || typeof raw !== 'object') return;
    if (raw.dockPosition === 'bottom' || raw.dockPosition === 'top') {
      dockPosition = raw.dockPosition;
    }
    if (
      raw.userMoved === true &&
      Number.isFinite(raw.anchorX) &&
      Number.isFinite(raw.anchorTopY) &&
      Number.isFinite(raw.anchorBottomY)
    ) {
      const display = screen.getDisplayNearestPoint({
        x: Math.round(raw.anchorX),
        y: Math.round(raw.anchorTopY),
      });
      const wa = display?.workArea;
      const visibleOnScreen =
        wa &&
        raw.anchorX >= wa.x + 16 &&
        raw.anchorX <= wa.x + wa.width - 16 &&
        raw.anchorTopY >= wa.y - 24 &&
        raw.anchorTopY <= wa.y + wa.height - 24;
      if (visibleOnScreen) {
        userMoved = true;
        anchorX = Math.round(raw.anchorX);
        anchorTopY = Math.round(raw.anchorTopY);
        anchorBottomY = Math.round(raw.anchorBottomY);
      }
    }
  } catch {
    // Ignore malformed or missing position state
  }
}

/**
 * Persist current window anchor to userData JSON (best-effort atomic write).
 */
function saveWindowPositionNow() {
  if (savePosTimer) {
    clearTimeout(savePosTimer);
    savePosTimer = null;
  }
  try {
    fs.mkdirSync(path.dirname(WINDOW_POS_PATH), { recursive: true });
    const payload = {
      userMoved: Boolean(userMoved),
      anchorX,
      anchorTopY,
      anchorBottomY,
      dockPosition,
    };
    fs.writeFileSync(WINDOW_POS_PATH, JSON.stringify(payload), 'utf8');
  } catch {
    // Non-fatal
  }
}

function scheduleSaveWindowPosition() {
  if (savePosTimer) clearTimeout(savePosTimer);
  savePosTimer = setTimeout(saveWindowPositionNow, 250);
}

// Ensure only one floating Pill runs at a time
const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (app.isReady()) showDashboard();
  });
}

/**
 * Create a crisp 16×16 dark pill tray icon PNG in memory (no external asset needed).
 */
function buildTrayIcon() {
  const size = 16;
  const raw = Buffer.alloc((size * 4 + 1) * size);
  for (let y = 0; y < size; y++) {
    const rowStart = y * (size * 4 + 1);
    raw[rowStart] = 0; // PNG filter byte
    for (let x = 0; x < size; x++) {
      const px = rowStart + 1 + x * 4;
      const dx = x - 7.5;
      const dy = y - 7.5;
      const dist = Math.sqrt(dx * dx + dy * dy);
      if (dist <= 6.2 && dist >= 4.2) {
        // White outer ring
        raw[px] = 244; raw[px + 1] = 244; raw[px + 2] = 245; raw[px + 3] = 255;
      } else if (dist < 4.2) {
        // Matte obsidian inner dot
        raw[px] = 34; raw[px + 1] = 197; raw[px + 2] = 94; raw[px + 3] = 255;
      } else {
        raw[px] = 0; raw[px + 1] = 0; raw[px + 2] = 0; raw[px + 3] = 0;
      }
    }
  }

  function crc32(buf) {
    let c = 0xffffffff;
    for (let i = 0; i < buf.length; i++) {
      c ^= buf[i];
      for (let k = 0; k < 8; k++) c = (c >>> 1) ^ (0xedb88320 & -(c & 1));
    }
    return (c ^ 0xffffffff) >>> 0;
  }

  function chunk(type, data) {
    const len = Buffer.alloc(4);
    len.writeUInt32BE(data.length, 0);
    const typeBuf = Buffer.from(type, 'ascii');
    const crcBuf = Buffer.alloc(4);
    crcBuf.writeUInt32BE(crc32(Buffer.concat([typeBuf, data])), 0);
    return Buffer.concat([len, typeBuf, data, crcBuf]);
  }

  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(size, 0);
  ihdr.writeUInt32BE(size, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 6; // RGBA
  const sig = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]);
  const png = Buffer.concat([
    sig,
    chunk('IHDR', ihdr),
    chunk('IDAT', zlib.deflateSync(raw)),
    chunk('IEND', Buffer.alloc(0)),
  ]);
  return nativeImage.createFromBuffer(png);
}

function httpCheckJson(port, urlPath, method = 'GET') {
  return new Promise((resolve) => {
    const req = http.request(
      {
        hostname: '127.0.0.1',
        port,
        path: urlPath,
        method,
        timeout: 1000,
        headers: {
          'X-Pill-Capability': LAUNCH_CAPABILITY,
          Origin: `http://127.0.0.1:${port}`,
        },
      },
      (res) => {
        let body = '';
        res.on('data', (chunk) => { body += chunk; });
        res.on('end', () => {
          if (res.statusCode !== 200) return resolve(null);
          try { resolve(JSON.parse(body)); } catch { resolve({}); }
        });
      }
    );
    req.on('error', () => resolve(null));
    req.on('timeout', () => { req.destroy(); resolve(null); });
    req.end();
  });
}

function isPortFree(port) {
  return new Promise((resolve) => {
    const srv = net.createServer();
    srv.once('error', () => resolve(false));
    srv.once('listening', () => srv.close(() => resolve(true)));
    srv.listen(port, '127.0.0.1');
  });
}

async function resolvePortAndBridge() {
  // Reuse an already-running v0.2.0 bridge on 8765 if present
  const existing = await httpCheckJson(8765, '/api/health');
  if (existing && isCompatibleBridgeVersion(existing.version)) {
    bridgePort = 8765;
    bridgeUrl = `http://127.0.0.1:${bridgePort}`;
    return true;
  }
  // Pick 8765 if free, otherwise next free loopback port (avoids stale v0.1 collisions!)
  for (let p = 8765; p <= 8795; p++) {
    if (await isPortFree(p)) {
      bridgePort = p;
      bridgeUrl = `http://127.0.0.1:${bridgePort}`;
      return false;
    }
  }
  return false;
}

async function waitForBackend(timeoutMs = 15000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    const h = await httpCheckJson(bridgePort, '/api/health');
    if (h && isCompatibleBridgeVersion(h.version)) return true;
    await new Promise((r) => setTimeout(r, 150));
  }
  return false;
}

function openRotatingBackendLog() {
  try {
    fs.mkdirSync(BACKEND_LOG_DIR, { recursive: true });
    if (fs.existsSync(BACKEND_LOG_PATH) && fs.statSync(BACKEND_LOG_PATH).size > MAX_BACKEND_LOG_BYTES) {
      const prev = `${BACKEND_LOG_PATH}.1`;
      try { fs.unlinkSync(prev); } catch {}
      fs.renameSync(BACKEND_LOG_PATH, prev);
    }
    return fs.openSync(BACKEND_LOG_PATH, 'a');
  } catch {
    return 'ignore';
  }
}

function getAutostartEnabled() {
  try {
    const st = app.getLoginItemSettings({
      path: process.execPath,
      args: [FRONTEND_DIR, '--start-hidden'],
    });
    return Boolean(st.openAtLogin);
  } catch {
    return false;
  }
}

function setAutostartEnabled(enabled) {
  try {
    app.setLoginItemSettings({
      openAtLogin: Boolean(enabled),
      path: process.execPath,
      args: [FRONTEND_DIR, '--start-hidden'],
    });
    refreshTrayMenu();
    return getAutostartEnabled();
  } catch {
    return false;
  }
}

function installDesktopShortcuts() {
  const scriptPath = path.join(REPO_ROOT, 'scripts', 'install_shortcuts.ps1');
  if (!fs.existsSync(scriptPath)) {
    return Promise.resolve({ ok: false, message: 'install_shortcuts.ps1 not found.' });
  }
  return new Promise((resolve) => {
    const child = spawn(
      'powershell.exe',
      ['-NoLogo', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', scriptPath],
      { cwd: REPO_ROOT, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] }
    );
    let out = '';
    let err = '';
    child.stdout.on('data', (c) => { out += c.toString(); });
    child.stderr.on('data', (c) => { err += c.toString(); });
    child.on('close', (code) => {
      resolve({
        ok: code === 0,
        message: (code === 0 ? out.trim() : err.trim()) || (code === 0 ? 'Shortcuts installed.' : 'Shortcut install failed.'),
      });
    });
    child.on('error', (e) => resolve({ ok: false, message: String(e) }));
  });
}

function scheduleBackendRestart(exitCode) {
  if (quitting || manualBackendStop) return;
  const now = Date.now();
  backendRestartTimestamps = backendRestartTimestamps.filter((ts) => now - ts < WATCHDOG_WINDOW_MS);
  if (backendRestartTimestamps.length >= WATCHDOG_MAX_RESTARTS) {
    sendToRenderer('pill:backend-status', {
      status: 'crashed',
      detail: `Bridge exited (${exitCode}) and exceeded auto-restart limit. Click Restart Bridge in Tray.`,
    });
    return;
  }
  const attemptIdx = backendRestartTimestamps.length;
  const delayMs = WATCHDOG_BACKOFF_MS[Math.min(attemptIdx, WATCHDOG_BACKOFF_MS.length - 1)];
  backendRestartTimestamps.push(now);
  sendToRenderer('pill:backend-status', {
    status: 'restarting',
    attempt: attemptIdx + 1,
    delayMs,
    detail: `Bridge exited unexpectedly (${exitCode}). Restarting in ${Math.round(delayMs / 1000)}s…`,
  });
  if (backendRestartTimer) clearTimeout(backendRestartTimer);
  backendRestartTimer = setTimeout(async () => {
    backendRestartTimer = null;
    if (quitting || manualBackendStop) return;
    startBackendIfNeeded();
    const ok = await waitForBackend(12000);
    sendToRenderer('pill:backend-status', {
      status: ok ? 'running' : 'crashed',
      detail: ok ? 'Bridge recovered cleanly.' : 'Bridge failed to recover.',
    });
  }, delayMs);
}

function startBackendIfNeeded() {
  const backendDir = path.resolve(__dirname, '..', '..', 'backend');
  const pythonExe = path.join(backendDir, '.venv', 'Scripts', 'python.exe');
  if (!fs.existsSync(pythonExe)) {
    console.error('[Pill] Backend venv python not found:', pythonExe);
    return;
  }

  manualBackendStop = false;
  const logFd = openRotatingBackendLog();
  const proc = spawn(
    pythonExe,
    ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', String(bridgePort), '--log-level', 'warning'],
    {
      cwd: backendDir,
      windowsHide: true,
      stdio: ['ignore', 'ignore', logFd],
      env: {
        ...process.env,
        PILL_BRIDGE_CAPABILITY: LAUNCH_CAPABILITY,
        PILL_BRIDGE_PORT: String(bridgePort),
        PILL_DESKTOP_MODE: '1',
      },
    }
  );
  backendProc = proc;
  if (typeof logFd === 'number') {
    try { fs.closeSync(logFd); } catch {}
  }
  proc.on('exit', (code) => {
    if (backendProc === proc) {
      backendProc = null;
      scheduleBackendRestart(code ?? -1);
    }
  });
}

function stopBackend() {
  manualBackendStop = true;
  if (backendRestartTimer) {
    clearTimeout(backendRestartTimer);
    backendRestartTimer = null;
  }
  if (!backendProc || backendProc.killed) return;
  const pid = backendProc.pid;
  backendProc = null;
  if (pid && process.platform === 'win32') {
    spawn('taskkill', ['/PID', String(pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' });
  } else if (pid) {
    try { process.kill(pid, 'SIGTERM'); } catch {}
  }
}

async function restartBackendManually() {
  stopBackend();
  await new Promise((r) => setTimeout(r, 400));
  backendRestartTimestamps = [];
  startBackendIfNeeded();
  const ok = await waitForBackend(12000);
  sendToRenderer('pill:backend-status', {
    status: ok ? 'running' : 'crashed',
    detail: ok ? 'Bridge restarted.' : 'Bridge restart failed.',
  });
}

function computeTargetBounds() {
  const hasSavedAnchor = userMoved && anchorX !== null && anchorTopY !== null;
  const display = hasSavedAnchor
    ? screen.getDisplayNearestPoint({ x: Math.round(anchorX), y: Math.round(anchorTopY) })
    : screen.getPrimaryDisplay();
  const wa = display.workArea;
  const size = isExpanded ? EXPANDED_SIZE : isAlertMode ? ALERT_SIZE : PILL_SIZE;

  const centerX = userMoved && anchorX !== null ? anchorX : Math.round(wa.x + wa.width / 2);
  let x = Math.round(centerX - size.width / 2);
  x = Math.max(wa.x + 8, Math.min(wa.x + wa.width - size.width - 8, x));

  let y;
  if (dockPosition === 'bottom') {
    const bottomEdge = userMoved && anchorBottomY !== null ? anchorBottomY : wa.y + wa.height - 14;
    y = Math.round(bottomEdge - size.height);
  } else {
    const topEdge = userMoved && anchorTopY !== null ? anchorTopY : wa.y + 10;
    y = Math.round(topEdge);
  }
  y = Math.max(wa.y, Math.min(wa.y + wa.height - size.height, y));

  return { x, y, width: size.width, height: size.height };
}

function applyWindowSize() {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  const bounds = computeTargetBounds();
  mainWindow.setBounds(bounds, false);
}

function resetPillPosition() {
  userMoved = false;
  anchorX = null;
  anchorTopY = null;
  anchorBottomY = null;
  saveWindowPositionNow();
  applyWindowSize();
  if (mainWindow) mainWindow.show();
}

function sendToRenderer(channel, payload) {
  if (dashboardWindow && !dashboardWindow.isDestroyed()) {
    dashboardWindow.webContents.send(channel, payload);
  }
}

function windowVisibility() {
  return {
    dashboard: Boolean(dashboardWindow && !dashboardWindow.isDestroyed() && dashboardWindow.isVisible() && !dashboardWindow.isMinimized()),
    pill: Boolean(mainWindow && !mainWindow.isDestroyed() && mainWindow.isVisible()),
  };
}

function publishWindowVisibility() {
  sendToRenderer('windows:visibility', windowVisibility());
}

function createWindow() {
  const bounds = computeTargetBounds();

  mainWindow = new BrowserWindow({
    ...bounds,
    frame: false,
    transparent: true,
    backgroundColor: '#00000000',
    alwaysOnTop: true,
    resizable: false,
    maximizable: false,
    minimizable: false,
    fullscreenable: false,
    skipTaskbar: true,
    hasShadow: false,
    show: false,
    title: 'Gemini Live Pill',
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'),
      additionalArguments: ['--gemini-pill'],
      contextIsolation: true,
      nodeIntegration: false,
      backgroundThrottling: true,
      spellcheck: false,
    },
  });

  // Stay cleanly above maximized Chrome/VS Code/apps on Windows 11
  mainWindow.setAlwaysOnTop(true, 'screen-saver');
  mainWindow.setSkipTaskbar(true);
  mainWindow.on('show', publishWindowVisibility);
  mainWindow.on('hide', publishWindowVisibility);
  mainWindow.on('page-title-updated', (event) => event.preventDefault());

  // Exclude the floating Pill from screen capture & Computer Use screenshots (WDA_EXCLUDEFROMCAPTURE)
  // unless PILL_ALLOW_CAPTURE=1 is explicitly set for local UI screenshot verification.
  if (process.env.PILL_ALLOW_CAPTURE !== '1') {
    try {
      mainWindow.setContentProtection(true);
    } catch {}
  }

  // In-Pill Ctrl+D shortcut: cleanly toggles Voice <-> Typing mode without hijacking global browser/IDE Ctrl+D
  mainWindow.webContents.on('before-input-event', (event, input) => {
    if (
      input.type === 'keyDown' &&
      input.control &&
      !input.shift &&
      !input.alt &&
      !input.meta &&
      String(input.key || '').toLowerCase() === 'd'
    ) {
      event.preventDefault();
      sendToRenderer('pill:hotkey', 'toggle_voice_text');
    }
  });

  // Exact-origin audio-only permission grant (clipboard handled on demand, no prefix matching!)
  const allowedOrigin = new URL(IS_DEV ? DEV_URL : bridgeUrl).origin;
  session.defaultSession.setPermissionRequestHandler((wc, permission, callback, details) => {
    try {
      const reqOrigin = new URL(details.requestingUrl || wc.getURL() || '').origin;
      const isAudioOnly =
        permission === 'media' &&
        (!Array.isArray(details.mediaTypes) || details.mediaTypes.every((t) => t === 'audio'));
      if (wc === dashboardWindow?.webContents && reqOrigin === allowedOrigin && (isAudioOnly || permission === 'clipboard-sanitized-write')) {
        return callback(true);
      }
    } catch {}
    return callback(false);
  });

  // Inject launch capability header strictly for exact local bridge origin (never in URLs!)
  session.defaultSession.webRequest.onBeforeSendHeaders(
    { urls: [`http://127.0.0.1:${bridgePort}/*`, `ws://127.0.0.1:${bridgePort}/*`] },
    (details, callback) => {
      details.requestHeaders['X-Pill-Capability'] = LAUNCH_CAPABILITY;
      callback({ requestHeaders: details.requestHeaders });
    }
  );

  // Disable external navigation and popups.
  mainWindow.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  mainWindow.webContents.on('will-navigate', (event, navUrl) => {
    try {
      if (new URL(navUrl).origin !== allowedOrigin) event.preventDefault();
    } catch {
      event.preventDefault();
    }
  });

  // Remember user-dragged position for anchored expansion/collapse and restarts
  let moveTimer = null;
  mainWindow.on('move', () => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    if (moveTimer) clearTimeout(moveTimer);
    moveTimer = setTimeout(() => {
      if (!mainWindow || mainWindow.isDestroyed()) return;
      const b = mainWindow.getBounds();
      userMoved = true;
      anchorX = Math.round(b.x + b.width / 2);
      anchorTopY = b.y;
      anchorBottomY = b.y + b.height;
      scheduleSaveWindowPosition();
    }, 120);
  });

  mainWindow.once('ready-to-show', () => {
    if (!START_HIDDEN) {
      mainWindow.show();
    }
  });

  mainWindow.on('close', (e) => {
    if (!quitting) {
      e.preventDefault();
      mainWindow.hide();
    }
  });

  const targetUrl = IS_DEV ? DEV_URL : bridgeUrl;
  mainWindow.loadURL(targetUrl);
}

// The dashboard is a native, independently focusable window and owns the live session.
// Its renderer stays resident when minimized, keeping audio and the bridge alive.
function createDashboardWindow() {
  const child = new BrowserWindow({
    ...DASHBOARD_SIZE,
    frame: false, show: false, skipTaskbar: false,
    movable: false, resizable: false, maximizable: false, fullscreenable: false,
    backgroundColor: '#182126', title: 'Gemini Live Dashboard',
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'),
      additionalArguments: ['--gemini-dashboard'],
      contextIsolation: true, nodeIntegration: false, sandbox: true,
      backgroundThrottling: false, spellcheck: false,
    },
  });
  dashboardWindow = child;
  child.on('page-title-updated', (event) => event.preventDefault());
  if (process.env.PILL_ALLOW_CAPTURE !== '1') {
    try { child.setContentProtection(true); } catch {}
  }
  const origin = new URL(IS_DEV ? DEV_URL : bridgeUrl).origin;
  child.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  child.webContents.on('will-navigate', (event, url) => {
    try { if (new URL(url).origin !== origin) event.preventDefault(); }
    catch { event.preventDefault(); }
  });
  child.on('blur', () => sendToRenderer('dashboard:blur'));
  child.on('show', publishWindowVisibility);
  child.on('hide', publishWindowVisibility);
  child.on('restore', publishWindowVisibility);
  child.on('minimize', minimizeDashboard);
  child.on('close', (event) => {
    if (!quitting) { event.preventDefault(); minimizeDashboard(); }
  });
  child.on('closed', () => { dashboardWindow = null; });
  positionDashboard();
  child.loadURL(`${IS_DEV ? DEV_URL : bridgeUrl}/#dashboard`);
  return child;
}

function positionDashboard() {
  if (!dashboardWindow || dashboardWindow.isDestroyed()) return;
  const anchor = tray?.getBounds();
  const point = anchor && (anchor.width || anchor.height)
    ? { x: anchor.x, y: anchor.y }
    : screen.getPrimaryDisplay().bounds;
  const work = screen.getDisplayNearestPoint(point).workArea;
  const width = Math.min(DASHBOARD_SIZE.width, work.width);
  const height = Math.min(DASHBOARD_SIZE.height, work.height);
  const x = Math.max(work.x, work.x + work.width - width - DASHBOARD_MARGIN);
  const y = Math.max(work.y, work.y + work.height - height - DASHBOARD_MARGIN);
  dashboardWindow.setBounds({ x, y, width, height });
}

function minimizeDashboard() {
  if (!dashboardWindow || dashboardWindow.isDestroyed()) return;
  dashboardWindow.hide();
  sendToRenderer('dashboard:blur');
}

function toggleDashboard() {
  if (dashboardWindow?.isVisible() && !dashboardWindow.isMinimized()) minimizeDashboard();
  else showDashboard();
}

function showDashboard() {
  if (!dashboardWindow || dashboardWindow.isDestroyed()) createDashboardWindow();
  positionDashboard();
  if (dashboardWindow.isMinimized()) dashboardWindow.restore();
  dashboardWindow.show();
  dashboardWindow.focus();
}

function refreshTrayMenu() {
  if (!tray) return;
  const menu = Menu.buildFromTemplate([
    { label: 'Open Dashboard  (Ctrl+Shift+L)', click: showDashboard },
    { label: 'Show / Hide Pill', click: () => toggleVisibility() },
    { label: 'Reset Position', click: () => resetPillPosition() },
    { type: 'separator' },
    {
      label: 'Start with Windows (Tray)',
      type: 'checkbox',
      checked: getAutostartEnabled(),
      click: (item) => setAutostartEnabled(item.checked),
    },
    { label: 'Install Start Menu & Desktop Shortcuts', click: () => { void installDesktopShortcuts(); } },
    { label: 'Restart Local Bridge', click: () => { void restartBackendManually(); } },
    { type: 'separator' },
    { label: 'Emergency Stop  (Ctrl+Alt+Bksp)', click: () => triggerEmergencyStop() },
    { type: 'separator' },
    { label: 'Quit', click: () => { quitting = true; app.quit(); } },
  ]);
  tray.setContextMenu(menu);
}

function createTray() {
  tray = new Tray(buildTrayIcon());
  tray.setToolTip('Gemini Live — Windows Control Pill');
  refreshTrayMenu();
  tray.on('click', () => toggleDashboard());
}

function toggleVisibility() {
  if (!mainWindow) return;
  if (mainWindow.isVisible()) {
    mainWindow.hide();
  } else {
    mainWindow.show();
    mainWindow.focus();
  }
}

function triggerEmergencyStop() {
  void httpCheckJson(bridgePort, '/api/emergency-stop', 'POST');
  sendToRenderer('pill:hotkey', 'emergency_stop');
}

function registerGlobalHotkeys() {
  // Exclusive hotkey ownership: Electron owns Mic + Panel; Python bridge exclusively owns Emergency Stop!
  const micOk = globalShortcut.register('CommandOrControl+Shift+Space', () => {
    sendToRenderer('pill:hotkey', 'toggle_mic');
  });
  const panelOk = globalShortcut.register('CommandOrControl+Shift+L', toggleDashboard);
  if (!micOk || !panelOk) {
    console.warn('[Pill] Global hotkey registration partial:', { micOk, panelOk });
  }
}

function isTrustedIpcSender(event, owner = dashboardWindow) {
  try {
    const allowedOrigin = new URL(IS_DEV ? DEV_URL : bridgeUrl).origin;
    const senderUrl = event.senderFrame?.url || event.sender?.getURL() || '';
    return event.sender === owner?.webContents && event.senderFrame === owner.webContents.mainFrame && new URL(senderUrl).origin === allowedOrigin;
  } catch {
    return false;
  }
}

let voiceApproval = null;

function cancelVoiceApproval(id) {
  if (!voiceApproval || (id && voiceApproval.id !== id)) return;
  const current = voiceApproval;
  voiceApproval = null;
  current.child.kill();
  current.finish('unavailable');
}

function listenForApproval(id, prompt, listen) {
  cancelVoiceApproval();
  return new Promise((resolve) => {
    const script = fs.readFileSync(path.join(__dirname, 'voice-approval-phrases.ps1'), 'utf8') + '\n' +
      fs.readFileSync(path.join(__dirname, 'voice-approval.ps1'), 'utf8');
    const encoded = Buffer.from(script, 'utf16le').toString('base64');
    const child = spawn('powershell.exe', [
      '-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded,
    ], { windowsHide: true, stdio: ['pipe', 'pipe', 'ignore'] });
    let output = '';
    let done = false;
    const finish = (value) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      if (voiceApproval?.child === child) voiceApproval = null;
      resolve({ id, decision: value });
    };
    const timer = setTimeout(() => { child.kill(); finish('unavailable'); }, 28000);
    voiceApproval = { id, child, finish };
    child.stdout.on('data', (chunk) => { if (output.length < 200) output += chunk.toString(); });
    child.on('error', () => finish('unavailable'));
    child.on('close', (code) => {
      const decision = output.trim();
      finish(code === 0 && (decision === 'approve' || decision === 'deny') ? decision : 'unavailable');
    });
    child.stdin.on('error', () => finish('unavailable'));
    child.stdin.end(JSON.stringify({ prompt, listen, seconds: 22 }));
  });
}

function registerIpc() {
  ipcMain.handle('windows:get-visibility', (event) => {
    return isTrustedIpcSender(event) ? windowVisibility() : { dashboard: false, pill: false };
  });
  // Only the dashboard can publish session status. The compact pill can send a
  // small, validated set of user actions; it never receives credentials or owns audio.
  const pillStateSchema = z.object({
    connectionState: z.enum(['idle', 'connecting', 'live', 'resuming', 'error']),
    interactionStatus: z.string().max(200), activeToolVerb: z.string().max(500).nullable(),
    computerUseActive: z.boolean(),
    preemptState: z.object({ preempted: z.boolean(), trigger: z.enum(['physical_mouse', 'physical_keyboard']).nullable(), requiresExplicitResume: z.boolean() }),
    bridgeConnected: z.boolean(), hasApiKey: z.boolean(), micMuted: z.boolean(),
    triggerMode: z.enum(['vad', 'ptt']), pttActive: z.boolean(),
    dockPosition: z.enum(['top', 'bottom']),
    ttfaMs: z.number().nullable(), lastToolMs: z.number().nullable(),
    screenStreamActive: z.boolean(), emergencyStopped: z.boolean(),
    approval: z.object({ callId: z.string().max(200), toolName: z.string().max(500),
      args: z.object({ reason: z.string().max(500).optional() }), risk: z.enum(['safe', 'destructive']),
      createdAt: z.number(), kind: z.enum(['tool', 'budget', 'preempt']).optional(),
      approveHint: z.string().max(100).optional(), denyHint: z.string().max(100).optional(),
    }).nullable(),
    voiceStatus: z.object({ state: z.enum(['speaking_prompt', 'listening', 'hearing', 'checking', 'retry', 'approved', 'denied', 'muted', 'fallback']), message: z.string().max(500).optional() }).nullable(),
  });
  const meterSchema = z.object({ mic: z.number().min(0).max(1), speaker: z.number().min(0).max(1), speaking: z.boolean() });
  const actionSchema = z.discriminatedUnion('type', [
    ...['start-stop', 'mute', 'ptt-down', 'ptt-up', 'vision', 'cancel', 'resume', 'rearm'].map(type => z.object({ type: z.literal(type) })),
    z.object({ type: z.literal('deny'), callId: z.string().max(200) }),
  ]);
  ipcMain.on('pill:publish', (event, payload) => {
    if (!isTrustedIpcSender(event)) return;
    const result = pillStateSchema.safeParse(payload);
    if (!result.success) return;
    latestPillState = result.data;
    mainWindow?.webContents.send('pill:snapshot', result.data);
  });
  ipcMain.on('pill:meter', (event, payload) => {
    if (!isTrustedIpcSender(event)) return;
    const result = meterSchema.safeParse(payload);
    if (result.success && mainWindow?.isVisible()) mainWindow.webContents.send('pill:meter', result.data);
  });
  ipcMain.on('pill:request', (event) => {
    if (isTrustedIpcSender(event, mainWindow) && latestPillState) event.sender.send('pill:snapshot', latestPillState);
  });
  ipcMain.on('pill:action', (event, payload) => {
    if (!isTrustedIpcSender(event, mainWindow)) return;
    const result = actionSchema.safeParse(payload);
    if (result.success) sendToRenderer('pill:action', result.data);
  });
  ipcMain.handle('dashboard:minimize', (event) => {
    if (isTrustedIpcSender(event)) minimizeDashboard();
  });
  ipcMain.handle('dashboard:open', (event) => {
    if (isTrustedIpcSender(event, mainWindow)) showDashboard();
  });
  ipcMain.handle('pill:voice-approval', (event, id, prompt, listen) => {
    if (!isTrustedIpcSender(event) || typeof id !== 'string' || id.length > 100 ||
        typeof prompt !== 'string' || prompt.length > 500) return { id, decision: 'unavailable' };
    return listenForApproval(id, prompt, Boolean(listen));
  });
  ipcMain.handle('pill:cancel-voice-approval', (event, id) => {
    if (isTrustedIpcSender(event) && typeof id === 'string') cancelVoiceApproval(id);
  });
  ipcMain.handle('pill:set-expanded', (event, expanded) => {
    if (!isTrustedIpcSender(event)) return { expanded: isExpanded };
    isExpanded = Boolean(expanded);
    applyWindowSize();
    return { expanded: isExpanded };
  });

  ipcMain.handle('pill:set-alert-mode', (event, alert) => {
    if (!isTrustedIpcSender(event)) return { alert: isAlertMode };
    isAlertMode = Boolean(alert);
    if (!isExpanded) applyWindowSize();
    return { alert: isAlertMode };
  });

  ipcMain.handle('pill:set-dock', (event, pos) => {
    if (!isTrustedIpcSender(event)) return { dock: dockPosition };
    const nextDock = pos === 'bottom' ? 'bottom' : 'top';
    // Only reset saved user position on an explicit dock-edge change (not initial mount sync).
    if (nextDock !== dockPosition) {
      dockPosition = nextDock;
      userMoved = false;
      anchorX = null;
      anchorTopY = null;
      anchorBottomY = null;
      saveWindowPositionNow();
      applyWindowSize();
    }
    return { dock: dockPosition };
  });

  ipcMain.handle('pill:drag-start', (event) => {
    if (!isTrustedIpcSender(event, mainWindow) || !mainWindow || mainWindow.isDestroyed()) return;
    const cursor = screen.getCursorScreenPoint();
    const bounds = mainWindow.getBounds();
    dragState = {
      startCursorX: cursor.x,
      startCursorY: cursor.y,
      startWinX: bounds.x,
      startWinY: bounds.y,
      width: bounds.width,
      height: bounds.height,
    };
  });

  ipcMain.handle('pill:drag-move', (event) => {
    if (!isTrustedIpcSender(event, mainWindow) || !dragState || !mainWindow || mainWindow.isDestroyed()) return;
    const cursor = screen.getCursorScreenPoint();
    const nx = Math.round(dragState.startWinX + (cursor.x - dragState.startCursorX));
    const ny = Math.round(dragState.startWinY + (cursor.y - dragState.startCursorY));
    mainWindow.setPosition(nx, ny, false);
    userMoved = true;
    anchorX = Math.round(nx + dragState.width / 2);
    anchorTopY = ny;
    anchorBottomY = ny + dragState.height;
  });

  ipcMain.handle('pill:drag-end', (event) => {
    if (!isTrustedIpcSender(event, mainWindow)) return;
    dragState = null;
    saveWindowPositionNow();
  });

  ipcMain.handle('pill:move-by', (event, dx, dy) => {
    if (!isTrustedIpcSender(event, mainWindow) || !mainWindow || mainWindow.isDestroyed()) return;
    const b = mainWindow.getBounds();
    const nx = Math.round(b.x + Number(dx || 0));
    const ny = Math.round(b.y + Number(dy || 0));
    mainWindow.setPosition(nx, ny, false);
    userMoved = true;
    anchorX = Math.round(nx + b.width / 2);
    anchorTopY = ny;
    anchorBottomY = ny + b.height;
    scheduleSaveWindowPosition();
  });

  ipcMain.handle('pill:hide', (event) => {
    if (!isTrustedIpcSender(event, mainWindow)) return;
    mainWindow?.hide();
  });

  ipcMain.handle('pill:quit', (event) => {
    if (!isTrustedIpcSender(event)) return;
    quitting = true;
    app.quit();
  });

  ipcMain.handle('pill:reset-position', (event) => {
    if (!isTrustedIpcSender(event)) return;
    resetPillPosition();
  });

  ipcMain.handle('pill:get-autostart', (event) => {
    if (!isTrustedIpcSender(event)) return { enabled: false };
    return { enabled: getAutostartEnabled() };
  });

  ipcMain.handle('pill:set-autostart', (event, enabled) => {
    if (!isTrustedIpcSender(event)) return { enabled: false };
    return { enabled: setAutostartEnabled(Boolean(enabled)) };
  });

  ipcMain.handle('pill:install-shortcuts', (event) => {
    if (!isTrustedIpcSender(event)) return { ok: false, message: 'Untrusted origin.' };
    return installDesktopShortcuts();
  });
}

app.whenReady().then(async () => {
  loadSavedWindowPosition();
  const alreadyUp = await resolvePortAndBridge();
  if (!alreadyUp) {
    startBackendIfNeeded();
    await waitForBackend(15000);
  }
  registerIpc();
  createWindow();
  createTray();
  createDashboardWindow();
  screen.on('display-metrics-changed', positionDashboard);
  screen.on('display-removed', positionDashboard);
  screen.on('display-added', positionDashboard);
  registerGlobalHotkeys();
});

app.on('will-quit', () => {
  cancelVoiceApproval();
  globalShortcut.unregisterAll();
  stopBackend();
});

app.on('window-all-closed', () => {
  if (quitting) {
    stopBackend();
    app.quit();
  }
});
