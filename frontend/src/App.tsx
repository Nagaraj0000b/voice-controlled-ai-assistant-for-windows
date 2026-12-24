/**
 * Root Floating Pill application (v0.3 daily driver).
 * Defaults to `gemini-live-1`, shows live active tool verbs on the Pill bar,
 * supports multi-browser URLs, taskbar/hover UIA, and click-through drawing.
 */

import { Activity, startTransition, useCallback, useEffect, useRef, useState } from 'react';
import type { PillAction, PillMeter, WindowVisibility } from './types/electron';
import { ApprovalStrip } from './components/ApprovalStrip';
import { CommandSheet, type SheetTab } from './components/CommandSheet';
import { PillBar } from './components/PillBar';
import { SessionSteps } from './components/SessionSteps';
import { buildLiveReport, copyLiveReport, saveLiveReport, type LiveBackendReport } from './lib/liveReport';
import { Copy, PanelTop, Minus, Mic, MicOff, Monitor, OctagonAlert } from 'lucide-react';
import { LiveAudioEngine, MicPreBuffer } from './lib/audioEngine';
import {
  WindowsBridgeClient,
  type MonitorInfo,
  type ScreenFrameEvent,
  type VoicePreset,
  type WindowInfo,
} from './lib/bridgeClient';
import {
  GeminiLiveController,
  type ConnectionState,
  type ParsedToolCall,
  type ReasoningLevel,
  type VadSpeed,
} from './lib/geminiLiveClient';
import {
  classifyToolRisk,
  formatToolVerb,
  validateToolArgs,
  type SafetyMode,
} from './lib/toolSchemas';
import { RunStore } from './lib/runStore';
import { CursorStore, type SurfaceBindingState, type VirtualCursorState } from './lib/cursorStore';
import {
  copyTextWithFallback,
  downloadDebugReport,
  sessionDebugLog,
  type DebugBundleOptions,
} from './lib/sessionDebugLog';
import {
  VoiceApprovalController,
  classifyTypedApprovalText,
  formatSpokenApprovalPrompt,
} from './lib/voiceApproval';
import type {
  AppBinding,
  BrowserExtStatus,
  CanonicalRunTrace,
  ErrorLesson,
  FeedItem,
  InstalledAppEntry,
  LatencyMetrics,
  LogAnalysisSummary,
  MemoryItem,
  MemoryResetScope,
  MemoryStats,
  PendingApproval,
  Playbook,
  ReaToolStatus,
  Routine,
  RoutineStep,
  SessionTelemetry,
  TeachTaskStatus,
  UserPreemptState,
  UserPreferences,
  VoiceApprovalStatus,
  WorkflowMacro,
} from './types/app';

const DEFAULT_PREFERENCES: UserPreferences = {
  language_mode: 'auto',
  preferred_language_code: 'en-US',
  preferred_language_label: 'English (US)',
  custom_instructions: '',
  action_speed: 'balanced',
  keep_focus_mode: 'automatic',
  preferred_browser: 'default',
  show_ghost_cursor: true,
  overlay_bg_color: '#111827',
  overlay_text_color: '#F9FAFB',
  overlay_accent_color: '#22D3EE',
  session_budget_usd: 0,
};

const DEFAULT_WORKFLOWS: WorkflowMacro[] = [
  { id: 'builtin_summarize_screen', label: 'Summarize Screen', icon: 'scan', prompt: 'Summarize what is currently on my screen using quick_read_screen.', tool_shortcut: 'quick_read_screen', builtin: true },
  { id: 'builtin_inspect_app', label: 'Inspect App UI', icon: 'zap', prompt: 'Inspect the active app capabilities and shortcuts using inspect_app_capabilities.', tool_shortcut: 'inspect_app_capabilities', builtin: true },
  { id: 'builtin_organize_windows', label: 'Organize Windows', icon: 'layout', prompt: 'Organize my open windows side by side.', tool_shortcut: 'organize_windows', builtin: true },
  { id: 'builtin_agent_browser', label: 'Agent Browser', icon: 'browser', prompt: 'Open Agent Browser view.', tool_shortcut: 'open_agent_tab', builtin: true },
  { id: 'builtin_settings', label: 'Settings', icon: 'settings', prompt: 'Open Windows Settings using open_windows_setting.', tool_shortcut: 'open_windows_setting', builtin: true },
];

const EMPTY_TELEMETRY: SessionTelemetry = {
  totalInputTokens: 0,
  totalCachedTokens: 0,
  totalOutputTokens: 0,
  totalThinkingTokens: 0,
  lastCaptureMs: null,
  lastInferenceMs: null,
  lastInjectMs: null,
  lastModel: 'gemini-3.5-flash-lite',
  lastThinkingLevel: 'low',
  lastSource: null,
  turns: 0,
};

const STORAGE_KEY_API = 'gemini_live_win_api_key';
const STORAGE_KEY_REMEMBER = 'gemini_live_win_remember_key';
const STORAGE_KEY_DOCK = 'gemini_live_win_dock';
const STORAGE_KEY_MODEL = 'gemini_live_win_model';
const STORAGE_KEY_CU_MODEL = 'gemini_live_win_cu_model_v2';
const STORAGE_KEY_TRIGGER_MODE = 'gemini_live_win_trigger_mode';
const STORAGE_KEY_SAFETY_MODE = 'gemini_live_win_safety_mode';

const DEFAULT_VOICES: VoicePreset[] = [
  { name: 'Puck', label: 'Puck', description: 'Crisp, conversational' },
  { name: 'Zephyr', label: 'Zephyr', description: 'Bright, clear' },
  { name: 'Kore', label: 'Kore', description: 'Calm, natural' },
  { name: 'Charon', label: 'Charon', description: 'Steady, deep' },
  { name: 'Fenrir', label: 'Fenrir', description: 'Warm, expressive' },
  { name: 'Aoede', label: 'Aoede', description: 'Smooth, friendly' },
  { name: 'Leda', label: 'Leda', description: 'Poised, articulate' },
  { name: 'Orus', label: 'Orus', description: 'Direct, grounded' },
];

function nowTimeLabel(): string {
  return new Date().toLocaleTimeString([], {
    hour12: false,
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
}

export function App() {
  const isElectron = Boolean(window.pillBridge?.isElectron);

  const [expanded, setExpanded] = useState(!isElectron);
  const [activeTab, setActiveTab] = useState<SheetTab>('chat');
  const [selectedStepRun, setSelectedStepRun] = useState<string | null>(null);
  const [reportNotice, setReportNotice] = useState('');
  const [reportBusy, setReportBusy] = useState(false);
  const [pendingReport, setPendingReport] = useState<{content: string; id: string} | null>(null);
  const [visibility, setVisibility] = useState<WindowVisibility>({ dashboard: !isElectron, pill: false });
  const visibleTabRef = useRef<SheetTab | null>(null);
  visibleTabRef.current = visibility.dashboard ? activeTab : null;
  const [dockPosition, setDockPosition] = useState<'top' | 'bottom'>(() => {
    try {
      return localStorage.getItem(STORAGE_KEY_DOCK) === 'bottom' ? 'bottom' : 'top';
    } catch {
      return 'top';
    }
  });

  const [rememberKey, setRememberKey] = useState<boolean>(() => {
    try {
      return localStorage.getItem(STORAGE_KEY_REMEMBER) === 'true';
    } catch {
      return false;
    }
  });
  const [apiKey, setApiKey] = useState<string>(() => {
    try {
      return localStorage.getItem(STORAGE_KEY_REMEMBER) === 'true'
        ? localStorage.getItem(STORAGE_KEY_API) ?? ''
        : '';
    } catch {
      return '';
    }
  });
  const [useEphemeralTokens, setUseEphemeralTokens] = useState(true);
  const [keyStatus, setKeyStatus] = useState<'idle' | 'verifying' | 'valid' | 'invalid'>('idle');
  const [keyStatusMessage, setKeyStatusMessage] = useState('');

  // Latest production Live model `gemini-live-1` (released Dec 16, 2026) default!
  const [model, setModel] = useState<string>(() => {
    try {
      return localStorage.getItem(STORAGE_KEY_MODEL) || 'gemini-live-1';
    } catch {
      return 'gemini-live-1';
    }
  });
  const [computerUseModel, setComputerUseModel] = useState<string>('gemini-3.5-flash-lite');
  const [cuProvider, setCuProvider] = useState<'generate' | 'generate_ref' | 'interactions' | 'vision'>('generate');
  const [cuSpeedMode, setCuSpeedMode] = useState<'turbo' | 'balanced' | 'precise'>('turbo');
  const [allowServerStorage, setAllowServerStorage] = useState(false);
  const [credentialId, setCredentialId] = useState<string | null>(null);
  const [telemetry, setTelemetry] = useState<SessionTelemetry>(EMPTY_TELEMETRY);
  const [workflows, setWorkflows] = useState<WorkflowMacro[]>(DEFAULT_WORKFLOWS);
  const [agentBrowserAvailable, setAgentBrowserAvailable] = useState(false);
  const [surfaceState, setSurfaceState] = useState<SurfaceBindingState | null>(null);
  const [cursorState, setCursorState] = useState<VirtualCursorState | null>(null);
  const [agentPreviewBase64, setAgentPreviewBase64] = useState<string | null>(null);
  const [agentPreviewFrameId, setAgentPreviewFrameId] = useState<string | null>(null);
  const [agentLastEffect, setAgentLastEffect] = useState<string | null>(null);
  const [reasoningLevel, setReasoningLevel] = useState<ReasoningLevel>('minimal');
  const [vadSpeed, setVadSpeed] = useState<VadSpeed>('snap');
  const [voices, setVoices] = useState<VoicePreset[]>(DEFAULT_VOICES);
  const [selectedVoice, setSelectedVoice] = useState('Puck');
  const [triggerMode, setTriggerMode] = useState<'vad' | 'ptt'>(() => {
    try {
      return localStorage.getItem(STORAGE_KEY_TRIGGER_MODE) === 'ptt' ? 'ptt' : 'vad';
    } catch {
      return 'vad';
    }
  });
  const [pttActive, setPttActive] = useState(false);
  const [enableGoogleSearch, setEnableGoogleSearch] = useState(false);

  const [monitors, setMonitors] = useState<MonitorInfo[]>([]);
  const [selectedMonitor, setSelectedMonitor] = useState(1);
  const [screenStreamActive, setScreenStreamActive] = useState(false);
  const [screenFps, setScreenFps] = useState(1);
  const [proactiveVideo, setProactiveVideo] = useState(false);
  const [latestFrameBase64, setLatestFrameBase64] = useState<string | null>(null);
  const screenPreviewRef = useRef<{ base64: string | null; captureMs: number | null }>({ base64: null, captureMs: null });
  const [uiaElements, setUiaElements] = useState<
    Array<{ name: string; type: string; source?: string; x: number; y: number }>
  >([]);
  const [windows, setWindows] = useState<WindowInfo[]>([]);
  const [volumePercent, setVolumePercent] = useState<number | null>(null);
  const [isMuted, setIsMuted] = useState<boolean | null>(null);

  const [safetyMode, setSafetyMode] = useState<SafetyMode>(() => {
    try {
      const saved = localStorage.getItem(STORAGE_KEY_SAFETY_MODE);
      if (saved === 'tiered' || saved === 'auto' || saved === 'confirm_all') {
        return saved;
      }
      return 'auto';
    } catch {
      return 'auto';
    }
  });
  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY_SAFETY_MODE, safetyMode);
    } catch {
      // Ignore storage write failures in restricted environments.
    }
  }, [safetyMode]);
  const [bridgeConnected, setBridgeConnected] = useState(false);
  const [connectionState, setConnectionState] = useState<ConnectionState>('idle');
  const startingSessionRef = useRef(false);
  const [credentialsReady, setCredentialsReady] = useState(false);
  const [connectionError, setConnectionError] = useState<string | null>(null);
  const [interactionStatus, setInteractionStatus] = useState('IDLE');
  const [activeToolVerb, setActiveToolVerb] = useState<string | null>(null);
  const [computerUseActive, setComputerUseActive] = useState(false);
  const [emergencyStopped, setEmergencyStopped] = useState(false);
  const [micMuted, setMicMuted] = useState(false);

  const [metrics, setMetrics] = useState<LatencyMetrics>({
    connectMs: null,
    ttfaMs: null,
    lastToolMs: null,
    lastCaptureMs: null,
    cachedTokens: null,
    totalTokens: null,
  });

  const [feed, setFeed] = useState<FeedItem[]>([]);
  const [pendingApprovals, setPendingApprovals] = useState<PendingApproval[]>([]);
  const [preferences, setPreferences] = useState<UserPreferences>(DEFAULT_PREFERENCES);
  const [memoryItems, setMemoryItems] = useState<MemoryItem[]>([]);
  const [memoryStats, setMemoryStats] = useState<MemoryStats>({ total: 0 });
  const [appBindings, setAppBindings] = useState<AppBinding[]>([]);
  const [installedApps, setInstalledApps] = useState<InstalledAppEntry[]>([]);
  const [errorLessons, setErrorLessons] = useState<ErrorLesson[]>([]);
  const [logAnalysis, setLogAnalysis] = useState<LogAnalysisSummary | null>(null);
  const [playbooks, setPlaybooks] = useState<Playbook[]>([]);
  const [teachStatus, setTeachStatus] = useState<TeachTaskStatus>({
    recording: false,
    session_id: '',
    task_name: '',
    step_count: 0,
    elapsed_s: 0,
  });
  const [voiceApprovalStatus, setVoiceApprovalStatus] = useState<VoiceApprovalStatus | null>(null);
  const [reaTools, setReaTools] = useState<ReaToolStatus | null>(null);
  const [browserExtStatus, setBrowserExtStatus] = useState<BrowserExtStatus | null>(null);
  const [routines, setRoutines] = useState<Routine[]>([]);
  const [autostartEnabled, setAutostartEnabled] = useState(false);
  const [debugMeta, setDebugMeta] = useState<{
    sessionId: string | null;
    eventCount: number;
    errorCount: number;
    warnCount: number;
    loggingHealthy: boolean;
  }>({
    sessionId: null,
    eventCount: 0,
    errorCount: 0,
    warnCount: 0,
    loggingHealthy: true,
  });
  const [preemptState, setPreemptState] = useState<UserPreemptState>({
    preempted: false,
    trigger: null,
    requiresExplicitResume: false,
  });
  const [textDraft, setTextDraft] = useState('');
  const [textInputFocusNonce, setTextInputFocusNonce] = useState(0);
  const [budgetToast, setBudgetToast] = useState<{ pct: number; costUsd: number; needsConfirm: boolean } | null>(null);
  const lastBudgetMilestoneRef = useRef(0);
  const activeCuRunRef = useRef<{ runId: string; revision: number } | null>(null);
  const activeAutomationRequestRef = useRef<string | null>(null);
  const preferencesRef = useRef(preferences);
  preferencesRef.current = preferences;
  const memoryItemsRef = useRef(memoryItems);
  memoryItemsRef.current = memoryItems;
  const feedRef = useRef(feed);
  feedRef.current = feed;
  const modelRef = useRef(model);
  modelRef.current = model;
  const connectionErrorRef = useRef(connectionError);
  connectionErrorRef.current = connectionError;
  const telemetryRef = useRef(telemetry);
  telemetryRef.current = telemetry;
  const metricsRef = useRef(metrics);
  metricsRef.current = metrics;
  const triggerModeRef = useRef(triggerMode);
  triggerModeRef.current = triggerMode;
  const bridgeConnectedRef = useRef(bridgeConnected);
  bridgeConnectedRef.current = bridgeConnected;
  const emergencyStoppedRef = useRef(emergencyStopped);
  emergencyStoppedRef.current = emergencyStopped;
  const preemptStateRef = useRef(preemptState);
  preemptStateRef.current = preemptState;
  const lastTranscriptTurnRef = useRef<{ kind: 'user' | 'model'; text: string } | null>(null);

  const micRmsRef = useRef(0);
  const micPreBufferRef = useRef(new MicPreBuffer(3));
  const speakerRmsRef = useRef(0);
  const isSpeakingRef = useRef(false);

  const safetyModeRef = useRef(safetyMode);
  safetyModeRef.current = safetyMode;
  const micMutedRef = useRef(micMuted);
  micMutedRef.current = micMuted;
  const pttActiveRef = useRef(pttActive);
  pttActiveRef.current = pttActive;
  const pttStartedSessionRef = useRef(false);
  const connectionStateRef = useRef<ConnectionState>(connectionState);
  connectionStateRef.current = connectionState;
  const handleStartSessionRef = useRef<(opts?: { startMuted?: boolean }) => Promise<void>>(async () => {});
  const handleStartStopRef = useRef<() => void>(() => {});
  const computerUseActiveRef = useRef(computerUseActive);
  computerUseActiveRef.current = computerUseActive;
  const cuSpeechHoldUntilRef = useRef(0);
  const selectedMonitorRef = useRef(selectedMonitor);
  selectedMonitorRef.current = selectedMonitor;
  const screenFpsRef = useRef(screenFps);
  screenFpsRef.current = screenFps;
  const windowsRef = useRef(windows);
  windowsRef.current = windows;
  const volumeRef = useRef(volumePercent);
  volumeRef.current = volumePercent;
  const apiKeyRef = useRef(apiKey);
  apiKeyRef.current = apiKey;
  const computerUseModelRef = useRef(computerUseModel);
  computerUseModelRef.current = computerUseModel;
  const cuProviderRef = useRef(cuProvider);
  cuProviderRef.current = cuProvider;
  const cuSpeedModeRef = useRef(cuSpeedMode);
  cuSpeedModeRef.current = cuSpeedMode;
  const allowServerStorageRef = useRef(allowServerStorage);
  allowServerStorageRef.current = allowServerStorage;
  const credentialIdRef = useRef(credentialId);
  credentialIdRef.current = credentialId;

  const runStoreRef = useRef<RunStore>(new RunStore());
  const cursorStoreRef = useRef<CursorStore>(new CursorStore());
  const approvalResolversRef = useRef<Map<string, (approved: boolean) => void>>(new Map());
  const activeVoiceApprovalRef = useRef<string | null>(null);
  const voiceApprovalCtrlRef = useRef<VoiceApprovalController | null>(null);
  const cancelledCallsRef = useRef<Set<string>>(new Set());
  const liveCallByRequestIdRef = useRef<Map<string, string>>(new Map());
  const requestIdByLiveCallRef = useRef<Map<string, string>>(new Map());
  const requestIdByConfirmIdRef = useRef<Map<string, string>>(new Map());
  const preemptApprovalIdRef = useRef<string | null>(null);
  const activeApprovalRef = useRef<PendingApproval | null>(null);

  const bridgeRef = useRef<WindowsBridgeClient | null>(null);
  const geminiRef = useRef<GeminiLiveController | null>(null);
  const audioRef = useRef<LiveAudioEngine | null>(null);

  useEffect(() => {
    const bridge = window.pillBridge;
    if (!bridge) return;
    let active = true;
    let receivedEvent = false;
    const update = (next: WindowVisibility) => {
      if (active) setVisibility((previous) => previous.dashboard === next.dashboard && previous.pill === next.pill ? previous : next);
    };
    const unsubscribe = bridge.onWindowVisibility((next) => { receivedEvent = true; update(next); });
    void bridge.getWindowVisibility().then((next) => { if (!receivedEvent) update(next); }).catch(() => {});
    return () => { active = false; unsubscribe(); };
  }, []);

  const updateScreenPreview = useCallback((base64: string, captureMs?: number) => {
    screenPreviewRef.current = { base64, captureMs: captureMs ?? screenPreviewRef.current.captureMs };
    if (visibleTabRef.current !== 'vision') return;
    startTransition(() => {
      setLatestFrameBase64(base64);
      if (captureMs !== undefined) setMetrics((previous) => previous.lastCaptureMs === captureMs ? previous : { ...previous, lastCaptureMs: captureMs });
    });
  }, []);

  useEffect(() => {
    if (!visibility.dashboard) return;
    if (activeTab === 'vision') {
      const { base64, captureMs } = screenPreviewRef.current;
      setLatestFrameBase64(base64);
      setMetrics((previous) => previous.lastCaptureMs === captureMs ? previous : { ...previous, lastCaptureMs: captureMs });
    }
    if (activeTab === 'agent') {
      const preview = cursorStoreRef.current.getPreviewFrame();
      setAgentPreviewBase64(preview.base64);
      setAgentPreviewFrameId(preview.frameId);
      setCursorState(cursorStoreRef.current.getCursor());
    }
  }, [activeTab, visibility.dashboard]);

  useEffect(() => {
    void window.pillBridge?.setAlertMode(pendingApprovals.length > 0);
  }, [pendingApprovals.length]);

  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY_DOCK, dockPosition);
    } catch {}
    void window.pillBridge?.setDock(dockPosition);
  }, [dockPosition]);

  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY_MODEL, model);
    } catch {}
  }, [model]);

  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY_CU_MODEL, computerUseModel);
    } catch {}
  }, [computerUseModel]);

  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY_TRIGGER_MODE, triggerMode);
    } catch {}
  }, [triggerMode]);

  // Migrate key securely into backend DPAPI/memory vault and remove plaintext localStorage once verified
  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY_REMEMBER, String(rememberKey));
    } catch {}
    if (!bridgeConnected || !apiKey.trim() || apiKey.trim().length < 8) return;
    const t = window.setTimeout(() => {
      void bridgeRef.current
        ?.storeCredential(apiKey.trim(), rememberKey)
        .then((res) => {
          setCredentialId(res.credential_id);
          // Clear legacy plaintext localStorage entry once DPAPI vault save is verified!
          if (res.remembered) {
            try {
              localStorage.removeItem(STORAGE_KEY_API);
            } catch {}
          }
        })
        .catch(() => undefined);
    }, 350);
    return () => window.clearTimeout(t);
  }, [rememberKey, apiKey, bridgeConnected]);

  const appendTranscriptChunk = useCallback((kind: 'user' | 'model', chunk: string) => {
    const activeTurn = lastTranscriptTurnRef.current;
    if (activeTurn && activeTurn.kind === kind) {
      activeTurn.text = `${activeTurn.text}${chunk}`;
    } else {
      if (activeTurn && activeTurn.text.trim()) {
        sessionDebugLog.record('live', 'info', 'transcript', {
          role: activeTurn.kind,
          text: activeTurn.text,
        });
      }
      lastTranscriptTurnRef.current = { kind, text: chunk };
    }
    setFeed((prev) => {
      const last = prev[prev.length - 1];
      if (last && last.kind === kind) {
        const next = [...prev];
        next[next.length - 1] = { ...last, text: `${last.text}${chunk}`, timestamp: nowTimeLabel() };
        return next;
      }
      return [
        ...prev.slice(-120),
        { id: `${kind}_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`, kind, text: chunk, timestamp: nowTimeLabel() },
      ];
    });
  }, []);

  const flushActiveTranscriptTurn = useCallback(() => {
    const pending = lastTranscriptTurnRef.current;
    if (pending && pending.text.trim()) {
      sessionDebugLog.record('live', 'info', 'transcript', {
        role: pending.kind,
        text: pending.text,
      });
    }
    lastTranscriptTurnRef.current = null;
  }, []);

  const appendSystemNotice = useCallback((text: string) => {
    sessionDebugLog.record('frontend', 'info', 'system_notice', { text });
    setFeed((prev) => [
      ...prev.slice(-120),
      { id: `sys_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`, kind: 'system', text, timestamp: nowTimeLabel() },
    ]);
  }, []);

  const updateToolCard = useCallback((callId: string, patch: Partial<Extract<FeedItem, { kind: 'tool' }>>) => {
    setFeed((prev) =>
      prev.map((item) => (item.kind === 'tool' && item.callId === callId ? { ...item, ...patch } : item))
    );
  }, []);

  const handleEmergencyStop = useCallback(() => {
    flushActiveTranscriptTurn();
    sessionDebugLog.record('live', 'warn', 'emergency_stop');
    activeAutomationRequestRef.current = null;
    setEmergencyStopped(true);
    setActiveToolVerb(null);
    setComputerUseActive(false);
    bridgeRef.current?.cancelComputerUse();
    bridgeRef.current?.triggerEmergencyStop();
    setScreenStreamActive(false);

    for (const [callId, resolve] of approvalResolversRef.current.entries()) {
      cancelledCallsRef.current.add(callId);
      resolve(false);
    }
    approvalResolversRef.current.clear();
    setPendingApprovals([]);

    audioRef.current?.flushPlayback();
    micPreBufferRef.current.clear();
    void audioRef.current?.stop();
    geminiRef.current?.disconnect();
    pttActiveRef.current = false;
    pttStartedSessionRef.current = false;
    setPttActive(false);
    setMicMuted(true);
    micRmsRef.current = 0;
    speakerRmsRef.current = 0;
    isSpeakingRef.current = false;
    appendSystemNotice('Emergency stop');
    sessionDebugLog.endLiveSession();
  }, [appendSystemNotice, flushActiveTranscriptTurn]);

  const handleToggleMute = useCallback(() => {
    setMicMuted((prev) => {
      const next = !prev;
      audioRef.current?.setMuted(next);
      if (next) {
        micPreBufferRef.current.clear();
        geminiRef.current?.sendAudioStreamEnd();
      }
      return next;
    });
  }, []);

  /**
   * Activate Push-to-Talk while `Right Alt + ,` or the Pill Mic button is held.
   * Auto-starts a Live session with mic open if currently idle.
   */
  const handlePttDown = useCallback(() => {
    if (pttActiveRef.current) return;
    pttActiveRef.current = true;
    setPttActive(true);
    const st = connectionStateRef.current;
    if (st === 'idle' || st === 'error') {
      pttStartedSessionRef.current = true;
      void handleStartSessionRef.current({ startMuted: false });
      return;
    }
    if (st === 'live' || st === 'resuming') {
      setMicMuted(false);
      audioRef.current?.setMuted(false);
    }
  }, []);

  /**
   * Release Push-to-Talk: mute mic and flush `audioStreamEnd` while keeping the session warm.
   */
  const handlePttUp = useCallback(() => {
    if (!pttActiveRef.current) return;
    pttActiveRef.current = false;
    setPttActive(false);
    setMicMuted(true);
    audioRef.current?.setMuted(true);
    micPreBufferRef.current.clear();
    geminiRef.current?.sendAudioStreamEnd();
  }, []);

  const revealPanel = useCallback(
    (tab?: SheetTab) => {
      if (tab) setActiveTab(tab);
      if (isElectron) {
        void window.pillBridge?.openDashboard();
      } else {
        setExpanded(true);
      }
    },
    [isElectron]
  );

  const handleToggleVoiceText = useCallback(() => {
    revealPanel('chat');
    setMicMuted((prev) => {
      const next = !prev;
      audioRef.current?.setMuted(next);
      if (next) {
        geminiRef.current?.sendAudioStreamEnd();
        setTextInputFocusNonce((n) => n + 1);
      }
      return next;
    });
  }, [revealPanel]);

  // Build compact memory snippet from top stored preferences/facts for Live context
  const buildLiveMemorySnippet = useCallback((items: MemoryItem[]): string => {
    if (!items.length) return '';
    return items
      .slice(0, 6)
      .map((it) => `- (${it.category.toUpperCase()}${it.app_process ? ` [${it.app_process}]` : ''}) ${it.title}: ${it.content.slice(0, 180)}`)
      .join('\n')
      .slice(0, 1200);
  }, []);

  const refreshMemoryList = useCallback((q?: string) => {
    void bridgeRef.current?.listMemory({ q, limit: 30 }).then((res) => {
      setMemoryItems(res.items);
      setMemoryStats(res.stats);
      if (!q) {
        void bridgeRef.current?.listAppBindings(50).then((bs) => setAppBindings(bs));
        void bridgeRef.current?.listInstalledApps().then((apps) => setInstalledApps(apps));
        void bridgeRef.current?.listErrorLessons(30).then((ls) => setErrorLessons(ls));
        void bridgeRef.current?.listPlaybooks(30).then((pbs) => setPlaybooks(pbs));
        if (geminiRef.current?.isActive()) {
          const activeWin = windowsRef.current.find((w) => w.is_active);
          void bridgeRef.current
            ?.getMemoryBrief({ q: '', appProcess: activeWin?.process_name })
            .then((b) => {
              const ctx = b.brief || buildLiveMemorySnippet(res.items);
              geminiRef.current?.refreshSessionContext({ memoryContext: ctx });
            });
        }
      }
    });
  }, [buildLiveMemorySnippet]);

  // Silently sync foreground window/tab changes into Gemini Live mid-session (debounced 1.5s)
  // so commands like "search on this tab" or "do X in this app" always know what is on screen.
  const lastSyncedWinKeyRef = useRef<string>('');
  useEffect(() => {
    if (connectionState !== 'live' && connectionState !== 'resuming') return;
    const activeWin = windows.find((w) => w.is_active);
    const key = activeWin ? `${activeWin.hwnd}:${activeWin.title}` : 'none';
    if (key === lastSyncedWinKeyRef.current) return;
    const timer = window.setTimeout(() => {
      lastSyncedWinKeyRef.current = key;
      const openTitles = windows
        .slice(0, 6)
        .map((w) => `${w.title} (${w.process_name})`)
        .join(', ');
      const desktopCtx = [
        activeWin ? `Active: "${activeWin.title}" (${activeWin.process_name})` : 'No active window',
        openTitles ? `Open: [${openTitles}]` : null,
        volumeRef.current !== null ? `Volume: ${volumeRef.current}%` : null,
      ]
        .filter(Boolean)
        .join(' | ');
      if (activeWin?.process_name && bridgeRef.current?.isConnected()) {
        void bridgeRef.current.getMemoryBrief({ appProcess: activeWin.process_name }).then((b) => {
          geminiRef.current?.refreshSessionContext({
            initialDesktopContext: desktopCtx,
            ...(b.brief ? { memoryContext: b.brief } : {}),
          });
        });
      } else {
        geminiRef.current?.refreshSessionContext({ initialDesktopContext: desktopCtx });
      }
    }, 1500);
    return () => window.clearTimeout(timer);
  }, [windows, connectionState]);

  const handleUpdatePreferences = useCallback(
    (patch: Partial<UserPreferences>) => {
      setPreferences((prev) => {
        const merged = { ...prev, ...patch };
        geminiRef.current?.refreshSessionContext({
          languageMode: merged.language_mode,
          preferredLanguageCode: merged.preferred_language_code,
          preferredLanguageLabel: merged.preferred_language_label,
          customInstructions: merged.custom_instructions,
        });
        return merged;
      });
      void bridgeRef.current
        ?.updatePreferences(patch)
        .then((saved) => {
          setPreferences(saved);
          refreshMemoryList();
        })
        .catch((err) => appendSystemNotice(err instanceof Error ? err.message : String(err)));
    },
    [appendSystemNotice, refreshMemoryList]
  );

  // Soft session budget milestones (10 / 25 / 50 / 75 / 90%) — non-blocking 20s toast + >=50% confirm option
  useEffect(() => {
    const budget = preferences.session_budget_usd;
    if (!budget || budget <= 0) return;
    const estCost =
      (telemetry.totalInputTokens * 0.25 + telemetry.totalOutputTokens * 1.5 - telemetry.totalCachedTokens * 0.18) /
      1_000_000;
    const safeCost = Math.max(0, estCost);
    const pct = Math.floor((safeCost / budget) * 100);
    const milestones = [10, 25, 50, 75, 90];
    const hit = [...milestones].reverse().find((m) => pct >= m && m > lastBudgetMilestoneRef.current);
    if (hit) {
      lastBudgetMilestoneRef.current = hit;
      const shouldPromptBudget = hit >= 50 && safetyModeRef.current !== 'auto';
      setBudgetToast({ pct: hit, costUsd: safeCost, needsConfirm: shouldPromptBudget });
      if (shouldPromptBudget) {
        const budgetCallId = `budget_${hit}_${Date.now()}`;
        const budgetTimer = window.setTimeout(() => {
          const r = approvalResolversRef.current.get(budgetCallId);
          if (r) {
            approvalResolversRef.current.delete(budgetCallId);
            r(false);
          }
        }, 45_000);
        approvalResolversRef.current.set(budgetCallId, (approved) => {
          window.clearTimeout(budgetTimer);
          setPendingApprovals((prev) => prev.filter((p) => p.callId !== budgetCallId));
          setBudgetToast(null);
          if (!approved) {
            bridgeRef.current?.cancelComputerUse({ reason: 'budget_pause' });
            setComputerUseActive(false);
            appendSystemNotice('Paused task at session budget checkpoint.');
          } else {
            appendSystemNotice(`Continuing session past ${hit}% budget checkpoint.`);
          }
        });
        setPendingApprovals((prev) => [
          ...prev,
          {
            callId: budgetCallId,
            toolName: 'budget_confirm',
            kind: 'budget',
            approveHint: 'Continue',
            denyHint: 'Pause',
            args: { pct: hit, reason: `Session budget ${hit}%` },
            risk: 'safe',
            createdAt: Date.now(),
          },
        ]);
        return;
      }
      const timer = window.setTimeout(() => setBudgetToast(null), 20_000);
      return () => window.clearTimeout(timer);
    }
  }, [
    telemetry.totalInputTokens,
    telemetry.totalOutputTokens,
    telemetry.totalCachedTokens,
    preferences.session_budget_usd,
  ]);

  // Browser-mode Ctrl+D fallback when not running inside Electron
  useEffect(() => {
    if (isElectron) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.ctrlKey && !e.shiftKey && !e.altKey && !e.metaKey && e.key.toLowerCase() === 'd') {
        e.preventDefault();
        handleToggleVoiceText();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [isElectron, handleToggleVoiceText]);

  const dispatchSingleToolCall = useCallback(
    async (call: ParsedToolCall) => {
      const ts = nowTimeLabel();
      const validation = validateToolArgs(call.name, call.args);
      if (!validation.ok) {
        setFeed((prev) => [
          ...prev.slice(-120),
          {
            id: `tool_${call.id}`,
            kind: 'tool',
            callId: call.id,
            toolName: call.name,
            args: call.args,
            risk: 'safe',
            status: 'error',
            summary: validation.error,
            timestamp: ts,
          },
        ]);
        geminiRef.current?.sendToolResponse(call.id, call.name, { ok: false, error: validation.error });
        return;
      }

      const safeArgs = validation.data;
      const risk = classifyToolRisk(call.name, safeArgs);

      setFeed((prev) => [
        ...prev.slice(-120),
        {
          id: `tool_${call.id}`,
          kind: 'tool',
          callId: call.id,
          toolName: call.name,
          args: safeArgs,
          risk,
          status: 'running',
          timestamp: ts,
        },
      ]);

      if (cancelledCallsRef.current.has(call.id)) {
        cancelledCallsRef.current.delete(call.id);
        setActiveToolVerb(null);
        updateToolCard(call.id, { status: 'cancelled', summary: 'Cancelled' });
        return;
      }

      setActiveToolVerb(formatToolVerb(call.name, safeArgs));

      const isComputerUse = call.name === 'computer_use';
      const isInteractiveAutomation = isComputerUse || call.name === 'browser_task';
      const requestId = `t_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`;
      sessionDebugLog.record(
        'live',
        'info',
        'tool_dispatch',
        { tool: call.name, risk, monitor: selectedMonitorRef.current, inputs: safeArgs },
        { requestId }
      );
      runStoreRef.current.registerCall(requestId, call.id);
      liveCallByRequestIdRef.current.set(requestId, call.id);
      requestIdByLiveCallRef.current.set(call.id, requestId);

      if (isInteractiveAutomation && !activeAutomationRequestRef.current) {
        activeAutomationRequestRef.current = requestId;
        setComputerUseActive(true);
        if (isElectron && visibleTabRef.current !== null) {
          void window.pillBridge?.minimizeDashboard();
        }
      }

      try {
        const execArgs = isComputerUse
          ? {
              ...safeArgs,
              monitor_index: safeArgs.monitor_index ?? selectedMonitorRef.current,
              model: safeArgs.model ?? computerUseModelRef.current,
              provider: safeArgs.provider ?? cuProviderRef.current,
              speed_mode: safeArgs.speed_mode ?? cuSpeedModeRef.current,
              action_speed: safeArgs.action_speed ?? preferencesRef.current.action_speed,
              allow_server_storage: safeArgs.allow_server_storage ?? allowServerStorageRef.current,
            }
          : call.name === 'draw_in_canvas'
            ? { ...safeArgs, monitor_index: safeArgs.monitor_index ?? selectedMonitorRef.current }
            : safeArgs;

        const res = await bridgeRef.current!.executeTool(call.name, execArgs, {
          requestId,
          liveCallId: call.id,
          timeoutMs:
            isComputerUse
              ? 155000
              : call.name === 'browser_task' || call.name === 'draw_in_canvas' || call.name === 'deep_think'
                ? 120000
                : 20000,
          credentialId: credentialIdRef.current,
          apiKey: credentialIdRef.current ? undefined : apiKeyRef.current,
          safetyMode: safetyModeRef.current,
        });
        if (isInteractiveAutomation && activeAutomationRequestRef.current === requestId) {
          activeAutomationRequestRef.current = null;
          setComputerUseActive(false);
          activeCuRunRef.current = null;
          setPreemptState({ preempted: false, trigger: null, requiresExplicitResume: false });
        }
        if (
          call.name === 'memory_manage' ||
          call.name === 'app_manage' ||
          call.name === 'inspect_app_capabilities' ||
          call.name === 'computer_use' ||
          call.name === 'browser_task' ||
          call.name === 'routine_manage' ||
          call.name === 'teach_task' ||
          call.name === 'record_correction'
        ) {
          refreshMemoryList();
        }
        if (call.name === 'routine_manage' || call.name === 'teach_task') {
          void bridgeRef.current?.listRoutines().then((list) => setRoutines(list));
        }
        setActiveToolVerb(null);

        if (cancelledCallsRef.current.has(call.id)) {
          cancelledCallsRef.current.delete(call.id);
          return;
        }
        setMetrics((m) => ({ ...m, lastToolMs: res.execution_ms }));

        if (res.image_base64 && !isComputerUse) {
          geminiRef.current?.sendVideoFrame(res.image_base64);
          updateScreenPreview(res.image_base64);
        }

        if (call.name === 'inspect_ui' && Array.isArray(res.data.elements)) {
          setUiaElements(
            res.data.elements as Array<{ name: string; type: string; source?: string; x: number; y: number }>
          );
        }

        const canonicalTrace: CanonicalRunTrace | undefined = isComputerUse
          ? RunStore.normalizeOutcome(res.ok, res.data, res.error)
          : undefined;
        for (const action of canonicalTrace?.actions ?? []) {
          sessionDebugLog.record('cu', action.effect === 'verified' ? 'info' : 'debug', 'cu_action', {
            ...action,
          }, { requestId, runId: canonicalTrace?.runId });
        }

        const term = isComputerUse && canonicalTrace
          ? runStoreRef.current.applyTerminal(requestId, canonicalTrace)
          : { applied: true, shouldNotifyLive: true, run: null };

        const canonicalOk = canonicalTrace ? canonicalTrace.ok : res.ok;
        const cardStatus: Extract<FeedItem, { kind: 'tool' }>['status'] = canonicalTrace
          ? canonicalTrace.state === 'succeeded'
            ? 'completed'
            : canonicalTrace.state === 'needs_user'
              ? 'needs_user'
              : canonicalTrace.state === 'partial'
                ? 'partial'
                : canonicalTrace.state === 'denied'
                  ? 'denied'
                  : canonicalTrace.state === 'cancelled'
                    ? 'cancelled'
                    : 'error'
          : res.ok
            ? 'completed'
            : 'error';
        const cardSummary = canonicalTrace ? canonicalTrace.summary : res.ok ? undefined : res.error ?? 'Failed';

        if (isComputerUse && !canonicalOk && isElectron) {
          revealPanel();
        }

        const deepThinkOutput =
          call.name === 'deep_think' && res.ok && typeof res.data.output === 'string'
            ? res.data.output.trim()
            : '';
        updateToolCard(call.id, {
          status: cardStatus,
          executionMs: res.execution_ms,
          summary:
            call.name === 'deep_think' && typeof res.data.summary === 'string'
              ? res.data.summary
              : cardSummary,
          trace: canonicalTrace,
        });
        if (deepThinkOutput) {
          const pastedFlag = res.data.pasted === true;
          setFeed((prev) => [
            ...prev,
            {
              id: `deep_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`,
              kind: 'model',
              text: deepThinkOutput,
              timestamp: nowTimeLabel(),
              copyable: true,
              metaLabel: pastedFlag
                ? 'Deep Think · gemini-3.5-flash-lite (High) · Pasted'
                : 'Deep Think · gemini-3.5-flash-lite (High)',
            },
          ]);
        }
        sessionDebugLog.record(
          'live',
          canonicalOk ? 'info' : 'error',
          'tool_response',
          {
            tool: call.name,
            ok: canonicalOk,
            status: cardStatus,
            execution_ms: res.execution_ms,
            summary: cardSummary,
            ...(res.error ? { error: res.error } : {}),
            ...(canonicalTrace?.diagnostic ? { diagnostic: canonicalTrace.diagnostic } : {}),
            ...(canonicalTrace ? { effect: canonicalTrace.effect, stopped_reason: canonicalTrace.stoppedReason,
              verified_actions: canonicalTrace.verifiedActions, last_verified: canonicalTrace.lastVerified,
              phase_timings_ms: canonicalTrace.phaseTimingsMs } : {}),
          },
          { requestId, runId: canonicalTrace?.runId }
        );

        if (term.shouldNotifyLive) {
          if (isComputerUse && canonicalTrace) {
            const rawTruthGate =
              res.data && typeof res.data.truth_gate === 'object' && res.data.truth_gate !== null
                ? res.data.truth_gate
                : {
                    verified: canonicalTrace.ok,
                    claim_done_allowed: canonicalTrace.ok,
                    state: canonicalTrace.state,
                    observed_evidence: canonicalTrace.summary,
                    missing_steps: Array.isArray(res.data?.missing_steps) ? res.data.missing_steps : [],
                    stopped_reason: canonicalTrace.stoppedReason ?? null,
                  };
            geminiRef.current?.sendToolResponse(call.id, call.name, {
              ok: canonicalTrace.ok,
              state: canonicalTrace.state,
              completed: canonicalTrace.completed,
              verified: canonicalTrace.ok,
              claim_done_allowed: canonicalTrace.ok,
              truth_gate: rawTruthGate,
              summary: canonicalTrace.summary,
              last_verified: canonicalTrace.lastVerified ?? null,
              stopped_reason: canonicalTrace.stoppedReason ?? null,
              ...(canonicalTrace.ok ? {} : { error: res.error || canonicalTrace.summary }),
            });
          } else if (call.name === 'deep_think' && deepThinkOutput) {
            geminiRef.current?.sendToolResponse(call.id, call.name, {
              ok: true,
              pasted: res.data.pasted === true,
              pressed_enter: res.data.pressed_enter === true,
              output_chars: deepThinkOutput.length,
              preview: deepThinkOutput.slice(0, 500),
              note: 'The full output is already displayed in Chat with a Copy button. Give a brief 1-2 sentence spoken confirmation instead of reading the entire text aloud.',
            });
          } else {
            geminiRef.current?.sendToolResponse(call.id, call.name, {
              ok: canonicalOk,
              result: res.data,
              ...(res.error ? { error: res.error } : {}),
            });
          }
        }

        if (
          [
            'computer_use',
            'focus_window',
            'manage_window',
            'close_window',
            'launch_app',
            'open_url',
            'web_search',
            'media_control',
          ].includes(call.name)
        ) {
          window.setTimeout(() => bridgeRef.current?.requestWindowsSnapshot(), 200);
        }
      } catch (err) {
        if (isInteractiveAutomation && activeAutomationRequestRef.current === requestId) {
          activeAutomationRequestRef.current = null;
          setComputerUseActive(false);
          activeCuRunRef.current = null;
          setPreemptState({ preempted: false, trigger: null, requiresExplicitResume: false });
        }
        if (
          call.name === 'memory_manage' ||
          call.name === 'app_manage' ||
          call.name === 'inspect_app_capabilities' ||
          call.name === 'computer_use' ||
          call.name === 'browser_task' ||
          call.name === 'routine_manage' ||
          call.name === 'teach_task' ||
          call.name === 'record_correction'
        ) {
          refreshMemoryList();
        }
        if (call.name === 'routine_manage' || call.name === 'teach_task') {
          void bridgeRef.current?.listRoutines().then((list) => setRoutines(list));
        }
        setActiveToolVerb(null);
        const errMsg = err instanceof Error ? err.message : String(err);
        const errTrace = isComputerUse
          ? RunStore.normalizeOutcome(false, { state: 'failed', stopped_reason: 'client_error', summary: errMsg }, errMsg)
          : undefined;
        const term = isComputerUse && errTrace
          ? runStoreRef.current.applyTerminal(requestId, errTrace)
          : { shouldNotifyLive: true };
        updateToolCard(call.id, { status: 'error', summary: errMsg, trace: errTrace });
        sessionDebugLog.record(
          'live',
          'error',
          'tool_dispatch_error',
          { tool: call.name, error: errMsg },
          { requestId }
        );
        if (term.shouldNotifyLive) {
          geminiRef.current?.sendToolResponse(call.id, call.name, { ok: false, error: errMsg });
        }
      } finally {
        liveCallByRequestIdRef.current.delete(requestId);
        if (requestIdByLiveCallRef.current.get(call.id) === requestId) {
          requestIdByLiveCallRef.current.delete(call.id);
        }
      }
    },
    [isElectron, revealPanel, updateScreenPreview, updateToolCard]
  );

  useEffect(() => {
    if (!window.pillBridge) return;
    const unsubKey = window.pillBridge.onHotkey((action) => {
      if (action === 'emergency_stop') handleEmergencyStop();
      if (action === 'toggle_mic') handleToggleMute();
      if (action === 'toggle_voice_text') handleToggleVoiceText();
      if (action === 'ptt_down') handlePttDown();
      if (action === 'ptt_up') handlePttUp();
      if (action === 'toggle_session') handleStartStopRef.current();
    });
    const unsubState = window.pillBridge.onState((state) => {
      if (typeof state.expanded === 'boolean') setExpanded(state.expanded);
    });
    void window.pillBridge.getAutostart?.().then((res) => {
      if (res && typeof res.enabled === 'boolean') setAutostartEnabled(res.enabled);
    });
    const unsubBackend = window.pillBridge.onBackendStatus?.((st) => {
      sessionDebugLog.record(
        'electron',
        st.status === 'crashed' ? 'error' : st.status === 'restarting' ? 'warn' : 'info',
        'backend_status',
        { status: st.status, attempt: st.attempt, detail: st.detail }
      );
      if (st.detail) appendSystemNotice(st.detail);
    });
    return () => {
      unsubKey();
      unsubState();
      unsubBackend?.();
    };
  }, [appendSystemNotice, handleEmergencyStop, handlePttDown, handlePttUp, handleToggleMute, handleToggleVoiceText]);

  useEffect(() => {
    const bridge = new WindowsBridgeClient({
      onConnectionChange: (connected) => {
        setBridgeConnected(connected);
        if (!connected) {
          setCredentialsReady(true);
          setScreenStreamActive(false);
          if (pttActiveRef.current) handlePttUp();
        }
      },
      onReady: (mons, _hotkeys, vol, muted, meta) => {
        setCredentialsReady(true);
        setMonitors(mons);
        if (vol !== null) setVolumePercent(vol);
        if (muted !== null) setIsMuted(muted);
        if (meta?.emergencyStopped !== undefined) setEmergencyStopped(meta.emergencyStopped);
        if (meta?.credentialId) setCredentialId(meta.credentialId);
        if (meta?.agentBrowserAvailable !== undefined) setAgentBrowserAvailable(meta.agentBrowserAvailable);
        if (meta?.preferences) setPreferences(meta.preferences);
        if (meta?.memoryStats) setMemoryStats(meta.memoryStats);
        if (meta?.reaTools) setReaTools(meta.reaTools);
        void bridge.listWorkflows().then((list) => {
          if (list.length > 0) setWorkflows(list);
        });
        void bridge.listMemory({ limit: 30 }).then((res) => {
          setMemoryItems(res.items);
          setMemoryStats(res.stats);
        });
        void bridge.listAppBindings(50).then((bs) => setAppBindings(bs));
        void bridge.listInstalledApps().then((apps) => setInstalledApps(apps));
        void bridge.listErrorLessons(30).then((ls) => setErrorLessons(ls));
        void bridge.listPlaybooks(30).then((pbs) => setPlaybooks(pbs));
        void bridge.getTeachStatus().then((ts) => setTeachStatus(ts));
        void bridge.getBrowserExtStatus().then((st) => {
          if (st) setBrowserExtStatus(st);
        });
        void bridge.listRoutines().then((list) => setRoutines(list));
      },
      onTeachStatus: (st) => {
        setTeachStatus(st);
      },
      onBrowserExtStatus: (st) => {
        setBrowserExtStatus((prev) => ({
          ...st,
          pairing_token: prev?.pairing_token,
        }));
      },
      onUserPreempted: (trigger, requiresExplicitResume) => {
        setPreemptState({ preempted: true, trigger, requiresExplicitResume });
        if (requiresExplicitResume && !preemptApprovalIdRef.current) {
          const pId = `preempt_${Date.now()}`;
          preemptApprovalIdRef.current = pId;
          approvalResolversRef.current.set(pId, (approved) => {
            if (preemptApprovalIdRef.current === pId) preemptApprovalIdRef.current = null;
            setPendingApprovals((prev) => prev.filter((p) => p.callId !== pId));
            setPreemptState({ preempted: false, trigger: null, requiresExplicitResume: false });
            if (approved) {
              bridgeRef.current?.resumePreempt();
              appendSystemNotice('Resumed agent control by voice.');
            } else {
              bridgeRef.current?.cancelComputerUse({ reason: 'user_cancelled_preempt' });
              appendSystemNotice('Cancelled paused task by voice.');
            }
          });
          setPendingApprovals((prev) => [
            ...prev,
            {
              callId: pId,
              toolName: 'preempt_resume',
              kind: 'preempt',
              approveHint: 'Resume',
              denyHint: 'Cancel',
              args: { reason: 'Paused because you typed' },
              risk: 'safe',
              createdAt: Date.now(),
            },
          ]);
        }
      },
      onUserResumed: () => {
        setPreemptState({ preempted: false, trigger: null, requiresExplicitResume: false });
        const pId = preemptApprovalIdRef.current;
        if (pId) {
          preemptApprovalIdRef.current = null;
          approvalResolversRef.current.delete(pId);
          setPendingApprovals((prev) => prev.filter((p) => p.callId !== pId));
        }
      },
      onDoubleEscStop: () => {
        activeAutomationRequestRef.current = null;
        setComputerUseActive(false);
        activeCuRunRef.current = null;
        setActiveToolVerb(null);
        setPreemptState({ preempted: false, trigger: null, requiresExplicitResume: false });
        appendSystemNotice('Stopped active task (Esc × 2) · voice stays live');
      },
      onPreferencesUpdated: (prefs) => {
        setPreferences(prefs);
      },
      onSurfaceBound: (ev) => {
        const next = cursorStoreRef.current.applySurfaceBound(ev);
        setSurfaceState(next);
        setCursorState(cursorStoreRef.current.getCursor());
      },
      onCursorUpdate: (ev) => {
        if (cursorStoreRef.current.applyCursorUpdate(ev)) {
          if (visibleTabRef.current === 'agent') startTransition(() => setCursorState(cursorStoreRef.current.getCursor()));
        }
      },
      onSurfaceFrame: (ev) => {
        if (cursorStoreRef.current.applyPreviewFrame(ev.surface_id, ev.epoch, ev.frame_id, ev.data)) {
          if (visibleTabRef.current !== 'agent') return;
          const fr = cursorStoreRef.current.getPreviewFrame();
          startTransition(() => {
            setAgentPreviewBase64(fr.base64);
            setAgentPreviewFrameId(fr.frameId);
          });
        }
      },
      onEffectObserved: (ev) => {
        setAgentLastEffect(ev.detail || `${ev.predicate}: ${ev.result}`);
      },
      onTelemetryUpdate: (ev) => {
        setTelemetry((prev) => ({
          totalInputTokens: prev.totalInputTokens + (ev.input_tokens ?? 0),
          totalCachedTokens: prev.totalCachedTokens + (ev.cached_tokens ?? 0),
          totalOutputTokens: prev.totalOutputTokens + (ev.output_tokens ?? 0),
          totalThinkingTokens: prev.totalThinkingTokens + (ev.thinking_tokens ?? 0),
          lastCaptureMs: ev.capture_ms ?? prev.lastCaptureMs,
          lastInferenceMs: ev.inference_ms ?? prev.lastInferenceMs,
          lastInjectMs: ev.inject_ms ?? prev.lastInjectMs,
          lastModel: ev.model ?? prev.lastModel,
          lastThinkingLevel: ev.thinking_level ?? prev.lastThinkingLevel,
          lastSource: ev.source ?? prev.lastSource,
          turns: prev.turns + 1,
        }));
      },
      onComputerUseAccepted: (ev) => {
        activeCuRunRef.current = { runId: ev.run_id, revision: ev.revision };
        runStoreRef.current.applyAccepted({ v: 2, type: 'computer_use_accepted', ...ev });
      },
      onHeartbeat: (runId, rev, seq, elapsedMs) => {
        runStoreRef.current.applyHeartbeat({ v: 2, type: 'run_heartbeat', run_id: runId, revision: rev, seq, elapsed_ms: elapsedMs });
      },
      onScreenFrame: (frame: ScreenFrameEvent) => {
        geminiRef.current?.sendVideoFrame(frame.data);
        updateScreenPreview(frame.data, frame.capture_ms);
      },
      onWindowsSnapshot: (wins, vol, muted) => {
        setWindows(wins);
        if (vol !== null) setVolumePercent(vol);
        if (muted !== null) setIsMuted(muted);
      },
      onVolumeState: (vol, muted) => {
        setVolumePercent(vol);
        setIsMuted(muted);
      },
      onGlobalHotkey: (action) => {
        // Emergency Stop and Right Alt WH_KEYBOARD_LL chords are owned by the Python bridge
        // and MUST ALWAYS be handled even in Electron mode.
        if (action === 'emergency_stop') {
          handleEmergencyStop();
          return;
        }
        if (action === 'ptt_down') {
          handlePttDown();
          return;
        }
        if (action === 'ptt_up') {
          handlePttUp();
          return;
        }
        if (action === 'toggle_session') {
          handleStartStopRef.current();
          return;
        }
        if (window.pillBridge?.isElectron) return;
        if (action === 'toggle_mic') handleToggleMute();
      },
      onComputerUseProgress: (progress) => {
        sessionDebugLog.record('cu', 'debug', 'cu_progress', {
          seq: progress.seq, revision: progress.revision, turn: progress.turn, step: progress.step,
          phase: progress.phase, action: progress.action, intent: progress.intent, effect: progress.effect,
          elapsed_ms: progress.elapsed_ms, model: progress.model, mode: progress.mode,
        }, { requestId: progress.request_id, runId: progress.run_id });
        const prefix = `CU ${progress.step}/${progress.max_steps}`;
        setActiveToolVerb(`${prefix} · ${progress.intent || progress.action || 'Working…'}`);
      },
      onComputerUseConfirm: (confirm) => {
        const cid = confirm.confirm_id;
        sessionDebugLog.record('cu', 'info', 'approval_requested', { tool: confirm.action, intent: confirm.explanation }, { requestId: confirm.request_id, runId: confirm.run_id });
        if (safetyModeRef.current === 'auto') {
          bridgeRef.current?.replyComputerUseConfirm(cid, true, confirm.run_id, confirm.revision);
          return;
        }
        if (approvalResolversRef.current.has(cid)) return;
        requestIdByConfirmIdRef.current.set(cid, confirm.request_id);
        const linkedCallId = liveCallByRequestIdRef.current.get(confirm.request_id);
        if (linkedCallId) {
          updateToolCard(linkedCallId, { status: 'pending_approval' });
        }
        setActiveToolVerb(`Confirm: ${confirm.action}`);
        setPendingApprovals((prev) => [
          ...prev,
          {
            callId: cid,
            toolName: `computer_use:${confirm.action}`,
            kind: 'tool',
            approveHint: 'Approve',
            denyHint: 'Deny',
            args: { reason: confirm.explanation, ...confirm.args },
            risk: 'destructive',
            createdAt: Date.now(),
          },
        ]);
        approvalResolversRef.current.set(cid, (approved) => {
          sessionDebugLog.record('cu', 'info', 'approval_decision', { tool: confirm.action, approved }, { requestId: confirm.request_id, runId: confirm.run_id });
          requestIdByConfirmIdRef.current.delete(cid);
          setPendingApprovals((prev) => prev.filter((p) => p.callId !== cid));
          const cardId = liveCallByRequestIdRef.current.get(confirm.request_id);
          if (cardId) {
            updateToolCard(
              cardId,
              approved ? { status: 'running' } : { status: 'denied', summary: 'Denied by voice' }
            );
          }
          bridgeRef.current?.replyComputerUseConfirm(cid, approved, confirm.run_id, confirm.revision);
        });
      },
      onComputerUseConfirmDone: (id) => {
        approvalResolversRef.current.delete(id);
        requestIdByConfirmIdRef.current.delete(id);
        setPendingApprovals((prev) => prev.filter((p) => p.callId !== id));
      },
      onError: (msg) => {
        sessionDebugLog.record('ws', 'error', 'bridge_error', { message: msg });
        appendSystemNotice(msg);
      },
      onDebugEvent: (level, event, data) => {
        sessionDebugLog.record('ws', level, event, data);
      },
    });
    bridgeRef.current = bridge;
    sessionDebugLog.setFlushHandler((batch) => bridge.postDebugEvents(batch));
    sessionDebugLog.startAutoFlush(2000);
    const uninstallErrHooks = sessionDebugLog.installGlobalErrorHooks();
    bridge.connect();

    const audio = new LiveAudioEngine({
      onMicChunk: (b64, rms) => {
        micRmsRef.current = rms;
        // Approval speech MUST route into our dedicated adaptive-VAD voice classifier
        // BEFORE checking micMutedRef, so PTT / muted / idle sessions still handle approvals
        // hands-free while keeping Gemini Live strictly gated off.
        if (activeVoiceApprovalRef.current) {
          micPreBufferRef.current.clear();
          voiceApprovalCtrlRef.current?.pushMicChunk(b64, rms);
          return;
        }
        if (micMutedRef.current) {
          micPreBufferRef.current.clear();
          return;
        }
        // While Computer Use is actively operating the desktop, gate quiet room noise/clicks
        // so accidental 1-word transcripts ("Vale.") don't trigger Live toolCallCancellation,
        // while keeping a 96 ms ring pre-buffer so speech onset ("Stop!", "Wait…") is never clipped.
        if (computerUseActiveRef.current) {
          const now = Date.now();
          const wasGated = now > cuSpeechHoldUntilRef.current;
          if (rms >= 0.028) {
            cuSpeechHoldUntilRef.current = now + 550;
            if (wasGated) {
              for (const buffered of micPreBufferRef.current.drain()) {
                geminiRef.current?.sendAudioChunk(buffered.base64, buffered.rms);
              }
            }
          } else if (wasGated) {
            micPreBufferRef.current.push({ base64: b64, rms });
            return;
          }
        } else if (micPreBufferRef.current.size > 0) {
          micPreBufferRef.current.clear();
        }
        geminiRef.current?.sendAudioChunk(b64, rms);
      },
      onSpeakerLevel: (rms, speaking) => {
        speakerRmsRef.current = rms;
        isSpeakingRef.current = speaking;
      },
    });
    audioRef.current = audio;

    const gemini = new GeminiLiveController({
      onStateChange: (state, detail) => {
        setConnectionState(state);
        setConnectionError(state === 'error' ? detail ?? 'Session error' : null);
        sessionDebugLog.record(
          'live',
          state === 'error' ? 'error' : 'info',
          'live_state_change',
          { state, ...(detail ? { detail } : {}) }
        );
        if (state === 'idle' || state === 'error') {
          flushActiveTranscriptTurn();
          sessionDebugLog.endLiveSession();
          setInteractionStatus('IDLE');
          setActiveToolVerb(null);
        }
        if (state === 'error' && window.pillBridge?.saveCrashSnapshot) {
          const snapshotMd = sessionDebugLog.buildOfflineMarkdownBundle({
            reason: `Fatal Gemini Live session error: ${detail ?? 'Session error'}`,
            model: modelRef.current,
            computerUseModel: computerUseModelRef.current,
            cuProvider: cuProviderRef.current,
            cuSpeedMode: cuSpeedModeRef.current,
            safetyMode: safetyModeRef.current,
            triggerMode: triggerModeRef.current,
            connectionState: state,
            connectionError: detail ?? 'Session error',
            bridgeConnected: bridgeConnectedRef.current,
            emergencyStopped: emergencyStoppedRef.current,
            preemptState: preemptStateRef.current,
            telemetry: telemetryRef.current,
            metrics: metricsRef.current,
            feed: feedRef.current,
            includeTranscripts: true,
            includeBackendLog: true,
          });
          void window.pillBridge.saveCrashSnapshot(snapshotMd);
        }
      },
      onAudioOutput: (b64) => audioRef.current?.enqueuePlayback(b64),
      onInterrupted: () => {
        audioRef.current?.flushPlayback();
        isSpeakingRef.current = false;
        speakerRmsRef.current = 0;
      },
      onInputTranscript: (text) => appendTranscriptChunk('user', text),
      onOutputTranscript: (text) => appendTranscriptChunk('model', text),
      onInteractionStatus: (status) => setInteractionStatus(status),
      onToolCalls: (calls) => {
        for (const call of calls) void dispatchSingleToolCall(call);
      },
      onToolCallsCancelled: (ids) => {
        let cancelledActiveAutomation = false;
        const cancelledConfirmIds: string[] = [];
        for (const id of ids) {
          const directReqId = requestIdByLiveCallRef.current.get(id);
          if (directReqId) {
            bridgeRef.current?.cancelComputerUse({ requestId: directReqId, reason: 'live_cancelled' });
            for (const [cid, rId] of requestIdByConfirmIdRef.current.entries()) {
              if (rId === directReqId) {
                cancelledConfirmIds.push(cid);
                requestIdByConfirmIdRef.current.delete(cid);
                approvalResolversRef.current.delete(cid);
              }
            }
          }
          const run = runStoreRef.current.markCancelledByLive(id);
          if (run && !run.terminal) {
            bridgeRef.current?.cancelComputerUse({ requestId: run.requestId, runId: run.runId ?? undefined, revision: run.revision, reason: 'live_cancelled' });
            if (activeAutomationRequestRef.current === run.requestId) {
              activeAutomationRequestRef.current = null;
              activeCuRunRef.current = null;
              cancelledActiveAutomation = true;
            }
          }
          cancelledCallsRef.current.add(id);
          const resolver = approvalResolversRef.current.get(id);
          if (resolver) {
            approvalResolversRef.current.delete(id);
            resolver(false);
          }
          updateToolCard(id, { status: 'cancelled', summary: 'Cancelled' });
        }
        if (cancelledActiveAutomation) {
          setComputerUseActive(false);
          setActiveToolVerb(null);
        }
        setPendingApprovals((prev) =>
          prev.filter((p) => !ids.includes(p.callId) && !cancelledConfirmIds.includes(p.callId))
        );
      },
      onLatencyUpdate: (patch) => {
        setMetrics((prev) => ({
          ...prev,
          connectMs: patch.connectMs ?? prev.connectMs,
          ttfaMs: patch.ttfaMs ?? prev.ttfaMs,
          cachedTokens: patch.cachedTokens ?? prev.cachedTokens,
          totalTokens: patch.totalTokens ?? prev.totalTokens,
        }));
      },
      onSystemNotice: (notice) => appendSystemNotice(notice),
    });
    geminiRef.current = gemini;

    const winTimer = window.setInterval(() => {
      if (bridge.isConnected()) bridge.requestWindowsSnapshot();
    }, 3500);
    const debugStatusTimer = window.setInterval(() => {
      const local = sessionDebugLog.getStats();
      if (bridge.isConnected()) {
        void bridge.getSessionDebugStatus().then((st) => {
          if (st) {
            setDebugMeta({
              sessionId: st.session_id,
              eventCount: st.event_count,
              errorCount: Math.max(st.error_count, local.errorCount),
              warnCount: Math.max(st.warn_count, local.warnCount),
              loggingHealthy: st.logging_healthy,
            });
          } else {
            setDebugMeta((prev) => ({
              ...prev,
              eventCount: local.eventCount,
              errorCount: local.errorCount,
              warnCount: local.warnCount,
            }));
          }
        });
      } else {
        setDebugMeta((prev) => ({
          ...prev,
          sessionId: null,
          eventCount: local.eventCount,
          errorCount: local.errorCount,
          warnCount: local.warnCount,
        }));
      }
    }, 2500);

    const onUnload = () => {
      flushActiveTranscriptTurn();
      void sessionDebugLog.flushNow();
      gemini.disconnect();
      bridge.disconnect();
    };
    window.addEventListener('beforeunload', onUnload);

    return () => {
      window.removeEventListener('beforeunload', onUnload);
      window.clearInterval(winTimer);
      window.clearInterval(debugStatusTimer);
      uninstallErrHooks();
      sessionDebugLog.stopAutoFlush();
      sessionDebugLog.setFlushHandler(null);
      gemini.disconnect();
      void audio.stop();
      bridge.disconnect();
    };
  }, [appendSystemNotice, appendTranscriptChunk, dispatchSingleToolCall, flushActiveTranscriptTurn, handleEmergencyStop, handlePttDown, handlePttUp, handleToggleMute, updateScreenPreview, updateToolCard]);

  const handleVerifyKey = async () => {
    if (!apiKey.trim() && !credentialIdRef.current) return;
    if (!bridgeConnected) {
      setKeyStatus('invalid');
      setKeyStatusMessage('Bridge offline');
      return;
    }
    setKeyStatus('verifying');
    setKeyStatusMessage('Checking…');
    try {
      const res = await bridgeRef.current!.verifyKeyAndFetchVoices(apiKey, credentialIdRef.current);
      setVoices(res.voices.length > 0 ? res.voices : DEFAULT_VOICES);
      setKeyStatus(res.valid ? 'valid' : 'invalid');
      setKeyStatusMessage(res.valid ? `Valid · ${res.voices.length} voices` : res.message);
    } catch (err) {
      setKeyStatus('invalid');
      setKeyStatusMessage(err instanceof Error ? err.message : String(err));
    }
  };

  const handleStartSession = async (opts?: { startMuted?: boolean }) => {
    if (!apiKey.trim() && !credentialId) {
      pttActiveRef.current = false;
      pttStartedSessionRef.current = false;
      setPttActive(false);
      revealPanel(isElectron ? 'connection' : 'setup');
      return;
    }
    if (startingSessionRef.current || connectionStateRef.current === 'connecting' || connectionStateRef.current === 'live' || connectionStateRef.current === 'resuming') return;
    startingSessionRef.current = true;
    setConnectionState('connecting');
    flushActiveTranscriptTurn();
    sessionDebugLog.beginLiveSession();
    setSelectedStepRun(null);
    setPendingReport(null);
    setReportNotice('');
    // Phase 1: Do NOT silently clear emergency stop on Play — require explicit Re-Arm!
    setConnectionError(null);
    runStoreRef.current.bumpSessionEpoch();
    sessionDebugLog.record('live', 'info', 'session_connect_start', {
      model,
      computer_use_model: computerUseModelRef.current,
      cu_provider: cuProviderRef.current,
      cu_speed_mode: cuSpeedModeRef.current,
      safety_mode: safetyModeRef.current,
      trigger_mode: triggerMode,
      use_ephemeral_tokens: useEphemeralTokens,
      monitor_index: selectedMonitor,
    });

    const startMuted = typeof opts?.startMuted === 'boolean' ? opts.startMuted : triggerMode === 'ptt';
    setMicMuted(startMuted);

    const activeWin = windowsRef.current.find((w) => w.is_active);
    const activeMon = monitors.find((m) => m.index === selectedMonitor) ?? monitors[0];
    const openTitles = windowsRef.current
      .slice(0, 6)
      .map((w) => `${w.title} (${w.process_name})`)
      .join(', ');
    const desktopCtx = [
      activeMon ? `Monitor ${activeMon.index}: ${activeMon.width}x${activeMon.height}` : null,
      activeWin ? `Active: "${activeWin.title}" (${activeWin.process_name})` : 'No active window',
      openTitles ? `Open: [${openTitles}]` : null,
      volumeRef.current !== null ? `Volume: ${volumeRef.current}%` : null,
    ]
      .filter(Boolean)
      .join(' | ');

    // Expiry-aware token supplier (no silent raw-key downgrade when ephemeral auth is enabled!)
    let cachedToken: { token: string; expiresAtMs: number } | null = null;
    const supplyCredential = async (): Promise<string> => {
      if (!useEphemeralTokens) {
        return apiKeyRef.current.trim();
      }
      if (!bridgeRef.current?.isConnected()) {
        throw new Error('Local bridge is offline; cannot mint ephemeral token.');
      }
      if (cachedToken && Date.now() + 30_000 < cachedToken.expiresAtMs) {
        return cachedToken.token;
      }
      const minted = await bridgeRef.current.mintEphemeralToken(
        apiKeyRef.current,
        model,
        credentialIdRef.current
      );
      const parsedExp = Date.parse(minted.expires_at);
      cachedToken = {
        token: minted.token,
        expiresAtMs: Number.isFinite(parsedExp) ? parsedExp : Date.now() + 25 * 60 * 1000,
      };
      return minted.token;
    };

    try {
      const briefPromise =
        activeWin?.process_name && bridgeRef.current?.isConnected()
          ? bridgeRef.current.getMemoryBrief({ appProcess: activeWin.process_name }).catch(() => null)
          : Promise.resolve(null);
      const [, , initialBrief] = await Promise.all([
        audioRef.current!.start(startMuted),
        supplyCredential(),
        briefPromise,
      ]);

      await geminiRef.current!.connect({
        getCredential: supplyCredential,
        model,
        voiceName: selectedVoice,
        reasoningLevel,
        vadSpeed,
        proactiveVideo,
        activeMonitorIndex: selectedMonitor,
        enableGoogleSearch,
        initialDesktopContext: desktopCtx,
        languageMode: preferencesRef.current.language_mode,
        preferredLanguageCode: preferencesRef.current.preferred_language_code,
        preferredLanguageLabel: preferencesRef.current.preferred_language_label,
        customInstructions: preferencesRef.current.custom_instructions,
        memoryContext: initialBrief?.brief || buildLiveMemorySnippet(memoryItemsRef.current),
      });

      // Handle early release if user tapped & released Right Alt + , while connecting
      if (pttStartedSessionRef.current) {
        pttStartedSessionRef.current = false;
        if (!pttActiveRef.current) {
          setMicMuted(true);
          audioRef.current?.setMuted(true);
          geminiRef.current?.sendAudioStreamEnd();
        }
      }

      appendSystemNotice(`${model} · ${computerUseModel}`);
    } catch (err) {
      pttActiveRef.current = false;
      pttStartedSessionRef.current = false;
      setPttActive(false);
      await audioRef.current?.stop();
      setConnectionError(err instanceof Error ? err.message : String(err));
      sessionDebugLog.record('live', 'error', 'session_start_error', {message: err instanceof Error ? err.message : String(err)});
      sessionDebugLog.endLiveSession();
      setConnectionState('error');
      revealPanel('chat');
    } finally {
      startingSessionRef.current = false;
    }
  };

  const handleStopSession = () => {
    flushActiveTranscriptTurn();
    sessionDebugLog.record('live', 'info', 'session_stop_requested');
    // Phase 1: Stopping voice also cleanly stops any active Computer Use run!
    bridgeRef.current?.cancelComputerUse({ reason: 'session_stopped' });
    setComputerUseActive(false);
    pttActiveRef.current = false;
    pttStartedSessionRef.current = false;
    setPttActive(false);
    if (screenStreamActive) {
      bridgeRef.current?.stopScreenStream();
      setScreenStreamActive(false);
    }
    setActiveToolVerb(null);
    micPreBufferRef.current.clear();
    geminiRef.current?.disconnect();
    void audioRef.current?.stop();
    micRmsRef.current = 0;
    speakerRmsRef.current = 0;
    isSpeakingRef.current = false;
    sessionDebugLog.endLiveSession();
  };

  const handleStartStop = () => {
    if (connectionState === 'live' || connectionState === 'resuming') handleStopSession();
    else void handleStartSession();
  };

  handleStartSessionRef.current = handleStartSession;
  handleStartStopRef.current = handleStartStop;

  const handleToggleVision = () => {
    if (!bridgeConnected) return;
    sessionDebugLog.record('live', 'info', 'screen_sharing', { enabled: !screenStreamActive, monitor: selectedMonitor });
    if (screenStreamActive) {
      bridgeRef.current?.stopScreenStream();
      setScreenStreamActive(false);
    } else {
      bridgeRef.current?.startScreenStream(selectedMonitor, screenFps);
      setScreenStreamActive(true);
    }
  };

  const handleInspectUi = async () => {
    if (!bridgeConnected) return;
    try {
      const res = await bridgeRef.current!.executeTool('inspect_ui', { scope: 'all', max_elements: 45 });
      setMetrics((m) => ({ ...m, lastToolMs: res.execution_ms }));
      if (Array.isArray(res.data.elements)) {
        setUiaElements(
          res.data.elements as Array<{ name: string; type: string; source?: string; x: number; y: number }>
        );
      }
    } catch (err) {
      appendSystemNotice(err instanceof Error ? err.message : String(err));
    }
  };

  const handleApproveAction = (callId: string) => {
    const r = approvalResolversRef.current.get(callId);
    if (r) {
      approvalResolversRef.current.delete(callId);
      r(true);
    }
  };

  const handleDenyAction = (callId: string) => {
    const r = approvalResolversRef.current.get(callId);
    if (r) {
      approvalResolversRef.current.delete(callId);
      r(false);
    }
  };

  const activeApproval = pendingApprovals[0] ?? null;
  activeApprovalRef.current = activeApproval;
  const approvalVoiceId = activeApproval?.callId ?? null;
  const approvalVoiceDescription = activeApproval
    ? (typeof activeApproval.args.reason === 'string'
        ? activeApproval.args.reason
        : activeApproval.toolName.replace(/[_:]/g, ' '))
    : '';

  useEffect(() => {
    if (!approvalVoiceId) {
      voiceApprovalCtrlRef.current?.dispose();
      voiceApprovalCtrlRef.current = null;
      activeVoiceApprovalRef.current = null;
      setVoiceApprovalStatus(null);
      void audioRef.current?.exitApprovalCapture();
      return;
    }

    const current = activeApprovalRef.current;
    const id = approvalVoiceId;
    const desc = approvalVoiceDescription.slice(0, 260);
    const approveHint = current?.approveHint ?? 'Approve';
    const denyHint = current?.denyHint ?? 'Deny';
    const spokenPrompt = current
      ? formatSpokenApprovalPrompt(current.toolName, current.args, current.kind)
      : `Approve ${desc}? Say ${approveHint.toLowerCase()} or ${denyHint.toLowerCase()}.`;

    let cancelled = false;
    let ttsSafetyTimer: number | null = null;
    let lastRetryCueMs = 0;

    activeVoiceApprovalRef.current = id;
    audioRef.current?.flushPlayback();
    geminiRef.current?.sendAudioStreamEnd();

    const clearTtsTimer = () => {
      if (ttsSafetyTimer !== null) {
        window.clearTimeout(ttsSafetyTimer);
        ttsSafetyTimer = null;
      }
    };

    const speakCue = (text: string, ctrl: VoiceApprovalController | null) => {
      clearTtsTimer();
      try {
        if (!window.speechSynthesis) return;
        window.speechSynthesis.cancel();
        const utt = new SpeechSynthesisUtterance(text);
        utt.rate = 1.1;
        ctrl?.setPromptSpeaking(true);
        const finishSpeaking = () => {
          clearTtsTimer();
          if (!cancelled) ctrl?.setPromptSpeaking(false);
        };
        utt.onend = finishSpeaking;
        utt.onerror = finishSpeaking;
        // Safety timer guarantees VAD always reopens even if Windows SAPI skips onend
        ttsSafetyTimer = window.setTimeout(finishSpeaking, 6000);
        window.speechSynthesis.speak(utt);
      } catch {
        clearTtsTimer();
        ctrl?.setPromptSpeaking(false);
      }
    };

    const resolveApproval = (approved: boolean) => {
      if (cancelled) return;
      clearTtsTimer();
      try {
        window.speechSynthesis?.cancel();
      } catch {}
      activeVoiceApprovalRef.current = null;
      voiceApprovalCtrlRef.current?.dispose();
      voiceApprovalCtrlRef.current = null;
      setVoiceApprovalStatus(null);
      void audioRef.current?.exitApprovalCapture();
      const resolver = approvalResolversRef.current.get(id);
      if (resolver) {
        approvalResolversRef.current.delete(id);
        resolver(approved);
      }
    };

    const runOfflineSapiFallback = (ctrl: VoiceApprovalController | null) => {
      const voice = window.pillBridge;
      if (!voice?.voiceApproval || cancelled) {
        ctrl?.setPaused(false);
        setVoiceApprovalStatus({
          state: 'retry',
          message: `Listening again · Say "${approveHint}" or "${denyHint}"`,
        });
        return;
      }
      ctrl?.setPaused(true);
      setVoiceApprovalStatus({
        state: 'fallback',
        message: 'Offline voice mode · Say "approve this action" or "deny this action"',
      });
      void voice
        .voiceApproval(id, `Confirm ${desc}. Say approve this action or deny this action.`, true)
        .then((res) => {
          if (cancelled || res.id !== id || activeVoiceApprovalRef.current !== id) return;
          if (res.decision === 'approve' || res.decision === 'deny') {
            resolveApproval(res.decision === 'approve');
          } else {
            // Never dead-end on a manual click message — resume hands-free listening!
            ctrl?.setPaused(false);
            setVoiceApprovalStatus({
              state: 'retry',
              message: `Listening again · Say "${approveHint}" or "${denyHint}"`,
            });
          }
        })
        .catch(() => {
          if (!cancelled) {
            ctrl?.setPaused(false);
            setVoiceApprovalStatus({
              state: 'retry',
              message: `Listening again · Say "${approveHint}" or "${denyHint}"`,
            });
          }
        });
    };

    const ctrl = new VoiceApprovalController({
      actionSummary: desc,
      approveHint,
      denyHint,
      classify: async (wavB64, summary) => {
        if (!bridgeRef.current) throw new Error('Bridge offline');
        return bridgeRef.current.classifyVoiceApproval({
          audioBase64: wavB64,
          mimeType: 'audio/wav',
          actionSummary: summary,
          languageHint: preferencesRef.current.preferred_language_code,
          credentialId: credentialIdRef.current,
          apiKey: credentialIdRef.current ? undefined : apiKeyRef.current,
        });
      },
      onStatus: (ev) => {
        if (cancelled) return;
        setVoiceApprovalStatus(ev);
        if (ev.state === 'retry' && Date.now() - lastRetryCueMs > 5000) {
          lastRetryCueMs = Date.now();
          speakCue(`Say ${approveHint.toLowerCase()} or ${denyHint.toLowerCase()}.`, ctrl);
        }
      },
      onBargeIn: () => {
        clearTtsTimer();
        try {
          window.speechSynthesis?.cancel();
        } catch {}
      },
      onDecision: (decision) => {
        resolveApproval(decision === 'approve');
      },
      onClassifierError: () => {
        runOfflineSapiFallback(ctrl);
      },
    });
    voiceApprovalCtrlRef.current = ctrl;

    void (audioRef.current ? audioRef.current.enterApprovalCapture() : Promise.resolve(false)).then((ok) => {
      if (cancelled) return;
      if (!ok) {
        runOfflineSapiFallback(ctrl);
        return;
      }
      speakCue(spokenPrompt, ctrl);
    });

    return () => {
      cancelled = true;
      clearTtsTimer();
      ctrl.dispose();
      if (voiceApprovalCtrlRef.current === ctrl) voiceApprovalCtrlRef.current = null;
      if (activeVoiceApprovalRef.current === id) activeVoiceApprovalRef.current = null;
      try {
        window.speechSynthesis?.cancel();
      } catch {}
      void audioRef.current?.exitApprovalCapture();
      void window.pillBridge?.cancelVoiceApproval?.(id).catch(() => {});
    };
  }, [approvalVoiceId, approvalVoiceDescription]);
  const alignClass = dockPosition === 'bottom' ? 'flex-col-reverse justify-start' : 'flex-col justify-start';

  const cancelActiveTask = () => {
    sessionDebugLog.record('live', 'warn', 'task_stop_requested', {}, { requestId: activeAutomationRequestRef.current ?? undefined });
    bridgeRef.current?.cancelComputerUse({ requestId: activeAutomationRequestRef.current ?? undefined });
    activeAutomationRequestRef.current = null;
    setComputerUseActive(false);
    activeCuRunRef.current = null;
    setPreemptState({ preempted: false, trigger: null, requiresExplicitResume: false });
    setActiveToolVerb(null);
  };
  const resumePreempt = () => {
    sessionDebugLog.record('live', 'info', 'task_resume_requested');
    bridgeRef.current?.resumePreempt();
    setPreemptState({ preempted: false, trigger: null, requiresExplicitResume: false });
  };
  const rearm = () => {
    sessionDebugLog.record('live', 'info', 'emergency_rearmed');
    bridgeRef.current?.rearmEmergencyStop();
    setEmergencyStopped(false);
  };

  const pillActionRef = useRef<(action: PillAction) => void>(() => {});
  pillActionRef.current = (action) => {
    switch (action.type) {
      case 'start-stop': handleStartStop(); break;
      case 'mute': handleToggleMute(); break;
      case 'ptt-down': handlePttDown(); break;
      case 'ptt-up': handlePttUp(); break;
      case 'vision': handleToggleVision(); break;
      case 'cancel': cancelActiveTask(); break;
      case 'resume': resumePreempt(); break;
      case 'rearm': rearm(); break;
      case 'approve': if (activeApproval?.callId === action.callId) handleApproveAction(action.callId); break;
      case 'deny': if (activeApproval?.callId === action.callId) handleDenyAction(action.callId); break;
    }
  };

  useEffect(() => {
    const bridge = window.pillBridge;
    if (!bridge) return;
    const offAction = bridge.onPillAction((action) => pillActionRef.current(action));
    const offBlur = bridge.onDashboardBlur(() => bridgeRef.current?.setPillTextFocused(false));
    return () => { offAction(); offBlur(); };
  }, []);

  const meterActive = connectionState === 'live' || connectionState === 'resuming' || connectionState === 'connecting' || Boolean(activeApproval);
  useEffect(() => {
    const bridge = window.pillBridge;
    if (!bridge || !visibility.pill) return;
    if (!meterActive) {
      bridge.publishPillMeter({ mic: 0, speaker: 0, speaking: false });
      return;
    }
    let previous: PillMeter | null = null;
    const quantize = (value: number) => Math.round(Math.min(1, Math.max(0, value)) * 200) / 200;
    const publish = () => {
      const next = { mic: quantize(micRmsRef.current), speaker: quantize(speakerRmsRef.current), speaking: isSpeakingRef.current };
      if (previous && previous.mic === next.mic && previous.speaker === next.speaker && previous.speaking === next.speaking) return;
      previous = next;
      bridge.publishPillMeter(next);
    };
    publish();
    const timer = window.setInterval(publish, 60);
    return () => window.clearInterval(timer);
  }, [visibility.pill, meterActive]);

  useEffect(() => {
    window.pillBridge?.publishPillState({
      connectionState, interactionStatus,
      activeToolVerb: activeToolVerb?.slice(0, 500) ?? null,
      computerUseActive, preemptState, bridgeConnected,
      hasApiKey: Boolean(apiKey.trim() || credentialId), micMuted, triggerMode, pttActive,
      dockPosition,
      ttfaMs: metrics.ttfaMs, lastToolMs: metrics.lastToolMs,
      screenStreamActive, emergencyStopped,
      approval: activeApproval ? {
        ...activeApproval,
        args: { reason: typeof activeApproval.args.reason === 'string' ? activeApproval.args.reason.slice(0, 500) : undefined },
      } : null,
      voiceStatus: voiceApprovalStatus ? { state: voiceApprovalStatus.state, message: voiceApprovalStatus.message?.slice(0, 500) } : null,
    });
  }, [connectionState, interactionStatus, activeToolVerb, computerUseActive, preemptState, bridgeConnected, apiKey, credentialId,
    micMuted, triggerMode, pttActive, dockPosition, metrics.ttfaMs, metrics.lastToolMs, screenStreamActive, emergencyStopped, activeApproval, voiceApprovalStatus]);

  const prepareSessionReport = async () => {
    const snapshot = sessionDebugLog.snapshotLiveSession(lastTranscriptTurnRef.current);
    if (!snapshot) return null;
    const cutoff = new Date().toISOString();
    const requestIds = [...new Set(snapshot.events.flatMap(event => event.request_id ? [event.request_id] : []))];
    let backend: LiveBackendReport | null = null;
    try {
      if (bridgeRef.current?.isConnected()) {
        if (requestIds.length === 0) backend = { records: [], missing_request_ids: [], incomplete: false };
        else {
          backend = { records: [], missing_request_ids: [], incomplete: false };
          for (let i = 0; i < requestIds.length; i += 2000) {
            const page = await bridgeRef.current.getLiveReport(requestIds.slice(i, i+2000), snapshot.startedAt, cutoff);
            backend.records.push(...page.records);
            backend.missing_request_ids.push(...page.missing_request_ids);
            backend.incomplete ||= page.incomplete;
          }
        }
      }
    } catch { backend = null; }
    return { ...buildLiveReport(snapshot, backend, cutoff), id: snapshot.id, eventCount: snapshot.events.length };
  };

  const copySession = async () => {
    if (reportBusy) return;
    setReportBusy(true);
    setReportNotice('Preparing session report…');
    setPendingReport(null);
    try {
      const report = await prepareSessionReport();
      if (!report) {
        setActiveTab('setup');
        setReportNotice('No Live session yet. Use Settings → Diagnostics for the broader debug log.');
        return;
      }
      const result = await copyLiveReport(report.content);
      setReportNotice(result === 'copied'
        ? `${report.partial ? 'Partial report' : 'Session report'} copied · ${report.eventCount} client events`
        : result === 'oversize' ? 'Report exceeds clipboard capacity. Save the report below.' : 'Clipboard unavailable. Save the report below.');
      if (result !== 'copied' || report.partial) setPendingReport(report);
    } catch {
      setReportNotice('Could not prepare session report. Retry or open Diagnostics.');
    } finally { setReportBusy(false); }
  };

  const commandSheet = (
    <CommandSheet
      dashboard={isElectron}
      hasApiKey={Boolean(apiKey.trim() || credentialId)}
      credentialsReady={credentialsReady}
      onStartStop={handleStartStop}
      activeToolVerb={activeToolVerb}
      onCancelTask={cancelActiveTask}
      onSelectStepRun={setSelectedStepRun}
      sessionSteps={<SessionSteps selectedRun={selectedStepRun} onSelectRun={setSelectedStepRun} onPreview={async () => (await prepareSessionReport())?.content ?? 'No Live session yet.'}/>}
      activeTab={activeTab}
      onTabChange={setActiveTab}
      connectionState={connectionState}
      connectionError={connectionError}
      bridgeConnected={bridgeConnected}
      metrics={metrics}
      feed={feed}
      onClearFeed={() => setFeed([])}
      textDraft={textDraft}
      onTextDraftChange={setTextDraft}
      onTextFocusChange={(focused) => bridgeRef.current?.setPillTextFocused(focused)}
      textInputFocusNonce={textInputFocusNonce}
      computerUseActive={computerUseActive}
      budgetToast={budgetToast}
      onDismissBudgetToast={() => setBudgetToast(null)}
      onPauseForBudget={() => {
        setBudgetToast(null);
        bridgeRef.current?.cancelComputerUse({ reason: 'budget_pause' });
        setComputerUseActive(false);
        appendSystemNotice('Paused task at session budget checkpoint.');
      }}
      onSendText={(txt) => {
        appendTranscriptChunk('user', txt);
        if (activeApproval) {
          const typedDecision = classifyTypedApprovalText(txt);
          if (typedDecision === 'approve') {
            handleApproveAction(activeApproval.callId);
            return;
          }
          if (typedDecision === 'deny') {
            handleDenyAction(activeApproval.callId);
            return;
          }
        }
        if (computerUseActive && activeCuRunRef.current) {
          const { runId, revision } = activeCuRunRef.current;
          bridgeRef.current?.steerComputerUse(runId, revision, txt);
          activeCuRunRef.current = { runId, revision: revision + 1 };
          appendSystemNotice('Sent live steering update to active task.');
          return;
        }
        geminiRef.current?.sendText(txt);
      }}
      windows={windows}
      volumePercent={volumePercent}
      isMuted={isMuted}
      onVolumeChange={(pct) => {
        setVolumePercent(pct);
        setIsMuted(pct === 0);
        bridgeRef.current?.setVolume(pct);
      }}
      onRefreshWindows={() => bridgeRef.current?.requestWindowsSnapshot()}
      onFocusWindow={(hwnd) => {
        void bridgeRef.current?.executeTool('focus_window', { hwnd }).then(() => {
          bridgeRef.current?.requestWindowsSnapshot();
        });
      }}
      onSnapWindow={(hwnd, action) => {
        void bridgeRef.current?.executeTool('manage_window', { hwnd, action }).then(() => {
          bridgeRef.current?.requestWindowsSnapshot();
        });
      }}
      onCloseWindow={(hwnd) => {
        void bridgeRef.current?.executeTool('close_window', { hwnd }).then(() => {
          bridgeRef.current?.requestWindowsSnapshot();
        });
      }}
      monitors={monitors}
      selectedMonitor={selectedMonitor}
      onSelectMonitor={(idx) => {
        setSelectedMonitor(idx);
        geminiRef.current?.updateMonitorContext(idx);
        if (screenStreamActive) bridgeRef.current?.startScreenStream(idx, screenFpsRef.current);
      }}
      screenStreamActive={screenStreamActive}
      onToggleScreenStream={handleToggleVision}
      screenFps={screenFps}
      onScreenFpsChange={(fps) => {
        setScreenFps(fps);
        if (screenStreamActive) bridgeRef.current?.startScreenStream(selectedMonitorRef.current, fps);
      }}
      proactiveVideo={proactiveVideo}
      onProactiveVideoChange={setProactiveVideo}
      onCaptureScreen={() => bridgeRef.current?.captureScreen(selectedMonitor)}
      onInspectUi={() => void handleInspectUi()}
      onClearOverlay={() => bridgeRef.current?.clearOverlay()}
      uiaElements={uiaElements}
      latestFrameBase64={latestFrameBase64}
      apiKey={apiKey}
      onApiKeyChange={setApiKey}
      rememberKey={rememberKey}
      onRememberKeyChange={setRememberKey}
      useEphemeralTokens={useEphemeralTokens}
      onUseEphemeralTokensChange={setUseEphemeralTokens}
      keyStatus={keyStatus}
      keyStatusMessage={keyStatusMessage}
      onVerifyKey={() => void handleVerifyKey()}
      model={model}
      onModelChange={setModel}
      computerUseModel={computerUseModel}
      onComputerUseModelChange={setComputerUseModel}
      cuProvider={cuProvider}
      onCuProviderChange={setCuProvider}
      cuSpeedMode={cuSpeedMode}
      onCuSpeedModeChange={setCuSpeedMode}
      allowServerStorage={allowServerStorage}
      onAllowServerStorageChange={setAllowServerStorage}
      telemetry={telemetry}
      workflows={workflows}
      onRunWorkflow={(wf) => {
        if (wf.tool_shortcut === 'open_agent_tab') {
          setActiveTab('agent');
          return;
        }
        if (wf.tool_shortcut === 'organize_windows') {
          void bridgeRef.current?.executeTool('organize_windows', { layout: 'side_by_side' });
          return;
        }
        if (wf.tool_shortcut === 'open_windows_setting') {
          void bridgeRef.current?.executeTool('open_windows_setting', { page: 'home' });
          return;
        }
        if (wf.tool_shortcut === 'inspect_app_capabilities') {
          void bridgeRef.current
            ?.inspectAppCard(undefined, false)
            .then((res) => {
              setMemoryStats(res.stats);
              refreshMemoryList();
              const proc = String(res.report.process_name ?? 'app');
              const stack = String(res.report.ui_stack ?? 'unknown');
              appendSystemNotice(`Mapped App Card: ${proc} (${stack})`);
            })
            .catch((err) => appendSystemNotice(err instanceof Error ? err.message : String(err)));
          return;
        }
        if (connectionState === 'live' || connectionState === 'resuming') {
          appendTranscriptChunk('user', wf.prompt);
          geminiRef.current?.sendText(wf.prompt);
        } else {
          appendSystemNotice(`Start Live session to run "${wf.label}".`);
        }
      }}
      onCreateWorkflow={(input) => {
        void bridgeRef.current?.createWorkflow(input).then((created) => {
          setWorkflows((prev) => [...prev, created]);
        }).catch((err) => appendSystemNotice(err instanceof Error ? err.message : String(err)));
      }}
      onDeleteWorkflow={(id) => {
        void bridgeRef.current?.deleteWorkflow(id).then(() => {
          setWorkflows((prev) => prev.filter((w) => w.id !== id));
        });
      }}
      agentBrowserAvailable={agentBrowserAvailable}
      surfaceState={surfaceState}
      cursorState={cursorState}
      agentPreviewBase64={agentPreviewBase64}
      agentPreviewFrameId={agentPreviewFrameId}
      agentLastEffect={agentLastEffect}
      onAgentPause={() => {
        bridgeRef.current?.pauseRun();
        cursorStoreRef.current.setPaused(true, false);
        setSurfaceState(cursorStoreRef.current.getSurface());
        setCursorState(cursorStoreRef.current.getCursor());
      }}
      onAgentResume={() => {
        bridgeRef.current?.resumeRun();
        cursorStoreRef.current.setPaused(false, false);
        setSurfaceState(cursorStoreRef.current.getSurface());
      }}
      onAgentTakeOver={() => {
        bridgeRef.current?.takeOverSurface();
        cursorStoreRef.current.setPaused(true, true);
        setSurfaceState(cursorStoreRef.current.getSurface());
        setCursorState(cursorStoreRef.current.getCursor());
      }}
      onAgentReturnControl={() => {
        bridgeRef.current?.returnSurfaceControl();
        cursorStoreRef.current.setPaused(false, false);
        setSurfaceState(cursorStoreRef.current.getSurface());
      }}
      onAgentStop={() => {
        bridgeRef.current?.cancelComputerUse({ reason: 'agent_view_stop' });
        cursorStoreRef.current.reset();
        setSurfaceState(null);
        setCursorState(null);
      }}
      emergencyStopped={emergencyStopped}
      onRearmEmergencyStop={() => {
        bridgeRef.current?.rearmEmergencyStop();
        setEmergencyStopped(false);
      }}
      voices={voices}
      selectedVoice={selectedVoice}
      onSelectVoice={setSelectedVoice}
      reasoningLevel={reasoningLevel}
      onReasoningLevelChange={setReasoningLevel}
      vadSpeed={vadSpeed}
      onVadSpeedChange={setVadSpeed}
      triggerMode={triggerMode}
      onTriggerModeChange={setTriggerMode}
      safetyMode={safetyMode}
      onSafetyModeChange={setSafetyMode}
      enableGoogleSearch={enableGoogleSearch}
      onEnableGoogleSearchChange={setEnableGoogleSearch}
      dockPosition={dockPosition}
      onDockPositionChange={setDockPosition}
      preferences={preferences}
      onUpdatePreferences={handleUpdatePreferences}
      memoryItems={memoryItems}
      memoryStats={memoryStats}
      appBindings={appBindings}
      onDeleteAppBinding={(id) => {
        void bridgeRef.current?.deleteAppBinding(id).then((st) => {
          if (st) setMemoryStats(st);
          setAppBindings((prev) => prev.filter((b) => b.id !== id));
          refreshMemoryList();
        });
      }}
      reaTools={reaTools}
      onRefreshMemory={refreshMemoryList}
      onDeleteMemoryItem={(id) => {
        void bridgeRef.current?.deleteMemory(id).then((st) => {
          if (st) setMemoryStats(st);
          setMemoryItems((prev) => prev.filter((item) => item.id !== id));
        });
      }}
      onResetMemory={(scope: MemoryResetScope) => {
        void bridgeRef.current
          ?.resetMemory(scope)
          .then((res) => {
            setMemoryStats(res.stats);
            refreshMemoryList();
            appendSystemNotice(`Reset memory (${scope}): removed ${res.deleted_count} item(s).`);
          })
          .catch((err) => appendSystemNotice(err instanceof Error ? err.message : String(err)));
      }}
      onInspectActiveApp={() => {
        void bridgeRef.current
          ?.inspectAppCard(undefined, true)
          .then((res) => {
            setMemoryStats(res.stats);
            refreshMemoryList();
            appendSystemNotice(
              `Saved App Card for ${String(res.report.process_name ?? 'active app')} (${String(res.report.ui_stack ?? 'unknown')})`
            );
          })
          .catch((err) => appendSystemNotice(err instanceof Error ? err.message : String(err)));
      }}
      errorLessons={errorLessons}
      playbooks={playbooks}
      onDeleteLesson={(id) => {
        void bridgeRef.current?.deleteErrorLesson(id).then(() => {
          setErrorLessons((prev) => prev.filter((l) => l.id !== id));
          refreshMemoryList();
        });
      }}
      onRunPlaybook={(id) => {
        void bridgeRef.current
          ?.runPlaybook(id)
          .then((res) => {
            appendSystemNotice(res.summary || 'Playbook executed.');
            refreshMemoryList();
          })
          .catch((err) => appendSystemNotice(err instanceof Error ? err.message : String(err)));
      }}
      onPromotePlaybook={(id) => {
        void bridgeRef.current
          ?.promotePlaybook(id)
          .then((saved) => {
            setRoutines((prev) => [saved, ...prev.filter((r) => r.id !== saved.id)]);
            appendSystemNotice(`Saved routine "${saved.name}".`);
            refreshMemoryList();
          })
          .catch((err) => appendSystemNotice(err instanceof Error ? err.message : String(err)));
      }}
      onDeletePlaybook={(id) => {
        void bridgeRef.current?.deletePlaybook(id).then(() => {
          setPlaybooks((prev) => prev.filter((p) => p.id !== id));
          refreshMemoryList();
        });
      }}
      browserExtStatus={browserExtStatus}
      onRefreshBrowserExt={() => {
        void bridgeRef.current?.getBrowserExtStatus().then((st) => {
          if (st) setBrowserExtStatus(st);
        });
      }}
      onRotateBrowserExtToken={() => {
        void bridgeRef.current
          ?.rotateBrowserExtToken()
          .then((st) => {
            setBrowserExtStatus(st);
            appendSystemNotice('Rotated Browser Companion pairing token.');
          })
          .catch((err) => appendSystemNotice(err instanceof Error ? err.message : String(err)));
      }}
      routines={routines}
      onRunRoutine={(id, params) => {
        void bridgeRef.current
          ?.runRoutine(id, params)
          .then((res) => {
            appendSystemNotice(res.summary || 'Routine completed.');
            refreshMemoryList();
          })
          .catch((err) => appendSystemNotice(err instanceof Error ? err.message : String(err)));
      }}
      onCreateQuickRoutine={(name, steps: RoutineStep[]) => {
        void bridgeRef.current
          ?.saveRoutine({ name, steps })
          .then((saved) => {
            setRoutines((prev) => [saved, ...prev.filter((r) => r.id !== saved.id)]);
            appendSystemNotice(`Saved routine "${saved.name}".`);
            refreshMemoryList();
          })
          .catch((err) => appendSystemNotice(err instanceof Error ? err.message : String(err)));
      }}
      onDeleteRoutine={(id) => {
        void bridgeRef.current?.deleteRoutine(id).then(() => {
          setRoutines((prev) => prev.filter((r) => r.id !== id));
          refreshMemoryList();
        });
      }}
      teachStatus={teachStatus}
      onStartTeach={async (taskName, narration) => {
        const res = await bridgeRef.current?.startTeachTask(taskName, narration);
        if (res?.ok) {
          setTeachStatus(res);
          appendSystemNotice(`Teach Mode started: "${taskName}". Show me the steps, then click Stop & Save.`);
        } else if (res?.error) {
          appendSystemNotice(res.error);
        }
      }}
      onStopTeach={async (taskName) => {
        const res = await bridgeRef.current?.stopTeachTask(taskName);
        if (res?.ok) {
          setTeachStatus({ recording: false, session_id: '', task_name: '', step_count: 0, elapsed_s: 0 });
          void bridgeRef.current?.listRoutines().then((list) => setRoutines(list));
          appendSystemNotice(res.summary || 'Saved taught task.');
          refreshMemoryList();
        } else if (res?.error) {
          appendSystemNotice(res.error);
        }
      }}
      onCancelTeach={async () => {
        await bridgeRef.current?.cancelTeachTask();
        setTeachStatus({ recording: false, session_id: '', task_name: '', step_count: 0, elapsed_s: 0 });
        appendSystemNotice('Teach Mode cancelled.');
      }}
      installedApps={installedApps}
      onRescanInstalledApps={async () => {
        try {
          const stats = await bridgeRef.current?.rescanInstalledApps();
          const apps = await bridgeRef.current?.listInstalledApps();
          if (apps) setInstalledApps(apps);
          if (stats) {
            appendSystemNotice(`Indexed ${stats.total} installed Windows apps (+${stats.added} new).`);
          }
          refreshMemoryList();
        } catch (err) {
          appendSystemNotice(err instanceof Error ? err.message : String(err));
        }
      }}
      onPinInstalledApp={(appId, pinned) => {
        void bridgeRef.current?.pinInstalledApp(appId, pinned).then((updated) => {
          setInstalledApps((prev) => prev.map((a) => (a.id === updated.id ? updated : a)));
          refreshMemoryList();
        });
      }}
      onBindInstalledAppAlias={async (app, alias) => {
        try {
          await bridgeRef.current?.bindInstalledAppAlias({
            canonical_name: app.display_name,
            aliases: [alias],
            launch_target: app.launch_target,
            launch_kind: app.launch_kind,
          });
          appendSystemNotice(`Bound alias "${alias}" → ${app.display_name}.`);
          refreshMemoryList();
        } catch (err) {
          appendSystemNotice(err instanceof Error ? err.message : String(err));
        }
      }}
      onRecordCorrection={async (input) => {
        try {
          const res = await bridgeRef.current?.recordCorrection(input);
          if (res?.summary) appendSystemNotice(res.summary);
          refreshMemoryList();
        } catch (err) {
          appendSystemNotice(err instanceof Error ? err.message : String(err));
        }
      }}
      logAnalysis={logAnalysis}
      onAnalyzeLogs={async () => {
        try {
          const res = await bridgeRef.current?.analyzeErrorLogs();
          if (res) {
            setLogAnalysis(res.analysis);
            setErrorLessons(res.lessons);
            appendSystemNotice(
              `Analyzed ${res.analysis.total_runs} runs (${res.analysis.success_rate_pct}% verified). Updated ${res.analysis.lessons_created_or_updated} rule(s).`
            );
          }
        } catch (err) {
          appendSystemNotice(err instanceof Error ? err.message : String(err));
        }
      }}
      onUpdateErrorLesson={(id, patch) => {
        void bridgeRef.current?.updateErrorLesson(id, patch).then((updated) => {
          setErrorLessons((prev) => prev.map((l) => (l.id === updated.id ? updated : l)));
          refreshMemoryList();
        });
      }}
      autostartEnabled={autostartEnabled}
      onToggleAutostart={(enabled) => {
        void window.pillBridge?.setAutostart?.(enabled).then((res) => {
          if (res) setAutostartEnabled(res.enabled);
          appendSystemNotice(res?.enabled ? 'Enabled silent Start with Windows.' : 'Disabled Start with Windows.');
        });
      }}
      onInstallShortcuts={() => {
        void window.pillBridge?.installShortcuts?.().then((res) => {
          appendSystemNotice(res?.ok ? 'Installed Start Menu & Desktop shortcuts.' : (res?.message || 'Shortcut install failed.'));
        });
      }}
      debugSessionId={debugMeta.sessionId}
      debugEventCount={debugMeta.eventCount}
      debugErrorCount={debugMeta.errorCount}
      debugWarnCount={debugMeta.warnCount}
      debugLoggingHealthy={debugMeta.loggingHealthy}
      onCopyDebugLog={async (opts?: DebugBundleOptions) => {
        flushActiveTranscriptTurn();
        await sessionDebugLog.flushNow();
        const includeTranscripts = opts?.includeTranscripts ?? true;
        const includeBackendLog = opts?.includeBackendLog ?? true;
        const format = opts?.format ?? 'markdown';
        const sessionOnly = opts?.sessionOnly ?? true;
        let content = '';
        let mode: 'online' | 'offline' = 'online';
        try {
          if (!bridgeRef.current?.isConnected()) throw new Error('Bridge offline');
          const bundle = await bridgeRef.current.getSessionDebugLog({
            format,
            includeTranscripts,
            includeBackendLog,
            sessionOnly,
            maxEvents: opts?.maxEvents ?? 300,
          });
          content = bundle.content;
        } catch {
          mode = 'offline';
          const [backendTail, electronEvs] = await Promise.all([
            includeBackendLog ? window.pillBridge?.readBackendLogTail?.().catch(() => null) : Promise.resolve(null),
            window.pillBridge?.getElectronEvents?.().catch(() => []),
          ]);
          content = sessionDebugLog.buildOfflineMarkdownBundle({
            reason: bridgeRef.current?.isConnected()
              ? 'Backend debug endpoint unavailable — offline client snapshot.'
              : 'Local Python bridge offline — offline client & backend.log fallback bundle.',
            model: modelRef.current,
            computerUseModel: computerUseModelRef.current,
            cuProvider: cuProviderRef.current,
            cuSpeedMode: cuSpeedModeRef.current,
            safetyMode: safetyModeRef.current,
            triggerMode: triggerModeRef.current,
            connectionState: connectionStateRef.current,
            connectionError: connectionErrorRef.current,
            bridgeConnected: bridgeConnectedRef.current,
            emergencyStopped: emergencyStoppedRef.current,
            preemptState: preemptStateRef.current,
            telemetry: telemetryRef.current,
            metrics: metricsRef.current,
            feed: feedRef.current,
            includeTranscripts,
            includeBackendLog,
            backendLogLines: backendTail?.lines ?? [],
            electronEvents: electronEvs ?? [],
          });
        }
        const ok = await copyTextWithFallback(content);
        const byteSize = new TextEncoder().encode(content).length;
        if (ok) {
          appendSystemNotice(`Copied debug log (${Math.max(1, Math.round(byteSize / 1024))} KB${mode === 'offline' ? ', offline fallback' : ''}).`);
        }
        return { ok, byteSize, mode };
      }}
      onDownloadDebugLog={async (opts?: DebugBundleOptions) => {
        flushActiveTranscriptTurn();
        await sessionDebugLog.flushNow();
        const format = opts?.format ?? 'markdown';
        try {
          const bundle = await bridgeRef.current!.getSessionDebugLog(opts);
          downloadDebugReport(
            bundle.content,
            `gemini-live-debug-${bundle.session_id}.${format === 'json' ? 'json' : 'md'}`,
            format === 'json' ? 'application/json' : 'text/markdown'
          );
        } catch {
          const backendTail = opts?.includeBackendLog
            ? await window.pillBridge?.readBackendLogTail?.().catch(() => null)
            : null;
          const electronEvs = await window.pillBridge?.getElectronEvents?.().catch(() => []);
          const content = sessionDebugLog.buildOfflineMarkdownBundle({
            reason: 'Bridge offline during download.',
            model: modelRef.current,
            computerUseModel: computerUseModelRef.current,
            cuProvider: cuProviderRef.current,
            cuSpeedMode: cuSpeedModeRef.current,
            safetyMode: safetyModeRef.current,
            triggerMode: triggerModeRef.current,
            connectionState: connectionStateRef.current,
            connectionError: connectionErrorRef.current,
            bridgeConnected: bridgeConnectedRef.current,
            emergencyStopped: emergencyStoppedRef.current,
            preemptState: preemptStateRef.current,
            telemetry: telemetryRef.current,
            metrics: metricsRef.current,
            feed: feedRef.current,
            includeTranscripts: opts?.includeTranscripts ?? true,
            includeBackendLog: opts?.includeBackendLog ?? true,
            backendLogLines: backendTail?.lines ?? [],
            electronEvents: electronEvs ?? [],
          });
          downloadDebugReport(content, `gemini-live-debug-offline.md`, 'text/markdown');
        }
      }}
      onFetchDebugLogPreview={async (opts: DebugBundleOptions) => {
        flushActiveTranscriptTurn();
        await sessionDebugLog.flushNow();
        try {
          if (!bridgeRef.current?.isConnected()) throw new Error('Bridge offline');
          const bundle = await bridgeRef.current.getSessionDebugLog(opts);
          return bundle.content;
        } catch {
          const [backendTail, electronEvs] = await Promise.all([
            opts.includeBackendLog ? window.pillBridge?.readBackendLogTail?.().catch(() => null) : Promise.resolve(null),
            window.pillBridge?.getElectronEvents?.().catch(() => []),
          ]);
          return sessionDebugLog.buildOfflineMarkdownBundle({
            reason: 'Preview generated from local offline buffer.',
            model: modelRef.current,
            computerUseModel: computerUseModelRef.current,
            cuProvider: cuProviderRef.current,
            cuSpeedMode: cuSpeedModeRef.current,
            safetyMode: safetyModeRef.current,
            triggerMode: triggerModeRef.current,
            connectionState: connectionStateRef.current,
            connectionError: connectionErrorRef.current,
            bridgeConnected: bridgeConnectedRef.current,
            emergencyStopped: emergencyStoppedRef.current,
            preemptState: preemptStateRef.current,
            telemetry: telemetryRef.current,
            metrics: metricsRef.current,
            feed: feedRef.current,
            includeTranscripts: opts.includeTranscripts ?? true,
            includeBackendLog: opts.includeBackendLog ?? true,
            backendLogLines: backendTail?.lines ?? [],
            electronEvents: electronEvs ?? [],
          });
        }
      }}
      onNewDebugSession={async () => {
        sessionDebugLog.clear();
        const st = await bridgeRef.current?.startNewDebugSession('manual');
        if (st) {
          setDebugMeta({
            sessionId: st.session_id,
            eventCount: st.event_count,
            errorCount: st.error_count,
            warnCount: st.warn_count,
            loggingHealthy: st.logging_healthy,
          });
        } else {
          setDebugMeta((prev) => ({ ...prev, eventCount: 0, errorCount: 0, warnCount: 0 }));
        }
      }}
      onClearDebugLog={async () => {
        sessionDebugLog.clear();
        const st = await bridgeRef.current?.clearSessionDebugLog();
        setDebugMeta((prev) => ({
          ...prev,
          sessionId: st?.session_id ?? prev.sessionId,
          eventCount: 0,
          errorCount: 0,
          warnCount: 0,
          loggingHealthy: st?.logging_healthy ?? prev.loggingHealthy,
        }));
      }}
      onEmergencyStop={handleEmergencyStop}
      onQuit={() => void window.pillBridge?.quit()}
    />
  );

  if (isElectron) {
    const isLive = connectionState === 'live' || connectionState === 'resuming';
    return (
      <Activity mode={visibility.dashboard ? 'visible' : 'hidden'}>
      <main className="dash-app">
        <header className="dash-header">
          <strong className="dash-brand"><span aria-hidden="true" className="dash-spark">✦</span> Gemini Live</strong>
          <button type="button" className="dash-header-button" disabled={reportBusy} onClick={() => void copySession()} title="Copy complete session report"><Copy size={14}/> Copy session</button>
          <button type="button" className={'dash-header-button ' + (visibility.pill ? 'text-emerald-300' : '')} onClick={async () => {
            try { if (!(await window.pillBridge?.showPill())?.ok) setReportNotice('Pill unavailable. Try again.'); }
            catch { setReportNotice('Pill unavailable. Try again.'); }
          }}><PanelTop size={14}/> {visibility.pill ? 'Pill visible' : 'Show pill'}</button>
          <button type="button" aria-label="Minimize dashboard" title="Minimize dashboard" onClick={() => void window.pillBridge?.minimizeDashboard()}><Minus size={16}/></button>
        </header>
        {reportNotice && <div className="dash-report-notice" role="status"><span>{reportNotice}</span>{pendingReport && <button type="button" onClick={() => saveLiveReport(pendingReport.content, pendingReport.id)}>Save report</button>}<button aria-label="Dismiss report notice" type="button" onClick={() => {setReportNotice('');setPendingReport(null);}}>×</button></div>}
        {activeApproval && <ApprovalStrip approval={activeApproval} voiceStatus={voiceApprovalStatus} micRmsRef={micRmsRef} onApprove={handleApproveAction} onDeny={handleDenyAction} />}
        {!bridgeConnected && <div className="dash-alert">Local bridge disconnected</div>}
        <div className="min-h-0 flex-1">{commandSheet}</div>
        <footer className="dash-status">
          <button type="button" onClick={triggerMode === 'ptt' ? undefined : handleToggleMute} disabled={!isLive}
            onPointerDown={triggerMode === 'ptt' ? (event) => {event.currentTarget.setPointerCapture(event.pointerId);handlePttDown();} : undefined}
            onPointerUp={triggerMode === 'ptt' ? handlePttUp : undefined}
            onPointerCancel={triggerMode === 'ptt' ? handlePttUp : undefined}
            onLostPointerCapture={triggerMode === 'ptt' ? handlePttUp : undefined}
            aria-label={triggerMode === 'ptt' ? 'Push to talk' : 'Toggle microphone'}>
            {micMuted || !isLive ? <MicOff size={15}/> : <Mic size={15}/>}
            {activeApproval ? 'Approval pending' : !isLive ? 'Mic off' : pttActive ? 'Listening' : micMuted ? 'Muted' : 'Mic on'}
          </button>
          <button type="button" onClick={handleToggleVision} aria-label="Toggle screen sharing" className={screenStreamActive ? 'text-emerald-300' : ''}><Monitor size={15}/>{screenStreamActive ? 'Sharing' : 'Screen idle'}</button>
          {preemptState.preempted && <button type="button" onClick={resumePreempt}>Resume</button>}
          {computerUseActive && <button type="button" onClick={cancelActiveTask}>Stop task</button>}
          <button type="button" className="dash-emergency" onClick={emergencyStopped ? rearm : handleEmergencyStop}><OctagonAlert size={15}/>{emergencyStopped ? 'Re-arm' : 'Emergency stop'}</button>
        </footer>
      </main>
      </Activity>
    );
  }

  return (
    <div
      className={`flex h-full w-full items-center gap-2 p-3 ${alignClass} ${
        isElectron ? '' : 'min-h-screen justify-center bg-[#09090b]'
      }`}
    >
      <PillBar
        connectionState={connectionState}
        interactionStatus={interactionStatus}
        activeToolVerb={activeToolVerb}
        computerUseActive={computerUseActive}
        preemptState={preemptState}
        bridgeConnected={bridgeConnected}
        hasApiKey={Boolean(apiKey.trim() || credentialId)}
        micMuted={micMuted}
        triggerMode={triggerMode}
        pttActive={pttActive}
        isSpeakingRef={isSpeakingRef}
        micRmsRef={micRmsRef}
        speakerRmsRef={speakerRmsRef}
        ttfaMs={metrics.ttfaMs}
        lastToolMs={metrics.lastToolMs}
        screenStreamActive={screenStreamActive}
        expanded={expanded}
        emergencyStopped={emergencyStopped}
        onStartStop={handleStartStop}
        onToggleMute={handleToggleMute}
        onPttDown={handlePttDown}
        onPttUp={handlePttUp}
        onToggleVision={handleToggleVision}
        onToggleExpand={() => setExpanded((e) => !e)}
        onOpenSetup={() => {
          setExpanded(true);
          setActiveTab('setup');
        }}
        onCancelComputerUse={cancelActiveTask}
        onResumePreempt={resumePreempt}
        onRearmEmergencyStop={rearm}
        onHidePill={isElectron ? () => void window.pillBridge?.hide() : undefined}
      />

      {activeApproval && (isElectron || !expanded) && (
        <ApprovalStrip
          approval={activeApproval}
          voiceStatus={voiceApprovalStatus}
          micRmsRef={micRmsRef}
          onApprove={handleApproveAction}
          onDeny={handleDenyAction}
        />
      )}

      {!isElectron && expanded && (
        <div className="flex flex-col items-center gap-2">
          {activeApproval && (
            <ApprovalStrip
              approval={activeApproval}
              voiceStatus={voiceApprovalStatus}
              micRmsRef={micRmsRef}
              onApprove={handleApproveAction}
              onDeny={handleDenyAction}
            />
          )}
          {commandSheet}
        </div>
      )}

    </div>
  );
}

export default App;
