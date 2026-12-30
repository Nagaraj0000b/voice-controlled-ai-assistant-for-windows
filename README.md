# Voice-Controlled AI Assistant for Windows

Native always-on-top **Liquid Glass floating Pill & Tray Dashboard desktop app** for Windows (Electron + Chromium hardware echo cancellation) powered by **pure Google Gemini Live (`v1beta`)**, a strictly pinned **`gemini-3.5-flash-lite`** Computer Use, Deep Think & planning engine, and a local **Python Win32 + UI Automation bridge** (`127.0.0.1:8765`).

---

## Core Features

- **Ultra-Low-Latency Liquid Glass Pill, Independent Tray Dashboard & Audio Engine**
  - Dual-window Electron shell (`backgroundThrottling: false`, single-origin `http://127.0.0.1:8765`):
    - **Floating Liquid Glass Pill (`396×80`, `444×152` alert HUD):** Native DXGI Liquid Glass (`@hicccc77/electron-liquid-glass`) with luminance-adaptive dark/light contrast, persistent multi-monitor dragging (`window-position.json`), and agent-capture masking by default.
    - **Independent Tray Dashboard (`460×620`):** Anchored near the Windows System Tray (`Ctrl+Shift+L` or tray click) with **Chat**, **Steps**, **Routines**, **Memory**, and **Settings** (**Gemini connection**, **Voice & language**, **Preferences**, **Advanced**, **Diagnostics**), clean Markdown rendering (`MarkdownContent.tsx`), and scoped session reports.
  - Hardware-AEC **16 kHz capture** (with `MicPreBuffer` to preserve leading syllables) and **24 kHz ring-buffer playback** AudioWorklets with a `requestAnimationFrame`-driven 5-bar equalizer (0 React re-renders during speech).
  - `automaticActivityDetection` presets: **Snap** (`280 ms`), **Balanced** (`450 ms`), and **Patient** (`800 ms`), plus `BLOCKING` tools in Fast mode and `NON_BLOCKING` in reasoning modes.
  - System Tray menu (including one-click **Copy Session Debug Log**), backend crash watchdog, and optional tray autostart.
- **Pure Google Gemini Model Architecture**
  - **Live voice sessions (`v1beta`):** `gemini-live-1` (Latest), `gemini-4-live`, and `gemini-2.5-flash-native-audio-preview-12-2025` (`gemini-2.5-live`), connected directly over WebSocket using short-lived single-use **ephemeral tokens** (`POST /v1beta/auth_tokens`).
  - **Computer Use, Deep Think, planners, goal verifier, quick reader, demo compiler & voice approval (`v1`):** strictly pinned to **`gemini-3.5-flash-lite`** (zero cross-model fallback cascade).
  - Native Computer Use strictly enforces `mime_type="image/png"`, and all Pydantic structured output schemas are sanitized via `to_gemini_response_schema()` (`backend/app/gemini_schema.py`) with defensive value clamping.
- **Delegated High-Thinking Deep Think Worker (`v1.14.0`)**
  - `deep_think` (`backend/app/deep_thinker.py`) offloads long-form writing (specs, prompts, code, emails, reports) and complex multi-step reasoning to `gemini-3.5-flash-lite` with `ThinkingLevel.HIGH` (up to `16,384` output tokens) without slowing down the fast Live voice loop.
  - Optionally includes a `PrivacyShield`-masked screenshot and can paste formatted output directly into the active app (never auto-pressing Enter unless explicitly requested).
- **Independent Execution Router, Skydive Precision & Visual Goal Verification**
  - Routes goals across isolated surfaces (`backend/app/router.py`): **`agent_browser`** (independent managed/extension browser), **`agent_pc_guest`** (optional paired guest worker), **`host_background`** (volume/files/overlays without synthetic input), **`host_assisted`** (explicit opt-in foreground input), **`vector_canvas`** (multi-stroke Bezier drawing), and **`native_cu`**.
  - **Active-Window Smart Crop + 2× Click Zoom** (`v1.2.0`) keeps perception, action, policy, and verification aligned on the exact same physical viewport.
  - **Skydive Execution Upgrades (`v1.5.0`):** Atomic `DisplayFrameFence` (`capture_png_bytes` strictly newer than the last action timestamp), Windows **UIPI** elevation detection (fail fast on elevated Admin windows), **Fitts-law** ease-out cursor pacing, and cached UIA inspection.
  - **Visual Goal Verification Gate (`v1.10.0`, `goal_verifier.py`):** Separates intermediate action receipts from final goal completion, returning typed `GoalVerdict` evidence links verified via `gemini-3.5-flash-lite`.
  - Native **`UIAutomationCore.dll`** COM inspection/invocation (`uia_inspector.py` + `uia_worker.py`), persistent **`mss.MSS()`** capture with warmed-up `libjpeg` and perceptual diff-deduplication (`screen_capture.py`), and Per-Monitor V2 DPI-aware **`Win32Controller`**.
- **Ground-Truth App Catalog & Window Identity (`v1.10.0`)**
  - `app_catalog.py` discovers installed apps across Start Menu, Taskbar pinned shortcuts, Desktop (including OneDrive Desktop), `shell:AppsFolder` (UWP/MSIX/Store/AUMID/PWA), Registry Uninstall entries, and `%LOCALAPPDATA%\Programs` with STA-isolated `.lnk` resolution, `ApplicationFrameHost.exe` child CoreWindow PID introspection, ambiguity detection, and pinned alias bindings.
- **Human-Input Priority & Preemption (`InputArbiter`)**
  - Low-level Win32 hooks (`WH_MOUSE_LL`, `WH_KEYBOARD_LL`, no admin required) ignore agent-synthesized input (`LLMHF_INJECTED` / `LLKHF_INJECTED`) and immediately yield on physical mouse movement (`> 12 px`), clicks, or typing.
  - Ignores Windows' synthetic `VK_LCONTROL` (`scanCode == 0x21D`) prefix emitted by AltGr keyboard layouts so `Right Alt` chords never falsely pause Computer Use.
- **Screen Privacy Shield (`v1.1.0`)**
  - Redacts blocked windows (e.g., password managers, UAC prompts, Incognito/InPrivate titles), Z-order-aware regions, own overlay/dashboard windows, and UIA password inputs (`UIA_IsPasswordPropertyId = 30019`) directly inside `ScreenCaptureService` *before* encoding or diff-hashing.
  - Also enforces domain blocking for the MV3 Browser Companion Extension and blocks Teach-mode recording inside sensitive windows or password fields.
- **MV3 Browser Companion Extension (`v1.1.0`)**
  - Local-only Chromium extension (`extension/`, `v1.1.1`) over an authenticated WebSocket (`/ws/browser-ext`) with single-flight reconnection, exponential backoff, visible-window tab targeting, and popup log export—enabling `<100 ms` tab listing/switching, navigation, DOM reads, and same-tab actions without screenshot round-trips.
- **Voice-First Approval (`v1.3.0`, enhanced `v1.6.x` / `v1.9.3`)**
  - Captures short live-mic utterances directly while gating audio away from Gemini Live (preventing `toolCallCancellation`), classifies via `gemini-3.5-flash-lite` (`ThinkingLevel.MINIMAL`, `temperature=0.0`), and applies a deterministic fail-closed negation guard (`don't`, `no`, `wait`, `never`, `cancel`, `stop`, `maybe`, etc. strictly forbid approval).
  - Includes a Windows Speech fallback (`frontend/electron/voice-approval.ps1`) and Full Auto / instant approval controls.
- **Persistent Memory, Teach-by-Demonstration, One-Voice Routines & Experiential Playbooks (`v1.2.0`–`v1.17.0`)**
  - Single local SQLite WAL + **FTS5** (`bm25()`) store (`%LOCALAPPDATA%\voice-controlled-ai-assistant-for-windows\memory.sqlite3`) for preferences, workspace facts, app bindings/cards, verified procedures, error lessons, playbooks, and routines.
  - **Teach-by-Demonstration & Isolated Routine Recording (`demo_recorder.py`, `v1.10.0` / `v1.17.0`):** Records a user or agent-guided multi-step workflow once with OS window identity, UIA controls, extension DOM context, and `PrivacyShield`-masked keyframes; auto-parameterizes variable inputs into `{{slot}}` placeholders (dropping raw literals) and compiles into deterministic verbatim-replay routines with visual CU fallbacks.
  - **One-Voice Routines (`routine_runner.py`):** Replay multi-step Win32/UIA/DOM workflows deterministically in `<1 s`, invoking `gemini-3.5-flash-lite` only when a step misses and uses a visual fallback.
  - **Experiential Learning (`experience_learner.py`):** Records verified runs (`state == "succeeded"` and `verified_actions >= 1`) into replayable playbooks and turns explicit user corrections (`record_correction`) into actionable error lessons while scrubbing secrets.
- **Session Debug Flight Recorder (`v1.11.0`)**
  - `session_logger.py` + `DebugLogPanel.tsx` unify backend, Computer Use, direct tools, WebSocket lifecycle, Gemini Live, browser extension, hotkey, Privacy Shield, and Electron watchdog events into a privacy-scrubbed ring buffer and rotating `session.jsonl` log.
  - One-click **Copy Session Debug Log** (in Dashboard Diagnostics or System Tray, with an offline Electron fallback when the bridge is unreachable) exports a compact, paste-ready Markdown report (`<120 KB`).
- **45 Declared Live Tools (`frontend/src/lib/toolSchemas.ts`)**
  - **Browser & Extension (6):** `browser_task`, `browser_tabs`, `browser_read_page`, `browser_act`, `open_url`, `web_search`
  - **Agent Control & Deep Reasoning (5):** `computer_use`, `deep_think`, `agent_status`, `agent_stop`, `agent_steer`
  - **UI Automation, Apps & Windows (12):** `inspect_ui`, `click_ui_element`, `uia_set_value`, `inspect_app_capabilities`, `app_manage`, `launch_app`, `list_windows`, `focus_window`, `manage_window`, `close_window`, `organize_windows`, `open_windows_setting`
  - **Vision, Canvas & Overlay (6):** `capture_screen`, `quick_read_screen`, `draw_on_screen`, `draw_in_canvas`, `set_overlay_theme`, `get_cursor_info`
  - **Mouse & Keyboard (5):** `mouse_click`, `mouse_move_drag`, `mouse_scroll`, `keyboard_type`, `keyboard_hotkey`
  - **Memory, Routines & Teach Mode (4):** `memory_manage`, `routine_manage`, `teach_task`, `record_correction`
  - **System, Files & Utilities (7):** `calculator_compute`, `media_control`, `clipboard_action`, `file_action`, `get_system_info`, `run_command`, `system_power`

---

## Prerequisites

- **OS:** Windows 10 or Windows 11 (required for Win32, UI Automation, `pycaw`, DPAPI, DXGI Liquid Glass, and global hooks)
- **Python:** `>= 3.11` with [`uv`](https://docs.astral.sh/uv/)
- **Node.js & pnpm:** Node.js (LTS recommended) and `pnpm` (used by `frontend/` for Electron + Vite + Vitest)
- **API Key:** A [Google AI Studio](https://aistudio.google.com/) API key (Gemini Live & `gemini-3.5-flash-lite`)
- **Optional:**
  - Playwright (`uv sync --extra browser`) for the optional managed browser driver (`CU_BROWSER=managed`)
  - Chrome, Edge, or Brave for loading the unpacked MV3 Browser Companion Extension

---

## Quick Start & Launch

### Option 1: Zero-Console Launch (Recommended)
Double-click **`start.bat`** from File Explorer (hides the PowerShell window).

### Option 2: PowerShell
From the parent directory of the cloned repository, run:

```powershell
cd ".\voice-controlled-ai-assistant-for-windows"
.\start.ps1
```

On first run, `start.ps1` automatically:
1. Stops any older Pill/bridge processes originating from this project directory so ports and GPU caches never collide.
2. Installs Python dependencies (`uv sync --frozen`) and Electron/frontend dependencies (`pnpm install --frozen-lockfile`) if missing.
3. Rebuilds `frontend/dist` whenever `frontend/src` or `frontend/public` content hashes change.
4. Launches Electron detached with stdout/stderr redirected to `%TEMP%\voice-controlled-ai-assistant-for-windows.*.log`.

> **Tip:** Never run `.\start.ps1` in parallel with `pytest`, because it stops project-local `python.exe` processes.

Existing installations keep their original data and Electron profiles, including saved settings and credentials. The paths below apply to new installations.

### First-Run Setup
1. Open the Tray Dashboard (`Ctrl+Shift+L` or click the System Tray icon) → **Settings → Gemini connection** → paste your Google AI Studio API key → **Verify**.
2. Optionally enable **Remember key** (encrypted with Windows DPAPI, current-user scope) and adjust **Voice & language**, **Preferences** (browser, action speed, focus, startup), **Privacy Shield**, or **Advanced** (Live model, CU provider, VAD speed).
3. Press **Play** on the Pill (or **`Right Alt + .`**) to start talking.
4. Right-click the **System Tray icon** to open the Dashboard, show/hide the Pill, reset position, toggle **Start with Windows (Tray)**, install shortcuts, **Copy Session Debug Log**, restart the local bridge, trigger Emergency Stop, or Quit.

### Start Menu & Desktop Shortcuts (Console-Free)
Install `.lnk` shortcuts pointing directly to `electron.exe .` (with a generated Pill `.ico` icon under `%LOCALAPPDATA%\voice-controlled-ai-assistant-for-windows\assistant.ico`):

```powershell
# Install Start Menu + Desktop shortcuts
.\scripts\install_shortcuts.ps1

# Optional flags:
.\scripts\install_shortcuts.ps1 -NoDesktop -StartHidden

# Remove installed shortcuts
.\scripts\uninstall_shortcuts.ps1
```

---

## Shortcuts & Controls

| Shortcut | Scope | Action | Owner |
| --- | --- | --- | --- |
| `Right Alt + ,` | Global | Hold-to-talk **Push-to-Talk** (swallows only `,`; does not preempt CU) | `backend/app/input_arbiter.py` |
| `Right Alt + .` | Global | Toggle **Live session** on/off (swallows only `.`; does not preempt CU) | `backend/app/input_arbiter.py` |
| `Ctrl + Shift + Space` | Global | Toggle microphone mute / talk | `frontend/electron/main.cjs` |
| `Ctrl + Shift + L` | Global | Open / toggle the independent **Tray Dashboard** | `frontend/electron/main.cjs` |
| `Ctrl + D` | In-App | Toggle **Voice ↔ Typing** mode (never hijacks browser bookmarks) | `frontend/electron/main.cjs` / `App.tsx` |
| `Esc × 2` (`<= 1000 ms`) | Global | Stop active agent task without closing the Pill or killing voice | `backend/app/input_arbiter.py` |
| `Ctrl + Alt + Backspace` | Global | **Emergency Stop** kill switch (halts automation, releases modifiers; requires explicit **Re-Arm**) | `backend/app/hotkeys.py` |

- **Physical Mouse / Keyboard Preemption:** During an active Computer Use run, moving the mouse `> 12 px` or clicking pauses the agent with an idle cooldown (`2000 ms`), and typing a non-`Esc` key pauses until you explicitly resume.
- **Persistent Dragging:** Drag the Pill anywhere across single or multi-monitor setups; its anchor and dock edge are saved automatically to `window-position.json` in Electron `userData`.

---

## Architecture

```mermaid
flowchart LR
    User["User (Voice / Hotkeys / Pill & Dashboard)"] --> Electron["Electron Shell: Liquid Glass Pill + Tray Dashboard (frontend/electron/main.cjs)"]
    Electron -- "Single-origin http://127.0.0.1:8765" --> Bridge["Python FastAPI Bridge (backend/app/main.py)"]
    Electron -. "Direct WS (ephemeral token)" .-> Live["Gemini Live API (v1beta)"]
    Bridge -- "X-Pill-Capability + DPAPI" --> Core["RunManager · Policy · EffectBroker · Memory (SQLite WAL/FTS5) · SessionLogger"]
    Bridge --> Capture["ScreenCapture (DisplayFrameFence) + PrivacyShield"]
    Bridge --> Win32["Win32Controller (UIPI/Fitts) · UIA · AppCatalog · InputArbiter"]
    Bridge -- "gemini-3.5-flash-lite (PNG)" --> CU["Computer Use · Deep Think · Goal Verifier · Demo Compiler · Voice Approval"]
    Bridge -- "/ws/browser-ext (DPAPI token)" --> Ext["MV3 Browser Companion (extension/)"]
```

- **Electron Shell (`frontend/electron/main.cjs`):** Single-instance dual-window host: a frameless native DXGI Liquid Glass Pill (`396×80`, `444×152` alert HUD) plus an independent Tray Dashboard (`460×620`) anchored near the system tray. Spawns the Python bridge hidden with a per-launch 256-bit `PILL_BRIDGE_CAPABILITY`, auto-grants mic access, loads `frontend/dist` from single origin `http://127.0.0.1:8765`, verifies bridge compatibility (`>= 1.9`), and tears down the child process tree cleanly on Quit.
- **Python Bridge (`backend/app/main.py`):** FastAPI + WebSocket control server (`v:2` sequenced events) managing `RunManager`, transactional SQLite `ActionLedger`, `EffectBroker`, `ComputerUseAgent`, `DeepThinker`, `GoalVerifier`, `AgentBrowserController`, `DemoRecorder`, `RoutineRunner`, `ExperienceLearner`, `AppCatalog`, `MemoryStore`, `PrivacyShield`, `SessionLogger`, `InputArbiter`, and `GlobalHotkeyManager`.
- **Provider Layer (`backend/app/providers/`):** Unified Computer Use adapter (`generate`, `generate_ref`, `interactions` behind explicit server-storage consent, and `vision` fallback) with single retry ownership (`HttpRetryOptions(attempts=1)`).

---

## Browser Companion Extension Setup (`extension/`)

1. Open `chrome://extensions`, `edge://extensions`, or `brave://extensions`.
2. Enable **Developer mode**.
3. Click **Load unpacked** and select the `extension/` folder in this repository.
4. Open the extension popup, confirm the **Bridge Port** (`8765` by default), paste the **Pairing Token** from **Settings → Gemini connection** (backed by Windows DPAPI `ext_token.dpapi`), and click **Save & Connect**.

> **Privacy note:** The extension sets `"incognito": "not_allowed"`, connects exclusively to loopback `ws://127.0.0.1:<port>/ws/browser-ext`, authenticates with constant-time `hmac.compare_digest`, and refuses DOM reads on domains blocked by `PrivacyShield`.

---

## Security & Privacy Model

- **Loopback Capability Auth (`backend/app/bridge_auth.py`):** Electron passes a random 256-bit secret via `PILL_BRIDGE_CAPABILITY` (never in URLs/query strings). Requests and WebSockets must present matching `X-Pill-Capability` headers with exact loopback `Host`/`Origin` checks (fail-closed).
- **Minimal Unauthenticated Health:** `GET /api/health` returns only minimal liveness metadata (`status`, `service`, `version`, `protocol_version`) to unauthenticated callers.
- **Windows DPAPI Secrets:** Long-lived API keys stay in backend RAM behind opaque `cred_...` handles; opt-in persistence uses current-user Windows DPAPI (`cred.dpapi`) with atomic writes. Extension pairing tokens use `ext_token.dpapi`.
- **Fail-Closed Policy & Effect Broker:** `evaluate_policy` and `authorize_effect` (`backend/app/effect_broker.py`) gate both Computer Use and direct tools; `RunManager` enforces a single desktop mutation lease backed by SQLite `ActionLedger` and lease-generation fencing on stop/emergency-stop.
- **Zero-Secret Memory & Teach Gate:** `detect_secret_reason` (`backend/app/memory_store.py`) rejects API keys (`AIza...`, `sk-...`, `ghp_...`, `xox...`), JWTs, PEM private keys, password assignments, and Luhn-valid payment card PANs before writing to SQLite or compiling Teach-mode routines.
- **Allowlisted Rotating Telemetry & Flight Recorder:** `backend/logs/cu.jsonl` logs only an explicit operational field allowlist (never keys, headers, frames, prompts, window titles, URLs, DOM/UIA text, or transcripts), rotating at `5 MiB × 4` backups with 7-day retention. `session.jsonl` recursively scrubs credentials, tokens, PANs, base64 frames, and blocked URLs, and isolates pytest fixture runs (`cu_fixture.jsonl` / `session_fixture.jsonl`) from user debug bundles.

---

## Configuration & Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `CU_PROVIDER` | `generate` | Computer Use provider route: `generate` (control), `generate_ref` (named `$ref`), `interactions` (stateful, requires explicit consent checkbox), or `vision` (fallback). |
| `CU_BROWSER` | `managed` | Set to `managed` to enable the optional Playwright managed browser driver; clear to disable. |
| `CU_STROKES` | `1` | Set to `1` to enable vector multi-stroke Bezier canvas drawing (`mouse_draw_strokes`); `0` to disable. |
| `PILL_BRIDGE_CAPABILITY` | *(set by Electron)* | Per-launch 256-bit loopback auth secret passed over env to the Python bridge. |
| `PILL_BRIDGE_PORT` | `8765` | Localhost TCP port for the FastAPI bridge (set dynamically by Electron if `8765` is busy). |
| `PILL_DATA_DIR` | `%LOCALAPPDATA%\voice-controlled-ai-assistant-for-windows` | Override directory for `memory.sqlite3`, `cred.dpapi`, and `ext_token.dpapi`. |
| `PILL_DESKTOP_MODE` | *(unset)* | When `1`, leaves `Ctrl+Shift+Space` unregistered in `GlobalHotkeyManager` so Electron owns it exclusively. |
| `PILL_ALLOW_CAPTURE` | *(unset)* | When `1`, allows local UI screenshots of the Pill window (using `dda-only` capture policy when native Liquid Glass is active). |
| `PILL_RUN_ORIGIN` | *(auto)* | Telemetry origin tag (`user`, `test`, etc.) used to keep test runs separated from user telemetry logs. |
| `PILL_GUEST_WORKER_ID` | *(unset)* | Identifier required to start the optional guest worker (`worker/main.py`). |
| `PILL_GUEST_SHARED_SECRET` | *(unset)* | 32+ character shared secret required to start the optional guest worker. |

See [docs/acceptance.md](docs/acceptance.md) for rollout gates and rollback commands.

---

## Project Structure

```text
voice-controlled-ai-assistant-for-windows/
├── AGENTS.md                  # Mandatory git workflow, pure-Gemini invariants, verification gates
├── start.bat / start.ps1      # Console-free launcher & content-hash rebuild script
├── bench.ps1                  # 10-task real Windows benchmark suite runner (real10 / browser / paint / replay)
├── backend/
│   ├── pyproject.toml         # Python >=3.11 deps (fastapi, uvicorn, google-genai, mss, pillow, pycaw, comtypes, psutil)
│   ├── app/
│   │   ├── main.py            # FastAPI + WebSocket control bridge (BRIDGE_VERSION = 1.14.0)
│   │   ├── auth_service.py    # v1beta ephemeral token minter & Voices API
│   │   ├── bridge_auth.py     # X-Pill-Capability, Host/Origin checks, atomic Windows DPAPI vault
│   │   ├── computer_use_agent.py  # Pinned gemini-3.5-flash-lite CU orchestrator + smart crop/zoom
│   │   ├── deep_thinker.py    # High-thinking delegated worker on gemini-3.5-flash-lite
│   │   ├── goal_verifier.py   # Explicit goal-level predicate & visual verification gate
│   │   ├── quick_reader.py    # Fast screen Q&A reader on gemini-3.5-flash-lite
│   │   ├── providers/         # generate_cu (PNG), interactions_cu, vision_tools, capabilities, retry
│   │   ├── router.py          # Execution route & surface isolation selector
│   │   ├── surfaces/          # browser, guest, host, registry abstractions
│   │   ├── effect_broker.py   # authorize_effect & direct-tool outcome reducer
│   │   ├── policy.py          # Pre-execution safety policy evaluation
│   │   ├── run_manager.py     # Single mutation lease & SQLite ActionLedger
│   │   ├── privacy_shield.py  # Pre-encode window/domain blocklist & UIA IsPassword masking
│   │   ├── screen_capture.py  # Persistent mss capture + DisplayFrameFence + diff-dedup + PrivacyShield
│   │   ├── screen_overlay.py  # Layered Win32 GDI/BGRA annotation & highlight overlay
│   │   ├── uia_inspector.py   # Native UIAutomationCore.dll COM inspector & invoker (+ structured_uia, uia_worker)
│   │   ├── app_catalog.py     # Universal Windows app discovery catalog & live window identity introspector
│   │   ├── win32_controller.py# DPI-aware Win32 mouse/keyboard/window/pycaw controller (UIPI + Fitts pacing)
│   │   ├── input_arbiter.py   # WH_MOUSE_LL/WH_KEYBOARD_LL preemption, Esc×2, Right Alt chords
│   │   ├── hotkeys.py         # Global Win32 Emergency Stop hotkey listener
│   │   ├── browser_ext_bridge.py  # Serialized, authenticated /ws/browser-ext RPC bridge
│   │   ├── memory_store.py    # SQLite WAL + FTS5 memory, preferences, bindings, playbooks & Zero-Secret Gate
│   │   ├── demo_recorder.py   # Teach-by-Demonstration & isolated agent-guided routine recorder/compiler
│   │   ├── routine_runner.py  # Deterministic <1s One-Voice routine executor with CU fallbacks
│   │   ├── experience_learner.py  # Error lessons, user corrections & verified playbook compilation
│   │   ├── voice_approval.py  # gemini-3.5-flash-lite approval classifier + negation guard
│   │   ├── session_logger.py  # Privacy-scrubbed Session Debug Flight Recorder & agent bundle formatter
│   │   ├── gemini_schema.py   # to_gemini_response_schema() sanitizer for Gemini v1 REST
│   │   ├── schemas.py         # Zero-Trust Pydantic v2 request/tool validators & hotkey normalization
│   │   └── trace.py           # Allowlisted rotating cu.jsonl telemetry (BUILD_ID = 1.14.0)
│   ├── scripts/cu_turn2_probe.py  # Live two-turn provider probe
│   └── tests/                 # 74 test suites: offline, regression (test_sol_regressions.py), & desktop tests
├── frontend/
│   ├── package.json           # React 19, Vite 6, Tailwind CSS 4, Zod, Vitest, Electron 45, electron-liquid-glass
│   ├── electron/              # main.cjs, preload.cjs, voice-approval*.ps1
│   ├── public/worklets/       # pcm-capture-processor.js, pcm-playback-processor.js
│   └── src/                   # App.tsx, PillWindow.tsx, components/ (PillBar, CommandSheet, AgentView, BrainTab, DebugLogPanel, MarkdownContent, SessionSteps, ...), lib/
├── extension/                 # MV3 Browser Companion (manifest.json v1.1.1, background.js, background.test.mjs, content.js, popup.*)
├── worker/                    # Optional authenticated Agent PC Guest Worker CLI
├── contracts/                 # JSON Schemas (control-v2, guest-v1, surface-events)
├── bench/                     # Local benchmark runner, real10 suite & baselines, fixtures & ink scorer
├── scripts/                   # install_shortcuts.ps1 / uninstall_shortcuts.ps1
└── docs/                      # acceptance.md, skydive-benchmarks.md, interview-prep/ (START-HERE.md, ROADMAP.md)
```

---

## HTTP & WebSocket API Overview

All endpoints except minimal `/api/health` and static asset serving require `X-Pill-Capability` and loopback `Host`/`Origin`:

- **Core & Auth:** `GET /api/health`, `POST /api/auth/ephemeral-token`, `POST /api/voices`, `GET/POST/DELETE /api/credentials` (`/status`)
- **Memory & Experience:** `GET/POST /api/preferences`, `GET/POST/DELETE /api/memory` (`/reset`, `/brief`), `GET/DELETE /api/lessons`, `PATCH /api/lessons/{id}`, `POST /api/lessons/analyze`, `POST /api/corrections`, `GET/DELETE /api/playbooks` (`/{id}/run`, `/{id}/promote`)
- **Apps & Bindings:** `GET /api/apps/catalog`, `GET /api/apps/search`, `POST /api/apps/rescan`, `POST /api/apps/catalog/{app_id}/pin`, `GET/POST/DELETE /api/app-bindings`
- **Teach Mode, Routines & Workflows:** `GET /api/teach/status`, `POST /api/teach/start`, `POST /api/teach/stop`, `POST /api/teach/cancel`, `GET/POST/DELETE /api/routines` (`/{id}/run`), `GET/POST/DELETE /api/workflows`
- **Session Flight Recorder & Debug:** `POST /api/debug/events`, `GET /api/debug/status`, `POST /api/debug/live-report`, `GET /api/debug/session-log`, `POST /api/debug/session-log/new`, `POST /api/debug/session-log/clear`
- **Privacy, Safety & Voice Approval:** `GET/POST /api/privacy`, `POST /api/voice-approval/classify`, `POST /api/emergency-stop`, `POST /api/emergency-stop/rearm`
- **App Inspection & Diagnostics:** `GET /api/app-cards`, `POST /api/app-cards/inspect`, `GET /api/diagnostics/rea`
- **Browser Companion Extension:** `GET /api/browser-ext/status`, `POST /api/browser-ext/rotate-token`, `WS /ws/browser-ext`
- **Control Channel:** `WS /ws/control` (control protocol `v:2` events, steering, heartbeats, confirmations)

---

## Verification & Benchmarks

Run all commands in Windows PowerShell from the repository root:

```powershell
# Backend offline suite
Push-Location backend; uv run --frozen pytest -q -m "not desktop" --ignore=tests/test_agent_browser.py; Pop-Location

# Sol regression gates (11/11 required)
Push-Location backend; uv run --frozen pytest -v tests/test_sol_regressions.py; Pop-Location

# Frontend typecheck, unit tests & production build
Push-Location frontend; pnpm run typecheck; pnpm run test; pnpm run build; Pop-Location

# Electron & MV3 extension syntax checks + extension unit tests
node --check frontend/electron/main.cjs
node --check frontend/electron/preload.cjs
Get-ChildItem extension/*.js | ForEach-Object { node --check $_.FullName }
node --test extension/background.test.mjs
```

### 10-Task Real Windows Benchmark Suite (`real10`)
`bench.ps1` runs 10 real Windows workflows (`bench/tasks_real10.json`: Notepad poem + UIA readback, Calculator math, YouTube search, Windows Settings URI, Paint house drawing, screen callout overlay, budget laptop research, side-by-side window snapping, file search + clipboard, and memory + screen read) and compares against `bench/baselines/real10_baseline.json`:

```powershell
# Offline contract benchmark with baseline comparison
.\bench.ps1

# Live desktop benchmarks (optional -Live for live Gemini inference, -Task T01 for a single task)
.\bench.ps1 -Desktop
.\bench.ps1 -Desktop -Live
```

### Local Computer-Use Benchmark Summary
From [docs/skydive-benchmarks.md](docs/skydive-benchmarks.md) (30 measured warm-browser trials on the local Friends review fixture, baseline `b2636d7`):

| Metric | Baseline | Improved executor |
| --- | ---: | ---: |
| Correct final states | 30/30 | 30/30 |
| Median task time | 1,057.56 ms | 542.46 ms (`-48.7%`) |
| 95th-percentile task time | 1,229.87 ms | 641.51 ms |
| Median DOM observation | 143.0 ms | 34.5 ms (`-75.9%`) |
| 95th-percentile DOM observation | 231.5 ms | 68.7 ms |

Reproduce locally:

```powershell
.\bench.ps1 -Suite browser -Desktop
# Or directly:
backend\.venv\Scripts\python.exe bench\run.py --suite browser --desktop --trials 30
```

---

## Release Highlights (`v1.0.1` → `v1.17.36`)

- **`v1.17.1`–`v1.17.36`** — Project rename to *Voice-Controlled AI Assistant for Windows* (`v1.17.36`), interview prep roadmap (`v1.17.35`), and comprehensive zero-trust, concurrency, privacy-boundary, GDI/pipe resource, and telemetry hardening across 30+ backend modules.
- **`v1.17.0`** — Isolated agent-guided routine recording harness with full step capture and verbatim replay (`demo_recorder.py`).
- **`v1.15.0`–`v1.16.0`** — Routine reliability, `capture_png_bytes` fix, truncated title matching, PAN redaction, and full codebase privacy/diagnostics audit.
- **`v1.14.0`–`v1.14.1`** — High-thinking `deep_think` worker on `gemini-3.5-flash-lite` (`ThinkingLevel.HIGH`) and clean Markdown rendering in chat/Deep Think cards.
- **`v1.12.0`–`v1.13.0`** — Redesigned Tray Dashboard UI & floating pill, scoped session reports, AUMID/PWA app launches, browser tab rescue, and dashboard capture masking.
- **`v1.11.0`–`v1.11.6`** — Unified Session Debug Flight Recorder (`session_logger.py`), one-click agent debug log copy, extension backoff/versioning/popup log export, and faster startup.
- **`v1.10.0`** — Ground-truth Windows App Catalog (`app_catalog.py`), visual Goal Verification Gate (`goal_verifier.py`), Teach-by-Demonstration mode (`demo_recorder.py`), and self-improving Brain tab.
- **`v1.7.0`–`v1.9.3`** — Independent fixed Tray Dashboard, native DXGI Liquid Glass pill (`@hicccc77/electron-liquid-glass`), and Full Auto / instant approval controls.
- **`v1.6.0`–`v1.6.3`** — 10-task real Windows benchmark suite (`bench.ps1` / `real10`) with baseline comparison and expanded hands-free voice approval phrases.
- **`v1.5.0`** — Skydive `DisplayFrameFence`, Windows UIPI elevation detection, Fitts-law cursor pacing, cached UIA inspection, and `MicPreBuffer`.
- **`v1.4.0`** — `Right Alt + ,` PTT hold, `Right Alt + .` session toggle, smart Mic/PTT button, and comfortable persistent multi-monitor window dragging.
- **`v1.3.0`–`v1.3.2`** — Voice-First Approval (`gemini-3.5-flash-lite` + negation guard), experiential playbooks/lessons, fail-closed `authorize_effect` on direct tools, and minimal unauthenticated `/api/health`.
- **`v1.1.0`–`v1.2.1`** — Screen Privacy Shield (UIA `IsPassword` + window/domain blocklist), MV3 Browser Companion Extension, Active-Window Smart Crop + 2× Click Zoom, One-Voice Routines, `to_gemini_response_schema()`, watchdog, tray autostart, and console-free shortcuts.
- **`v1.0.1`–`v1.0.2`** — Pinned `gemini-3.5-flash-lite` Computer Use, Turbo Speed Pack, independent UIA/browser mode, and resilient CU failover.

---

## Related Documentation

- [AGENTS.md](AGENTS.md) — Git branch/tag workflow, pure-Gemini & pinned-model invariants, and required verification gates.
- [docs/acceptance.md](docs/acceptance.md) — Rollout switches (`CU_PROVIDER`), feature flags, live two-turn probes, and emergency rollback protocol.
- [docs/skydive-benchmarks.md](docs/skydive-benchmarks.md) — Local warm-browser, geometry, and voice-approval benchmark methodology and results.
- [docs/interview-prep/START-HERE.md](docs/interview-prep/START-HERE.md) & [docs/interview-prep/ROADMAP.md](docs/interview-prep/ROADMAP.md) — Interactive project study tutor and 13-phase technical interview roadmap.
