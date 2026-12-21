# Gemini Live — Floating Pill (Windows)

Native always-on-top **floating Pill desktop app** (Electron + Chromium hardware echo cancellation) powered by **Gemini 4 Live (`v1beta`)** and a hidden local **Python Win32 + UI Automation bridge** (`127.0.0.1:8765`).

## Launch

Double-click **`start.bat`** (zero terminal window) or run:

```powershell
cd "c:\Users\nagga\Desktop\ai agent\test\gemini-live-windows"
.\start.ps1
```

A compact **floating Pill** appears at the top-center of your screen:
- Click **`Add API key`** (or expand arrow) → **Setup** → paste your Google AI Studio API key → **Verify**.
- Press **Play** on the Pill to start talking immediately (`Snap` 280 ms VAD + `Fast` mode with `BLOCKING` tools by default).
- Drag the Pill anywhere, or dock it **Top / Bottom** from Setup.
- Right-click the **System Tray icon** to show/hide, reset position, trigger Emergency Stop, or Quit.

## Global Hotkeys

- **`Ctrl + Shift + Space`** — Toggle mic mute / talk from any app
- **`Ctrl + Shift + L`** — Expand / collapse Command Sheet (or show Pill if hidden)
- **`Ctrl + Alt + Backspace`** — Emergency Stop (halts automation, releases modifiers, ends session)

## Architecture

- **Floating Pill Shell (`frontend/electron/main.cjs`)**: Frameless, transparent, always-on-top `BrowserWindow` (`backgroundThrottling: false`) that spawns the Python Win32 bridge hidden, loads `frontend/dist` from single origin `http://127.0.0.1:8765`, auto-grants mic access, and kills the backend cleanly on Quit.
- **Ultra-Low-Latency Audio & Turn Engine**: Hardware-AEC 16 kHz capture / 24 kHz ring-buffer playback AudioWorklets, `requestAnimationFrame`-driven equalizer (0 React re-renders during speech), parallel `Promise.all([audio.start(), mintToken()])` connect, `automaticActivityDetection` (`Snap 280ms` / `Balanced 450ms` / `Patient 800ms`), and `BLOCKING` tools in Fast mode (`NON_BLOCKING` in reasoning modes).
- **Win32 + UI Automation Bridge (`backend/`)**:
  - `uia_inspector.py`: Native `UIAutomationCore.dll` COM inspector & direct invoker (`inspect_ui`, `click_ui_element`) — exact button/tab/input targeting with zero blind pixel guessing.
  - `screen_capture.py`: Persistent `mss.MSS()` + warmed-up `libjpeg` + zero-copy `reduce(2)` (**~26 ms** per 960×540 frame) with luminance diff-deduplication.
  - `win32_controller.py`: Fixed `pycaw 2026` `.EndpointVolume` caching, `launch_app(..., wait_for_window=True)` auto-focus, `keyboard_type(..., clear_first=True)`, Per-Monitor V2 DPI awareness, and `SetCursorPos` exact clicks.

## Verify

```powershell
# Backend tests (10/10)
cd backend && uv run pytest -v

# Frontend typecheck, tests & production build
cd ..\frontend && pnpm run typecheck && pnpm run test && pnpm run build
```
