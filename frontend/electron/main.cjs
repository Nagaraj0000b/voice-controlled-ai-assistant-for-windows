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

const { app, BrowserWindow, Tray, Menu, globalShortcut, ipcMain, screen, session, nativeImage, clipboard } = require('electron');
const { spawn, execFile } = require('node:child_process');
const http = require('node:http');
const path = require('node:path');
const fs = require('node:fs');
const zlib = require('node:zlib');
const { z } = require('zod');

const net = require('node:net');
const crypto = require('node:crypto');

let liquidGlass = null;
try {
  liquidGlass = require('@hicccc77/electron-liquid-glass');
} catch {
  liquidGlass = null;
}

// Dedicated userData path & disable flaky Windows GPU shader disk-cache lock
app.setPath('userData', path.join(app.getPath('appData'), 'gemini-live-pill'));
app.commandLine.appendSwitch('disable-gpu-shader-disk-cache');
// Prevent Chromium from hijacking Windows SMTC / hardware media keys (play/pause/next/prev)
app.commandLine.appendSwitch('disable-features', 'HardwareMediaKeyHandling');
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
const LAST_CRASH_PATH = path.join(BACKEND_LOG_DIR, 'last_crash.md');
const MAX_BACKEND_LOG_BYTES = 2 * 1024 * 1024;
const MAX_ELECTRON_EVENTS = 100;
const electronEvents = [];

/**
 * Scrub credentials, tokens, JWTs, capability secrets, and URL query strings from Electron logs.
 * @param {string} raw Raw diagnostic string.
 * @param {number} [maxLen=360] Maximum output length.
 * @returns {string} Sanitized string safe for clipboard export or crash snapshots.
 */
function scrubElectronText(raw, maxLen = 360) {
  let text = String(raw ?? '');
  if (LAUNCH_CAPABILITY) {
    text = text.split(LAUNCH_CAPABILITY).join('[REDACTED_CAPABILITY]');
  }
  text = text
    .replace(/AIza[0-9A-Za-z\-_]{16,}/g, '[REDACTED_KEY]')
    .replace(/\bsk-[A-Za-z0-9\-_]{16,}/g, '[REDACTED_KEY]')
    .replace(/\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}/g, '[REDACTED_TOKEN]')
    .replace(/\bxox[baprs]-[A-Za-z0-9\-]{16,}/g, '[REDACTED_TOKEN]')
    .replace(/eyJ[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{8,}/g, '[REDACTED_JWT]')
    .replace(/(bearer\s+)[A-Za-z0-9\-._~+/]+=*/gi, '$1[REDACTED_TOKEN]')
    .replace(/(x-goog-api-key|x-pill-capability|authorization|api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;"'&]+/gi, '$1=[REDACTED]')
    .replace(/([?&](?:key|api_key|token|auth|sig|signature|access_token)=)[^&\s]+/gi, '$1[REDACTED]')
    .replace(/\s+/g, ' ')
    .trim();
  if (text.length > maxLen) return `${text.slice(0, maxLen - 1)}…`;
  return text;
}

/**
 * Append a sanitized Electron main-process event to the bounded diagnostic ring buffer.
 * @param {'info'|'warn'|'error'} level Event severity.
 * @param {string} event Short event identifier.
 * @param {string} [detail] Optional sanitized detail message.
 */
function recordElectronEvent(level, event, detail = '') {
  electronEvents.push({
    ts_utc: new Date().toISOString(),
    level,
    event: scrubElectronText(event, 80),
    ...(detail ? { detail: scrubElectronText(detail, 240) } : {}),
  });
  if (electronEvents.length > MAX_ELECTRON_EVENTS) {
    electronEvents.splice(0, electronEvents.length - MAX_ELECTRON_EVENTS);
  }
}

/**
 * Read and scrub the trailing lines of the rotating Python `backend.log` file.
 * @param {number} [maxLines=80] Maximum lines to return.
 * @returns {{ ok: boolean, lines: string[], path: string }} Scrubbed log tail payload.
 */
function readBackendLogTail(maxLines = 80) {
  try {
    if (!fs.existsSync(BACKEND_LOG_PATH)) {
      return { ok: true, lines: [], path: BACKEND_LOG_PATH };
    }
    const stat = fs.statSync(BACKEND_LOG_PATH);
    const readSize = Math.min(stat.size, 65536);
    const fd = fs.openSync(BACKEND_LOG_PATH, 'r');
    let text = '';
    try {
      const buf = Buffer.alloc(readSize);
      fs.readSync(fd, buf, 0, readSize, Math.max(0, stat.size - readSize));
      text = buf.toString('utf8');
    } finally {
      fs.closeSync(fd);
    }
    const lines = text
      .split(/\r?\n/)
      .slice(-Math.max(1, Math.min(300, maxLines)))
      .map((line) => scrubElectronText(line, 360))
      .filter(Boolean);
    return { ok: true, lines, path: BACKEND_LOG_PATH };
  } catch (err) {
    recordElectronEvent('warn', 'backend_log_read_failed', String(err));
    return { ok: false, lines: [], path: BACKEND_LOG_PATH };
  }
}

/**
 * Build a standalone scrubbed Markdown report from Electron events and `backend.log`.
 * @param {string} [headerNote] Context note explaining why offline fallback was used.
 * @returns {string} Paste-ready Markdown debug log.
 */
function buildElectronFallbackDebugMarkdown(headerNote = 'Local Python bridge unreachable — offline Electron fallback bundle.') {
  const tail = readBackendLogTail(80);
  const lines = [
    '# Gemini Live Windows Pill — Offline Crash / Debug Log',
    '',
    `> ${scrubElectronText(headerNote, 240)}`,
    '',
    `- **Generated UTC:** \`${new Date().toISOString()}\``,
    `- **Platform:** \`${process.platform} ${process.arch}\``,
    `- **Electron:** \`${process.versions.electron}\` · **Node:** \`${process.versions.node}\``,
    `- **Bridge URL:** \`${bridgeUrl}\``,
    '',
    '## Electron Main Process Events',
    '```text',
    ...(electronEvents.length
      ? electronEvents.map((e) => `[${e.ts_utc}] [${e.level.toUpperCase()}] ${e.event}${e.detail ? ` — ${e.detail}` : ''}`)
      : ['(no Electron events recorded)']),
    '```',
    '',
    '## Bridge stderr Tail (`backend.log`)',
    '```text',
    ...(tail.lines.length ? tail.lines : ['(backend.log empty or missing)']),
    '```',
    '',
  ];
  return lines.join('\n');
}

/**
 * Persist a scrubbed crash snapshot to `%LOCALAPPDATA%\GeminiLiveWindows\logs\last_crash.md`.
 * @param {string} content Markdown debug report (scrubbed before write).
 * @returns {boolean} True if persisted cleanly.
 */
function writeLastCrashSnapshot(content) {
  try {
    fs.mkdirSync(BACKEND_LOG_DIR, { recursive: true });
    const bounded = String(content || '').slice(0, 262144);
    fs.writeFileSync(LAST_CRASH_PATH, bounded, 'utf8');
    return true;
  } catch {
    return false;
  }
}

/**
 * Fetch the full session debug bundle from the local bridge (or fall back offline)
 * and write it directly to the Windows clipboard from the System Tray menu.
 */
async function copyDebugLogFromTray() {
  let content = null;
  let modeLabel = 'full session';
  try {
    const res = await httpCheckJson(
      bridgePort,
      '/api/debug/session-log?format=markdown&include_transcripts=true&include_backend_log=true&max_events=300&session_only=true',
      'GET',
      3000
    );
    if (res && typeof res.content === 'string' && res.content.length > 0) {
      content = res.content;
    }
  } catch {}
  if (!content) {
    content = buildElectronFallbackDebugMarkdown('Copied from System Tray while bridge was unreachable.');
    modeLabel = 'offline fallback';
  }
  clipboard.writeText(content);
  recordElectronEvent('info', 'tray_copied_debug_log', `${modeLabel} (${Buffer.byteLength(content, 'utf8')} bytes)`);
  try {
    if (tray && typeof tray.displayBalloon === 'function') {
      tray.displayBalloon({
        title: 'Gemini Live Debug Log Copied',
        content: `Copied ${modeLabel} debug log (${Math.max(1, Math.round(Buffer.byteLength(content, 'utf8') / 1024))} KB) — paste straight into your debugging agent.`,
      });
    }
  } catch {}
}

process.on('uncaughtException', (err) => {
  recordElectronEvent('error', 'uncaught_exception', err && err.stack ? err.stack : String(err));
  writeLastCrashSnapshot(buildElectronFallbackDebugMarkdown(`Electron uncaughtException: ${String(err)}`));
});
process.on('unhandledRejection', (reason) => {
  recordElectronEvent('error', 'unhandled_rejection', String(reason));
});
const WATCHDOG_WINDOW_MS = 5 * 60 * 1000;
const WATCHDOG_MAX_RESTARTS = 5;
const WATCHDOG_BACKOFF_MS = [1000, 2000, 5000, 5000, 5000];

const PILL_SIZE = { width: 396, height: 80 };        // 364×48 pill + 16px drop-shadow margin
const ALERT_SIZE = { width: 444, height: 152 };      // pill + gap + 412px voice approval HUD + margin
const EXPANDED_SIZE = { width: 484, height: 648 };   // full 5-tab Command Sheet with clean shadow margin
const DASHBOARD_SIZE = { width: 460, height: 620 };
const DASHBOARD_MARGIN = 8;

const PILL_GLASS_PARAMS = {
  blurSigma: 2.0,
  displacementScale: 62,
  aberrationIntensity: 2.0,
  saturation: 1.65,
};
const APPROVAL_GLASS_PARAMS = {
  blurSigma: 3.5,
  displacementScale: 46,
  aberrationIntensity: 1.2,
  saturation: 1.45,
};
const APPROVAL_CORNER_RADIUS_DIP = 12;
const GLASS_LIGHT_ENTER_LUMA = 162;
const GLASS_DARK_ENTER_LUMA = 132;

let mainWindow = null;
let dashboardWindow = null;
let latestPillState = null;
let glassNativeSupported = false;
let pillCapturePolicy = 'all';
let pillGlassPanel = null;
let approvalGlassPanel = null;
let pillGlassVisible = false;
let approvalGlassVisible = false;
let lastPillGlassKey = '';
let lastApprovalGlassKey = '';
let lastPillLumaKey = '';
let lastApprovalLumaKey = '';
let glassState = { native: false, pillTone: 'dark', approvalTone: 'dark' };
let glassRects = { pill: null, approval: null };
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

function httpCheckJson(port, urlPath, method = 'GET', timeoutMs = 1000) {
  return new Promise((resolve) => {
    const req = http.request(
      {
        hostname: '127.0.0.1',
        port,
        path: urlPath,
        method,
        timeout: timeoutMs,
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
    const detail = `Bridge exited (${exitCode}) and exceeded auto-restart limit. Click Restart Bridge in Tray.`;
    recordElectronEvent('error', 'backend_crash_limit', detail);
    writeLastCrashSnapshot(buildElectronFallbackDebugMarkdown(detail));
    sendToRenderer('pill:backend-status', {
      status: 'crashed',
      detail,
    });
    return;
  }
  const attemptIdx = backendRestartTimestamps.length;
  const delayMs = WATCHDOG_BACKOFF_MS[Math.min(attemptIdx, WATCHDOG_BACKOFF_MS.length - 1)];
  backendRestartTimestamps.push(now);
  const retryDetail = `Bridge exited unexpectedly (${exitCode}). Restarting in ${Math.round(delayMs / 1000)}s…`;
  recordElectronEvent('warn', 'backend_restarting', `attempt=${attemptIdx + 1} exitCode=${exitCode}`);
  sendToRenderer('pill:backend-status', {
    status: 'restarting',
    attempt: attemptIdx + 1,
    delayMs,
    detail: retryDetail,
  });
  if (backendRestartTimer) clearTimeout(backendRestartTimer);
  backendRestartTimer = setTimeout(async () => {
    backendRestartTimer = null;
    if (quitting || manualBackendStop) return;
    startBackendIfNeeded();
    const ok = await waitForBackend(12000);
    recordElectronEvent(ok ? 'info' : 'error', ok ? 'backend_recovered' : 'backend_recovery_failed', `exitCode=${exitCode}`);
    if (!ok) {
      writeLastCrashSnapshot(buildElectronFallbackDebugMarkdown(`Bridge failed to recover after exit code ${exitCode}.`));
    }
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
    recordElectronEvent('error', 'backend_python_missing', pythonExe);
    console.error('[Pill] Backend venv python not found:', pythonExe);
    return;
  }

  manualBackendStop = false;
  recordElectronEvent('info', 'backend_spawn', `port=${bridgePort}`);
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
  syncGlassPanels();
}

/**
 * Push the current native glass availability and adaptive contrast tones to the Pill renderer.
 */
function publishGlassState() {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('pill:glass-state', glassState);
  }
}

/**
 * Update a surface's dark/light text tone using luminance hysteresis to prevent flicker.
 *
 * @param {'pill' | 'approval'} target - Which glass surface to update.
 * @param {Record<string, { r: number, g: number, b: number }> | null | undefined} bands - Luminance band stats.
 */
function updateGlassToneFromLuma(target, bands) {
  const band = bands && bands['0'];
  if (!band || !Number.isFinite(band.r) || !Number.isFinite(band.g) || !Number.isFinite(band.b)) return;
  const meanLuma = 0.2126 * band.r + 0.7152 * band.g + 0.0722 * band.b;
  const key = target === 'pill' ? 'pillTone' : 'approvalTone';
  const current = glassState[key];
  let next = current;
  if (current === 'dark' && meanLuma >= GLASS_LIGHT_ENTER_LUMA) next = 'light';
  else if (current === 'light' && meanLuma <= GLASS_DARK_ENTER_LUMA) next = 'dark';
  if (next !== current) {
    glassState = { ...glassState, [key]: next };
    publishGlassState();
  }
}

/**
 * Convert a renderer-measured DIP rect relative to `mainWindow` into physical screen pixels.
 *
 * @param {{ x: number, y: number, width: number, height: number } | null} rect - Renderer client rect in DIPs.
 * @param {boolean} isCapsule - True for pill capsule (`cornerRadius = height / 2`), false for approval card.
 * @returns {{ bounds: { x: number, y: number, width: number, height: number }, dpr: number, cornerRadius: number } | null}
 */
function toPhysicalGlassRect(rect, isCapsule) {
  if (!rect || !mainWindow || mainWindow.isDestroyed()) return null;
  const winBounds = mainWindow.getBounds();
  const dipRect = {
    x: Math.round(winBounds.x + rect.x),
    y: Math.round(winBounds.y + rect.y),
    width: Math.max(1, Math.round(rect.width)),
    height: Math.max(1, Math.round(rect.height)),
  };
  const display = screen.getDisplayNearestPoint({
    x: dipRect.x + Math.round(dipRect.width / 2),
    y: dipRect.y + Math.round(dipRect.height / 2),
  });
  const dpr = display?.scaleFactor || 1;
  const phys = screen.dipToScreenRect(mainWindow, dipRect);
  const bounds = {
    x: Math.round(phys.x),
    y: Math.round(phys.y),
    width: Math.max(1, Math.round(phys.width)),
    height: Math.max(1, Math.round(phys.height)),
  };
  const cornerRadius = isCapsule
    ? Math.max(1, Math.round(bounds.height / 2))
    : Math.max(1, Math.round(APPROVAL_CORNER_RADIUS_DIP * dpr));
  return { bounds, dpr, cornerRadius };
}

/**
 * Ensure the native DXGI/DirectComposition glass panel exists and stays aligned with its surface rect.
 *
 * @param {'pill' | 'approval'} target - Which surface panel to create/update/hide.
 */
function syncGlassPanel(target) {
  if (!glassNativeSupported || !liquidGlass || !mainWindow || mainWindow.isDestroyed()) return;
  const isPill = target === 'pill';
  const rect = isPill ? glassRects.pill : glassRects.approval;
  const shouldShow = Boolean(mainWindow.isVisible() && rect);
  let panel = isPill ? pillGlassPanel : approvalGlassPanel;
  const wasVisible = isPill ? pillGlassVisible : approvalGlassVisible;

  if (!shouldShow) {
    if (panel && wasVisible) {
      panel.hide(0);
      if (isPill) pillGlassVisible = false;
      else approvalGlassVisible = false;
    }
    return;
  }

  const mapped = toPhysicalGlassRect(rect, isPill);
  if (!mapped) return;
  const { bounds, dpr, cornerRadius } = mapped;
  const baseParams = isPill ? PILL_GLASS_PARAMS : APPROVAL_GLASS_PARAMS;
  const params = { ...baseParams, cornerRadius };
  const boundsKey = `${bounds.x},${bounds.y},${bounds.width},${bounds.height}`;
  const lumaKey = `${bounds.width}x${bounds.height}@${dpr}`;
  const lastBoundsKey = isPill ? lastPillGlassKey : lastApprovalGlassKey;
  const lastLumaKey = isPill ? lastPillLumaKey : lastApprovalLumaKey;

  if (!panel) {
    try {
      panel = liquidGlass.createPanel({
        ...bounds,
        ...params,
        dpr,
        capturePolicy: pillCapturePolicy,
        anchorWindow: mainWindow,
        lumaBands: [{ id: 0, x: 0, y: 0, width: bounds.width, height: bounds.height }],
        onLuma: (bands) => updateGlassToneFromLuma(target, bands),
      });
    } catch {
      panel = null;
    }
    if (!panel) {
      if (isPill) {
        glassNativeSupported = false;
        glassState = { native: false, pillTone: 'dark', approvalTone: 'dark' };
        publishGlassState();
      }
      return;
    }
    if (isPill) {
      pillGlassPanel = panel;
      lastPillGlassKey = boundsKey;
      lastPillLumaKey = lumaKey;
    } else {
      approvalGlassPanel = panel;
      lastApprovalGlassKey = boundsKey;
      lastApprovalLumaKey = lumaKey;
    }
  } else {
    if (boundsKey !== lastBoundsKey) {
      panel.setBounds(bounds);
      if (isPill) lastPillGlassKey = boundsKey;
      else lastApprovalGlassKey = boundsKey;
    }
    if (lumaKey !== lastLumaKey) {
      panel.setParams(params);
      panel.setLumaBands([{ id: 0, x: 0, y: 0, width: bounds.width, height: bounds.height }]);
      if (isPill) lastPillLumaKey = lumaKey;
      else lastApprovalLumaKey = lumaKey;
    }
  }

  if (!wasVisible) {
    panel.anchor(mainWindow);
    panel.show(90);
    if (isPill) pillGlassVisible = true;
    else approvalGlassVisible = true;
  }
}

/**
 * Synchronize both native liquid glass panels (Pill bar and optional Approval HUD).
 */
function syncGlassPanels() {
  syncGlassPanel('pill');
  syncGlassPanel('approval');
}

/**
 * Hide all active native glass panels immediately (e.g. when minimizing the Pill to tray).
 */
function hideGlassPanels() {
  if (pillGlassPanel && pillGlassVisible) {
    pillGlassPanel.hide(0);
    pillGlassVisible = false;
  }
  if (approvalGlassPanel && approvalGlassVisible) {
    approvalGlassPanel.hide(0);
    approvalGlassVisible = false;
  }
}

/**
 * Destroy all native glass panels and shut down the DXGI/D3D11 worker thread cleanly.
 */
function destroyGlassPanels() {
  try { pillGlassPanel?.destroy(); } catch {}
  try { approvalGlassPanel?.destroy(); } catch {}
  pillGlassPanel = null;
  approvalGlassPanel = null;
  pillGlassVisible = false;
  approvalGlassVisible = false;
  lastPillGlassKey = '';
  lastApprovalGlassKey = '';
  lastPillLumaKey = '';
  lastApprovalLumaKey = '';
  try { liquidGlass?.shutdown?.(); } catch {}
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
  mainWindow.on('show', () => {
    publishWindowVisibility();
    syncGlassPanels();
  });
  mainWindow.on('hide', () => {
    hideGlassPanels();
    publishWindowVisibility();
  });
  mainWindow.on('resize', syncGlassPanels);
  mainWindow.on('closed', () => {
    destroyGlassPanels();
    mainWindow = null;
  });
  mainWindow.on('page-title-updated', (event) => event.preventDefault());

  // Check native Windows DXGI/D3D11 Liquid Glass support (gracefully degrades if unavailable)
  try {
    glassNativeSupported = Boolean(liquidGlass && liquidGlass.isSupported());
  } catch {
    glassNativeSupported = false;
  }

  // Exclude the floating Pill from screen capture & Computer Use screenshots (WDA_EXCLUDEFROMCAPTURE)
  // unless PILL_ALLOW_CAPTURE=1 is explicitly set for local UI screenshot verification.
  // When PILL_ALLOW_CAPTURE=1 and native glass is active, apply `dda-only` so DXGI Desktop Duplication
  // never feeds the pill back into itself while monitor-level screenshot verification remains possible.
  if (process.env.PILL_ALLOW_CAPTURE === '1') {
    if (glassNativeSupported && liquidGlass?.setWindowCapturePolicy) {
      pillCapturePolicy = liquidGlass.setWindowCapturePolicy(mainWindow, 'dda-only') ? 'dda-only' : 'all';
    } else {
      pillCapturePolicy = 'all';
    }
  } else {
    pillCapturePolicy = 'all';
    try {
      mainWindow.setContentProtection(true);
    } catch {}
  }

  glassState = { native: glassNativeSupported, pillTone: 'dark', approvalTone: 'dark' };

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
    syncGlassPanels();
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
    { label: 'Copy Session Debug Log', click: () => { void copyDebugLogFromTray(); } },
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
    recordElectronEvent('warn', 'global_hotkey_partial', JSON.stringify({ micOk, panelOk }));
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

const DUCKING_LABELS = {
  0: 'Mute all other sounds',
  1: 'Reduce by 80%',
  2: 'Reduce by 50%',
  3: 'Do nothing',
};

/**
 * Parse `reg.exe query` output for `UserDuckingPreference` (DWORD 0..3).
 * Windows defaults to `1` (Reduce by 80%) when the registry value does not exist yet.
 * @param {string} stdout Raw stdout from `reg.exe query`.
 * @param {boolean} found Whether the query succeeded with a value entry.
 * @returns {{ supported: boolean, value: number, label: string, isDefault: boolean }}
 */
function parseUserDuckingPreference(stdout, found) {
  if (!found) {
    return { supported: true, value: 1, label: DUCKING_LABELS[1], isDefault: true };
  }
  const match = String(stdout || '').match(/UserDuckingPreference\s+REG_DWORD\s+0x([0-9a-fA-F]+)/i);
  if (!match) {
    return { supported: true, value: 1, label: DUCKING_LABELS[1], isDefault: true };
  }
  const raw = Number.parseInt(match[1], 16);
  const value = raw >= 0 && raw <= 3 ? raw : 1;
  return {
    supported: true,
    value,
    label: DUCKING_LABELS[value] || DUCKING_LABELS[1],
    isDefault: false,
  };
}

/**
 * Read the current Windows Communications audio ducking preference (`UserDuckingPreference`).
 * @returns {Promise<{ supported: boolean, value: number, label: string, isDefault: boolean }>}
 */
function getWindowsDuckingPreference() {
  if (process.platform !== 'win32') {
    return Promise.resolve({ supported: false, value: 3, label: 'Not applicable', isDefault: true });
  }
  return new Promise((resolve) => {
    execFile(
      'reg.exe',
      ['query', 'HKCU\\Software\\Microsoft\\Multimedia\\Audio', '/v', 'UserDuckingPreference'],
      { windowsHide: true, timeout: 4000 },
      (err, stdout) => {
        if (err) {
          resolve(parseUserDuckingPreference('', false));
          return;
        }
        resolve(parseUserDuckingPreference(stdout, true));
      }
    );
  });
}

/**
 * Explicitly set Windows Communications ducking to "Do nothing" (`REG_DWORD 3`).
 * Only ever invoked in response to an explicit user button click.
 * @returns {Promise<{ ok: boolean, value: number, label: string, error?: string }>}
 */
function setWindowsDuckingDoNothing() {
  if (process.platform !== 'win32') {
    return Promise.resolve({ ok: false, value: 3, label: 'Not applicable', error: 'Windows only.' });
  }
  return new Promise((resolve) => {
    execFile(
      'reg.exe',
      ['add', 'HKCU\\Software\\Microsoft\\Multimedia\\Audio', '/v', 'UserDuckingPreference', '/t', 'REG_DWORD', '/d', '3', '/f'],
      { windowsHide: true, timeout: 4000 },
      (err) => {
        if (err) {
          recordElectronEvent('warn', 'set_ducking_failed', String(err));
          resolve({ ok: false, value: 1, label: DUCKING_LABELS[1], error: 'Could not update Windows sound preference.' });
          return;
        }
        recordElectronEvent('info', 'set_ducking_do_nothing', 'UserDuckingPreference=3');
        resolve({ ok: true, value: 3, label: DUCKING_LABELS[3] });
      }
    );
  });
}

/**
 * Open the classic Windows Sound Control Panel directly to the Communications tab (`mmsys.cpl,,3`).
 * @returns {{ ok: boolean }}
 */
function openWindowsSoundCommunications() {
  if (process.platform !== 'win32') {
    return { ok: false };
  }
  try {
    const child = spawn('control.exe', ['mmsys.cpl,,3'], {
      detached: true,
      stdio: 'ignore',
      windowsHide: false,
    });
    child.unref();
    return { ok: true };
  } catch (err) {
    recordElectronEvent('warn', 'open_sound_cpl_failed', String(err));
    return { ok: false };
  }
}

function registerIpc() {
  ipcMain.handle('windows:get-visibility', (event) => {
    return isTrustedIpcSender(event) ? windowVisibility() : { dashboard: false, pill: false };
  });
  const glassRectSchema = z.object({
    x: z.number().finite().min(0).max(2000),
    y: z.number().finite().min(0).max(2000),
    width: z.number().finite().min(20).max(1200),
    height: z.number().finite().min(20).max(600),
  });
  const glassRectsPayloadSchema = z.object({
    pill: glassRectSchema.nullable(),
    approval: glassRectSchema.nullable(),
  });
  ipcMain.handle('pill:get-glass-state', (event) => {
    return isTrustedIpcSender(event, mainWindow) ? glassState : { native: false, pillTone: 'dark', approvalTone: 'dark' };
  });
  ipcMain.on('pill:glass-rects', (event, payload) => {
    if (!isTrustedIpcSender(event, mainWindow)) return;
    const parsed = glassRectsPayloadSchema.safeParse(payload);
    if (!parsed.success) return;
    glassRects = parsed.data;
    syncGlassPanels();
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
    z.object({ type: z.literal('approve'), callId: z.string().max(200) }),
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
    if (isTrustedIpcSender(event, mainWindow) || isTrustedIpcSender(event, dashboardWindow)) showDashboard();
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
    syncGlassPanels();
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
    syncGlassPanels();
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

  ipcMain.handle('debug:write-clipboard', (event, text) => {
    if (!isTrustedIpcSender(event)) return { ok: false };
    const parsed = z.string().max(524288).safeParse(text);
    if (!parsed.success) return { ok: false };
    try {
      clipboard.writeText(parsed.data);
      return { ok: true };
    } catch {
      return { ok: false };
    }
  });

  ipcMain.handle('debug:read-backend-log', (event) => {
    if (!isTrustedIpcSender(event)) return { ok: false, lines: [] };
    return readBackendLogTail(80);
  });

  ipcMain.handle('debug:get-electron-events', (event) => {
    if (!isTrustedIpcSender(event)) return [];
    return electronEvents.slice(-MAX_ELECTRON_EVENTS);
  });

  ipcMain.handle('debug:save-crash-snapshot', (event, content) => {
    if (!isTrustedIpcSender(event)) return { ok: false };
    const parsed = z.string().max(262144).safeParse(content);
    if (!parsed.success) return { ok: false };
    return { ok: writeLastCrashSnapshot(parsed.data), path: LAST_CRASH_PATH };
  });

  ipcMain.handle('audio:get-ducking-preference', (event) => {
    if (!isTrustedIpcSender(event)) {
      return { supported: false, value: 1, label: DUCKING_LABELS[1], isDefault: true };
    }
    return getWindowsDuckingPreference();
  });

  ipcMain.handle('audio:set-ducking-do-nothing', (event) => {
    if (!isTrustedIpcSender(event)) {
      return { ok: false, value: 1, label: DUCKING_LABELS[1], error: 'Untrusted origin.' };
    }
    return setWindowsDuckingDoNothing();
  });

  ipcMain.handle('audio:open-sound-communications', (event) => {
    if (!isTrustedIpcSender(event)) return { ok: false };
    return openWindowsSoundCommunications();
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
  // Always drop stale HTTP disk cache on startup so rebuilt UI bundles load immediately
  // (preserves localStorage, preferences, and window position).
  try {
    await session.defaultSession.clearCache();
  } catch (err) {
    recordElectronEvent('warn', 'clear_cache_failed', String(err));
  }
  createWindow();
  createTray();
  createDashboardWindow();
  screen.on('display-metrics-changed', positionDashboard);
  screen.on('display-removed', positionDashboard);
  screen.on('display-added', positionDashboard);
  registerGlobalHotkeys();
});

app.on('will-quit', () => {
  destroyGlassPanels();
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
