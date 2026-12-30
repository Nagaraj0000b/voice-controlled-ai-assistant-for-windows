/**
 * Crisp opaque Command Sheet anchored to the Floating Pill (v0.3).
 */

import { productName as APP_NAME } from '../../package.json';
import {
  Activity,
  BookOpen,
  ChevronLeft,
  ChevronRight,
  Cpu,
  KeyRound,
  ListTree,
  MessageSquare,
  Repeat2,
  SlidersHorizontal,
  Bug,
  Camera,
  Check,
  Copy,
  Eraser,
  Eye,
  EyeOff,
  Globe,
  LayoutGrid,
  Loader2,
  OctagonAlert,
  Paintbrush,
  PanelLeft,
  PanelRight,
  Plus,
  Power,
  RefreshCw,
  ScanSearch,
  Send,
  Settings,
  Trash2,
  Volume2,
  VolumeX,
  X,
  Zap,
} from 'lucide-react';
import { memo, useDeferredValue, useEffect, useMemo, useRef, useState } from 'react';
import type { MonitorInfo, VoicePreset, WindowInfo } from '../lib/bridgeClient';
import type { SurfaceBindingState, VirtualCursorState } from '../lib/cursorStore';
import {
  LIVE_MODELS,
  getModelSpec,
  type ConnectionState,
  type ReasoningLevel,
  type VadSpeed,
} from '../lib/geminiLiveClient';
import type { SafetyMode } from '../lib/toolSchemas';
import type {
  ActionSpeedPreset,
  AppBinding,
  BrowserChoice,
  BrowserExtStatus,
  ErrorLesson,
  FeedItem,
  InstalledAppEntry,
  KeepFocusMode,
  LatencyMetrics,
  LogAnalysisSummary,
  MemoryItem,
  MemoryResetScope,
  MemoryStats,
  Playbook,
  ReaToolStatus,
  Routine,
  RoutineStep,
  SessionTelemetry,
  TeachTaskStatus,
  UserPreferences,
  WorkflowMacro,
} from '../types/app';
import { AgentView } from './AgentView';
import { BrainTab } from './BrainTab';
import { DebugLogPanel } from './DebugLogPanel';
import { MarkdownContent } from './MarkdownContent';
import { RunTrace } from './RunTrace';
import { TelemetryHud } from './TelemetryHud';
import type { DebugBundleOptions } from '../lib/sessionDebugLog';

export type SheetTab = 'chat' | 'agent' | 'brain' | 'windows' | 'vision' | 'setup' | 'steps' | 'tools' | 'shortcuts' | 'routines' | 'memory' | 'connection';

export interface CommandSheetProps {
  dashboard?: boolean;
  hasApiKey?: boolean;
  credentialsReady?: boolean;
  onStartStop?: () => void;
  activeToolVerb?: string | null;
  onCancelTask?: () => void;
  sessionSteps?: React.ReactNode;
  onSelectStepRun?: (runId: string | null) => void;
  activeTab: SheetTab;
  onTabChange: (tab: SheetTab) => void;
  connectionState: ConnectionState;
  connectionError: string | null;
  bridgeConnected: boolean;
  metrics: LatencyMetrics;
  feed: FeedItem[];
  onClearFeed: () => void;
  textDraft: string;
  onTextDraftChange: (val: string) => void;
  onTextFocusChange: (focused: boolean) => void;
  textInputFocusNonce: number;
  computerUseActive: boolean;
  onSendText: (text: string) => void;
  budgetToast: { pct: number; costUsd: number; needsConfirm: boolean } | null;
  onDismissBudgetToast: () => void;
  onPauseForBudget: () => void;
  windows: WindowInfo[];
  volumePercent: number | null;
  isMuted: boolean | null;
  onVolumeChange: (pct: number) => void;
  onRefreshWindows: () => void;
  onFocusWindow: (hwnd: number) => void;
  onSnapWindow: (hwnd: number, action: 'snap_left' | 'snap_right' | 'minimize' | 'maximize') => void;
  onCloseWindow: (hwnd: number, title: string) => void;
  monitors: MonitorInfo[];
  selectedMonitor: number;
  onSelectMonitor: (index: number) => void;
  screenStreamActive: boolean;
  onToggleScreenStream: () => void;
  screenFps: number;
  onScreenFpsChange: (fps: number) => void;
  proactiveVideo: boolean;
  onProactiveVideoChange: (val: boolean) => void;
  onCaptureScreen: () => void;
  onInspectUi: () => void;
  onClearOverlay: () => void;
  uiaElements: Array<{ name: string; type: string; source?: string; x: number; y: number }>;
  latestFrameBase64: string | null;
  apiKey: string;
  onApiKeyChange: (val: string) => void;
  rememberKey: boolean;
  onRememberKeyChange: (val: boolean) => void;
  useEphemeralTokens: boolean;
  onUseEphemeralTokensChange: (val: boolean) => void;
  keyStatus: 'idle' | 'verifying' | 'valid' | 'invalid';
  keyStatusMessage: string;
  onVerifyKey: () => void;
  model: string;
  onModelChange: (m: string) => void;
  computerUseModel: string;
  onComputerUseModelChange: (m: string) => void;
  cuProvider: 'generate' | 'generate_ref' | 'interactions' | 'vision';
  onCuProviderChange: (p: 'generate' | 'generate_ref' | 'interactions' | 'vision') => void;
  cuSpeedMode: 'turbo' | 'balanced' | 'precise';
  onCuSpeedModeChange: (m: 'turbo' | 'balanced' | 'precise') => void;
  allowServerStorage: boolean;
  onAllowServerStorageChange: (v: boolean) => void;
  telemetry: SessionTelemetry;
  workflows: WorkflowMacro[];
  onRunWorkflow: (wf: WorkflowMacro) => void;
  onCreateWorkflow: (input: { label: string; icon: WorkflowMacro['icon']; prompt: string }) => void;
  onDeleteWorkflow: (id: string) => void;
  agentBrowserAvailable: boolean;
  surfaceState: SurfaceBindingState | null;
  cursorState: VirtualCursorState | null;
  agentPreviewBase64: string | null;
  agentPreviewFrameId: string | null;
  agentLastEffect: string | null;
  onAgentPause: () => void;
  onAgentResume: () => void;
  onAgentTakeOver: () => void;
  onAgentReturnControl: () => void;
  onAgentStop: () => void;
  emergencyStopped: boolean;
  onRearmEmergencyStop: () => void;
  voices: VoicePreset[];
  selectedVoice: string;
  onSelectVoice: (v: string) => void;
  reasoningLevel: ReasoningLevel;
  onReasoningLevelChange: (r: ReasoningLevel) => void;
  vadSpeed: VadSpeed;
  onVadSpeedChange: (v: VadSpeed) => void;
  triggerMode: 'vad' | 'ptt';
  onTriggerModeChange: (m: 'vad' | 'ptt') => void;
  safetyMode: SafetyMode;
  onSafetyModeChange: (m: SafetyMode) => void;
  enableGoogleSearch: boolean;
  onEnableGoogleSearchChange: (v: boolean) => void;
  dockPosition: 'top' | 'bottom';
  onDockPositionChange: (pos: 'top' | 'bottom') => void;
  preferences: UserPreferences;
  onUpdatePreferences: (patch: Partial<UserPreferences>) => void;
  memoryItems: MemoryItem[];
  memoryStats: MemoryStats;
  appBindings: AppBinding[];
  onDeleteAppBinding: (id: string) => void;
  reaTools: ReaToolStatus | null;
  onRefreshMemory: (q?: string) => void;
  onDeleteMemoryItem: (id: string) => void;
  onResetMemory: (scope: MemoryResetScope) => void;
  onInspectActiveApp: () => void;
  errorLessons: ErrorLesson[];
  playbooks: Playbook[];
  onDeleteLesson: (id: string) => void;
  onRunPlaybook: (id: string) => void;
  onPromotePlaybook: (id: string) => void;
  onDeletePlaybook: (id: string) => void;
  browserExtStatus: BrowserExtStatus | null;
  onRefreshBrowserExt: () => void;
  onRotateBrowserExtToken: () => void;
  routines: Routine[];
  onRunRoutine: (id: string, params?: Record<string, string>) => void;
  onCreateQuickRoutine: (name: string, steps: RoutineStep[]) => void;
  onDeleteRoutine: (id: string) => void;
  // v1.10.0 Brain / Teach Tab
  teachStatus: TeachTaskStatus;
  onStartTeach: (taskName: string, narration?: string) => Promise<void> | void;
  onStopTeach: (taskName?: string) => Promise<void> | void;
  onCancelTeach: () => Promise<void> | void;
  installedApps: InstalledAppEntry[];
  onRescanInstalledApps: () => Promise<void> | void;
  onPinInstalledApp: (appId: string, pinned: boolean) => void;
  onBindInstalledAppAlias: (app: InstalledAppEntry, alias: string) => Promise<void> | void;
  onRecordCorrection: (input: {
    mistake: string;
    correct_behavior: string;
    preferred_browser?: 'default' | 'edge' | 'chrome' | 'brave' | 'firefox';
  }) => Promise<void> | void;
  logAnalysis: LogAnalysisSummary | null;
  onAnalyzeLogs: () => Promise<void> | void;
  onUpdateErrorLesson: (id: string, patch: { pinned?: boolean; status?: 'active' | 'resolved' }) => void;
  autostartEnabled: boolean;
  onToggleAutostart: (enabled: boolean) => void;
  onInstallShortcuts: () => void;
  debugSessionId: string | null;
  debugEventCount: number;
  debugErrorCount: number;
  debugWarnCount: number;
  debugLoggingHealthy: boolean;
  onCopyDebugLog: (opts?: DebugBundleOptions) => Promise<{ ok: boolean; byteSize: number; mode: 'online' | 'offline' }>;
  onDownloadDebugLog: (opts?: DebugBundleOptions) => Promise<void>;
  onFetchDebugLogPreview: (opts: DebugBundleOptions) => Promise<string>;
  onNewDebugSession: () => Promise<void> | void;
  onClearDebugLog: () => Promise<void> | void;
  onEmergencyStop: () => void;
  onQuit: () => void;
}

const LANGUAGE_PRESETS: ReadonlyArray<{
  id: string;
  mode: 'auto' | 'locked';
  code: string;
  label: string;
  display: string;
}> = [
  { id: 'auto:en-US', mode: 'auto', code: 'en-US', label: 'English (US)', display: 'Auto · Prefer English (US)' },
  { id: 'auto:en-IN', mode: 'auto', code: 'en-IN', label: 'English (India)', display: 'Auto · Prefer English (IN)' },
  { id: 'auto:hi-IN', mode: 'auto', code: 'hi-IN', label: 'Hindi', display: 'Auto · Prefer Hindi' },
  { id: 'auto:es-ES', mode: 'auto', code: 'es-ES', label: 'Spanish', display: 'Auto · Prefer Spanish' },
  { id: 'auto:auto', mode: 'auto', code: 'auto', label: 'Multilingual', display: 'Auto · Multilingual' },
  { id: 'locked:en-US', mode: 'locked', code: 'en-US', label: 'English (US)', display: 'Locked · English (US) Only' },
  { id: 'locked:hi-IN', mode: 'locked', code: 'hi-IN', label: 'Hindi', display: 'Locked · Hindi Only' },
];

const COMPUTER_USE_MODELS: ReadonlyArray<{ id: string; label: string }> = [
  { id: 'gemini-3.5-flash-lite', label: 'gemini-3.5-flash-lite (Pinned)' },
];

const TABS: ReadonlyArray<{ id: SheetTab; label: string }> = [
  { id: 'chat', label: 'Session' },
  { id: 'agent', label: 'Agent' },
  { id: 'brain', label: 'Brain' },
  { id: 'windows', label: 'Windows' },
  { id: 'vision', label: 'Vision' },
  { id: 'setup', label: 'Setup' },
];

function renderWorkflowIcon(icon: WorkflowMacro['icon']) {
  switch (icon) {
    case 'paint':
      return <Paintbrush className="h-3 w-3 text-amber-300" />;
    case 'browser':
      return <Globe className="h-3 w-3 text-cyan-300" />;
    case 'scan':
      return <ScanSearch className="h-3 w-3 text-emerald-300" />;
    case 'layout':
      return <LayoutGrid className="h-3 w-3 text-violet-300" />;
    case 'settings':
      return <Settings className="h-3 w-3 text-zinc-300" />;
    default:
      return <Zap className="h-3 w-3 text-yellow-300" />;
  }
}

const ConversationRow = memo(function ConversationRow({ item, dashboard, onSteps }: { item: FeedItem; dashboard?: boolean; onSteps?: (runId?: string) => void }) {
  const [copied, setCopied] = useState(false);
  if (item.kind === 'tool') return <div><RunTrace item={item} />{dashboard && <button type="button" className="dash-text-link" onClick={() => onSteps?.(item.trace?.runId)}>
    {item.trace?.actions?.length ? `${item.trace.actions.length} recorded actions` : 'View steps'} <ChevronRight size={13}/>
  </button>}</div>;
  if (item.kind === 'model' && item.copyable) {
    const handleCopy = () => {
      void navigator.clipboard?.writeText(item.text).then(() => {
        setCopied(true);
        window.setTimeout(() => setCopied(false), 1600);
      });
    };
    return (
      <div className="rounded-xl border border-white/[0.08] bg-[#171a21] p-3 text-[12px] text-zinc-100">
        <div className="mb-2 flex items-center justify-between gap-2 border-b border-white/[0.06] pb-1.5">
          <span className="font-mono text-[10px] text-zinc-400">
            {item.metaLabel || 'Deep Think'}
          </span>
          <button
            type="button"
            onClick={handleCopy}
            className="inline-flex items-center gap-1 rounded-md border border-white/10 bg-[#0d0f13] px-2 py-0.5 text-[10px] font-medium text-zinc-200 hover:bg-white/[0.08]"
          >
            {copied ? <Check className="h-3 w-3 text-emerald-400" /> : <Copy className="h-3 w-3" />}
            {copied ? 'Copied' : 'Copy'}
          </button>
        </div>
        <MarkdownContent text={item.text} />
      </div>
    );
  }
  if (dashboard && item.kind !== 'system') return (
    <div className={'dash-message ' + (item.kind === 'user' ? 'dash-user' : 'dash-model')}>
      {item.kind === 'model' && <span className="dash-spark" aria-hidden="true">✦</span>}
      {item.kind === 'model' ? <MarkdownContent text={item.text} /> : <p className="whitespace-pre-wrap break-words">{item.text}</p>}
    </div>
  );
  if (item.kind === 'system') {
    return <div className="py-1 text-center font-mono text-[10px] text-zinc-500">{item.text}</div>;
  }
  return (
    <div className="flex items-baseline gap-2 py-0.5 text-[12px] leading-snug">
      <span className={`w-9 shrink-0 font-mono text-[10px] uppercase tracking-wider ${item.kind === 'user' ? 'text-zinc-500' : 'text-emerald-400'}`}>
        {item.kind === 'user' ? 'You' : 'AI'}
      </span>
      <p className="min-w-0 flex-1 whitespace-pre-wrap break-words text-zinc-100">{item.text}</p>
    </div>
  );
});

export function CommandSheet(props: CommandSheetProps) {
  const { activeTab, onTabChange, connectionState, metrics, feed } = props;
  const [showKey, setShowKey] = useState(false);
  const [voiceFilter, setVoiceFilter] = useState('');
  const [addingMacro, setAddingMacro] = useState(false);
  const [macroLabel, setMacroLabel] = useState('');
  const [macroPrompt, setMacroPrompt] = useState('');
  const [customDraft, setCustomDraft] = useState(props.preferences.custom_instructions);
  const [headerDebugCopied, setHeaderDebugCopied] = useState(false);
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const followChatRef = useRef(true);
  const textInputRef = useRef<HTMLInputElement | null>(null);
  const deferredFeed = useDeferredValue(feed);
  const displayedFeed = feed.length > 0 ? deferredFeed : feed;
  const isLive = connectionState === 'live' || connectionState === 'resuming';
  const modelSpec = getModelSpec(props.model);

  useEffect(() => {
    setCustomDraft(props.preferences.custom_instructions);
  }, [props.preferences.custom_instructions]);

  useEffect(() => {
    if (props.textInputFocusNonce > 0 && activeTab === 'chat') {
      window.setTimeout(() => textInputRef.current?.focus(), 40);
    }
  }, [props.textInputFocusNonce, activeTab]);

  useEffect(() => {
    if (!props.dashboard) followChatRef.current = true;
    const body = bodyRef.current;
    if (body && activeTab !== 'chat' && !props.dashboard) body.scrollTop = 0;
  }, [activeTab, props.dashboard]);

  useEffect(() => {
    const body = bodyRef.current;
    if (body && activeTab === 'chat' && followChatRef.current) body.scrollTop = body.scrollHeight;
  }, [activeTab, displayedFeed]);

  const filteredVoices = useMemo(() => {
    const q = voiceFilter.trim().toLowerCase();
    if (!q) return props.voices;
    return props.voices.filter(
      (v) => v.name.toLowerCase().includes(q) || v.description.toLowerCase().includes(q)
    );
  }, [props.voices, voiceFilter]);

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!props.textDraft.trim() || (!isLive && !props.computerUseActive)) return;
    props.onSendText(props.textDraft);
    props.onTextDraftChange('');
  };

  const [settingsSection, setSettingsSection] = useState<string | null>(null);
  const scrollPositions = useRef(new Map<SheetTab, number>());
  useEffect(() => {
    if (activeTab === 'connection') setSettingsSection('connection');
    if (activeTab === 'setup') setSettingsSection(null);
    if (bodyRef.current) bodyRef.current.scrollTop = scrollPositions.current.get(activeTab) ?? 0;
  }, [activeTab]);
  const settingsOpen = activeTab === 'connection' ? 'connection' : settingsSection;
  const settingsGroup = (id: string, children: React.ReactNode) =>
    !props.dashboard || settingsOpen === id ? children : null;
  const dashboardNav = [
    { id: 'chat', label: 'Chat', icon: MessageSquare, tabs: ['chat'] },
    { id: 'steps', label: 'Steps', icon: ListTree, tabs: ['steps'] },
    { id: 'routines', label: 'Routines', icon: Repeat2, tabs: ['routines', 'brain'] },
    { id: 'memory', label: 'Memory', icon: BookOpen, tabs: ['memory'] },
  ] as const;
  const settingsLinks = [
    { id: 'connection', label: 'Gemini connection', description: 'API key, verification and browser companion', icon: KeyRound },
    { id: 'voice', label: 'Voice & language', description: 'Assistant voice and language policy', icon: Volume2 },
    { id: 'preferences', label: 'Preferences', description: 'Browser, speed, focus and startup', icon: SlidersHorizontal },
    { id: 'advanced', label: 'Advanced', description: 'Live model, computer use model and protocol', icon: Cpu },
    { id: 'diagnostics', label: 'Diagnostics', description: 'Performance, errors and debug logs', icon: Activity },
  ] as const;
  const currentLangPresetId = `${props.preferences.language_mode}:${props.preferences.preferred_language_code}`;

  return (
    <div className={`sheet-surface pill-no-drag flex flex-col overflow-hidden rounded-2xl ${props.dashboard ? 'dash-sheet h-full w-full flex-row rounded-none' : 'h-[540px] w-[456px]'}`}>
      {props.dashboard && <nav className="dash-rail" aria-label="Dashboard">
        {dashboardNav.map(({id, label, icon: Icon, tabs}) => <button key={id} type="button"
          aria-current={(tabs as readonly string[]).includes(activeTab) ? 'page' : undefined}
          onClick={() => { if (id === 'steps') props.onSelectStepRun?.(null); onTabChange(id); }}>
          <Icon size={20} /><span>{label}</span>
          {id === 'routines' && props.teachStatus.recording && <span className="dash-nav-indicator" aria-label="Active" />}
        </button>)}
        <div className="dash-rail-bottom">
          <button
            type="button"
            aria-current={activeTab === 'setup' || activeTab === 'connection' ? 'page' : undefined}
            onClick={() => { setSettingsSection(null); onTabChange('setup'); }}
          >
            <Settings size={20} /><span>Settings</span>
          </button>
          <button
            type="button"
            className="dash-rail-quit"
            onClick={props.onQuit}
            title={`Quit ${APP_NAME}`}
          >
            <Power size={18} /><span>Quit</span>
          </button>
        </div>
      </nav>}
      <div className="dash-content flex min-h-0 min-w-0 flex-1 flex-col">
      {/* Header (empty space is draggable; interactive tabs & buttons stay clickable) */}
      {!props.dashboard && <div
        className={`flex items-center justify-between border-b border-white/[0.08] px-3 py-2 ${props.dashboard ? 'pill-no-drag' : 'pill-drag cursor-grab active:cursor-grabbing'}`}
        title={props.dashboard ? undefined : 'Drag header to move window'}
      >
        <div className="pill-no-drag flex items-center gap-0.5 rounded-lg bg-white/[0.04] p-0.5">
          {TABS.map((t) => (
            <button
              key={t.id}
              type="button"
              onClick={() => onTabChange(t.id)}
              className={`inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium ${
                activeTab === t.id
                  ? 'bg-zinc-100 text-zinc-950'
                  : 'text-zinc-400 hover:text-zinc-100'
              }`}
            >
              {t.id === 'agent' && props.surfaceState && (
                <span className="h-1.5 w-1.5 rounded-full bg-cyan-400" />
              )}
              {t.id === 'brain' && props.teachStatus.recording && (
                <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-rose-400" />
              )}
              {props.dashboard && t.id === 'chat' ? 'Chat' : props.dashboard && t.id === 'setup' ? 'Settings' : t.label}
            </button>
          ))}
        </div>

        <div className="pill-no-drag flex items-center gap-2">
          <span className="tabular font-mono text-[10px] text-zinc-500">
            {metrics.ttfaMs !== null ? `${metrics.ttfaMs}ms` : '--'}
            {' · '}
            {metrics.lastToolMs !== null ? `${metrics.lastToolMs}ms` : '--'}
          </span>
          <button
            type="button"
            data-testid="header-copy-debug-log"
            onClick={() => {
              void props.onCopyDebugLog({ format: 'markdown', includeTranscripts: true, includeBackendLog: true, sessionOnly: true }).then((res) => {
                if (res.ok) {
                  setHeaderDebugCopied(true);
                  window.setTimeout(() => setHeaderDebugCopied(false), 1600);
                }
              });
            }}
            title={
              props.debugErrorCount > 0
                ? `Copy session debug log (${props.debugErrorCount} error${props.debugErrorCount === 1 ? '' : 's'})`
                : 'Copy session debug log for debugging agent'
            }
            aria-label="Copy session debug log"
            className="relative flex h-6 w-6 items-center justify-center rounded-md text-zinc-400 hover:bg-cyan-500/20 hover:text-cyan-300"
          >
            {headerDebugCopied ? (
              <Check className="h-3.5 w-3.5 text-emerald-400" />
            ) : (
              <Bug className="h-3.5 w-3.5" />
            )}
            {!headerDebugCopied && props.debugErrorCount > 0 && (
              <span
                className="absolute -right-0.5 -top-0.5 flex h-3 min-w-3 items-center justify-center rounded-full bg-red-500 px-0.5 font-mono text-[8px] font-bold text-white"
              >
                {props.debugErrorCount > 9 ? '9+' : props.debugErrorCount}
              </span>
            )}
          </button>
          <button
            type="button"
            onClick={props.onEmergencyStop}
            title="Emergency Stop (Ctrl+Alt+Backspace)"
            className="flex h-6 w-6 items-center justify-center rounded-md text-zinc-400 hover:bg-red-500/20 hover:text-red-400"
          >
            <OctagonAlert className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>}

      {/* Body */}
      <div ref={bodyRef} onScroll={(event) => {
        const body = event.currentTarget;
        scrollPositions.current.set(activeTab, body.scrollTop);
        if (activeTab !== 'chat') return;
        followChatRef.current = body.scrollHeight - body.scrollTop - body.clientHeight < 48;
      }} className="min-h-0 flex-1 overflow-y-auto px-3 py-2.5">
        {props.dashboard && activeTab === 'steps' && props.sessionSteps}
        {props.dashboard && activeTab === 'chat' && <div className="dash-session-bar">
          <span className={isLive ? 'text-emerald-300' : 'text-zinc-400'}>{isLive ? '● Live session' : connectionState === 'connecting' ? 'Connecting…' : 'Session idle'}</span>
          {(isLive || feed.length > 0) && <button type="button" disabled={connectionState === 'connecting'} onClick={props.onStartStop}>{isLive ? 'End session' : props.hasApiKey ? 'Start session' : 'Set up Gemini'}</button>}
        </div>}
        {props.dashboard && props.budgetToast && activeTab !== 'chat' && <div className="dash-alert">Session budget: {props.budgetToast.pct}% {props.budgetToast.needsConfirm ? '· Say Continue or Pause' : <button type="button" onClick={props.onDismissBudgetToast}>OK</button>}</div>}
        {/* SESSION TAB */}
        {(activeTab === 'chat' || activeTab === 'shortcuts') && (
          <div className="flex min-h-full flex-col">
            {!props.dashboard && <TelemetryHud telemetry={props.telemetry} />}
            {(!props.dashboard || activeTab === 'shortcuts') && <>
            {props.dashboard && <h2 className="dash-heading">Quick actions</h2>}
            {/* Quick-Action Chips & Custom Voice Workflows */}
            <div className="mb-2 flex flex-wrap items-center gap-1">
              {props.workflows.map((wf) => (
                <div
                  key={wf.id}
                  className="group inline-flex items-center gap-1 rounded-full border border-white/10 bg-white/[0.04] pl-2 pr-1.5 py-0.5 text-[10px] text-zinc-200 hover:border-white/25 hover:bg-white/[0.08]"
                >
                  <button
                    type="button"
                    onClick={() => props.onRunWorkflow(wf)}
                    className="inline-flex items-center gap-1"
                    title={wf.prompt}
                  >
                    {renderWorkflowIcon(wf.icon)}
                    <span>{wf.id === 'builtin_settings' ? 'Open Windows Settings' : wf.label}</span>
                  </button>
                  {!wf.builtin && (
                    <button
                      type="button"
                      onClick={() => props.onDeleteWorkflow(wf.id)}
                      className="rounded-full p-0.5 text-zinc-500 hover:text-red-400"
                      title="Delete macro"
                    >
                      <X className="h-2.5 w-2.5" />
                    </button>
                  )}
                </div>
              ))}
              <button
                type="button"
                onClick={() => setAddingMacro((v) => !v)}
                className="inline-flex items-center gap-0.5 rounded-full border border-dashed border-white/15 px-2 py-0.5 text-[10px] text-zinc-400 hover:border-white/30 hover:text-zinc-200"
                title="Add custom voice workflow macro"
              >
                <Plus className="h-2.5 w-2.5" />
                Macro
              </button>
            </div>

            {addingMacro && (
              <div className="mb-2 space-y-1.5 rounded-lg border border-white/10 bg-zinc-900/90 p-2 text-[11px]">
                <input
                  type="text"
                  value={macroLabel}
                  onChange={(e) => setMacroLabel(e.target.value)}
                  placeholder="Chip label (e.g. Clean Desk)"
                  maxLength={32}
                  className="w-full rounded border border-white/10 bg-zinc-950 px-2 py-1 text-[11px] text-zinc-100 outline-none"
                />
                <input
                  type="text"
                  value={macroPrompt}
                  onChange={(e) => setMacroPrompt(e.target.value)}
                  placeholder="Voice prompt / command…"
                  maxLength={300}
                  className="w-full rounded border border-white/10 bg-zinc-950 px-2 py-1 text-[11px] text-zinc-100 outline-none"
                />
                <div className="flex justify-end gap-1">
                  <button
                    type="button"
                    onClick={() => {
                      setAddingMacro(false);
                      setMacroLabel('');
                      setMacroPrompt('');
                    }}
                    className="rounded px-2 py-0.5 text-[10px] text-zinc-400 hover:text-white"
                  >
                    Cancel
                  </button>
                  <button
                    type="button"
                    disabled={!macroLabel.trim() || !macroPrompt.trim()}
                    onClick={() => {
                      props.onCreateWorkflow({ label: macroLabel.trim(), icon: 'zap', prompt: macroPrompt.trim() });
                      setAddingMacro(false);
                      setMacroLabel('');
                      setMacroPrompt('');
                    }}
                    className="rounded bg-white px-2.5 py-0.5 text-[10px] font-medium text-zinc-950 disabled:opacity-40"
                  >
                    Save
                  </button>
                </div>
              </div>
            )}
            </>}
            {activeTab === 'chat' && <>
            {props.budgetToast && (
              <div className="mb-2 flex items-center justify-between gap-2 rounded-lg border border-amber-500/35 bg-amber-950/40 px-2.5 py-1.5 text-[11px] text-amber-100">
                <span>
                  Session budget {props.budgetToast.pct}% (${props.budgetToast.costUsd.toFixed(3)} / $
                  {props.preferences.session_budget_usd.toFixed(2)})
                </span>
                <div className="flex shrink-0 items-center gap-1">
                  {props.budgetToast.needsConfirm ? (
                    <span className="rounded bg-amber-500/20 px-2 py-0.5 text-[10px] font-medium text-amber-200">
                      Say &ldquo;Continue&rdquo; or &ldquo;Pause&rdquo;
                    </span>
                  ) : (
                    <button
                      type="button"
                      onClick={props.onDismissBudgetToast}
                      className="rounded bg-white px-2 py-0.5 text-[10px] font-semibold text-zinc-950 hover:bg-zinc-200"
                    >
                      OK
                    </button>
                  )}
                </div>
              </div>
            )}
            {props.emergencyStopped && (
              <div className="mb-2.5 flex items-center justify-between gap-2 rounded-lg border border-red-500/40 bg-red-950/60 px-3 py-2 text-[11px] text-red-100">
                <span>Emergency stop latched. Desktop input is fenced.</span>
                <button
                  type="button"
                  onClick={props.onRearmEmergencyStop}
                  className="shrink-0 rounded-md bg-white px-2.5 py-1 text-[10px] font-semibold text-zinc-950 hover:bg-zinc-200"
                >
                  Re-Arm
                </button>
              </div>
            )}
            {props.connectionError && (
              <div className="mb-2.5 rounded-lg border border-red-500/35 bg-red-950/50 px-3 py-2 text-[11px] text-red-200">
                <p className="leading-relaxed">{props.connectionError}</p>
                {props.connectionError.toLowerCase().includes('quota') && props.model !== 'gemini-live-1' && (
                  <button
                    type="button"
                    onClick={() => {
                      props.onModelChange('gemini-live-1');
                      onTabChange('setup');
                    }}
                    className="mt-1.5 rounded-md bg-white px-2 py-0.5 text-[10px] font-semibold text-zinc-950 hover:bg-zinc-200"
                  >
                    Switch to gemini-live-1
                  </button>
                )}
              </div>
            )}

            {props.dashboard && props.computerUseActive && <div className="dash-alert flex items-center justify-between gap-2"><span>{props.activeToolVerb || 'Working…'}</span><button type="button" onClick={props.onCancelTask}>Stop task</button></div>}
            {props.dashboard && displayedFeed.length === 0 ? (
              <div className="dash-welcome">
                <h2>{isLive ? 'How can I help?' : props.credentialsReady === false && !props.hasApiKey ? 'Checking connection…' : props.hasApiKey ? 'Start a conversation' : 'Connect Gemini'}</h2>
                <p>{isLive ? 'Speak or type a message.' : props.hasApiKey ? 'Uses your microphone and desktop context.' : 'Add your Gemini API key to get started.'}</p>
                {!isLive && <button type="button" className="dash-primary" disabled={connectionState === 'connecting' || (props.credentialsReady === false && !props.hasApiKey)} onClick={props.onStartStop}>{connectionState === 'connecting' ? 'Connecting…' : props.hasApiKey ? 'Start session' : 'Set up Gemini'}</button>}
              </div>
            ) : displayedFeed.length === 0 ? (
              <div className="flex flex-1 flex-col items-center justify-center text-center text-[11px] text-zinc-500">
                <span>Ready · {props.model}</span>
                <span className="mt-1 font-mono text-[10px] text-zinc-600">
                  Ctrl+Shift+Space mic · Ctrl+Shift+L toggle
                </span>
              </div>
            ) : (
              <div className="space-y-1.5">
                {displayedFeed.map((item) => <ConversationRow key={item.id} item={item} dashboard={props.dashboard} onSteps={(runId) => {props.onSelectStepRun?.(runId ?? null); onTabChange('steps');}} />)}
              </div>
            )}
            </>}
          </div>
        )}

        {/* AGENT VIEW TAB (Independent Browser + Virtual Cursor) */}
        {activeTab === 'agent' && (
          <div className="flex min-h-full flex-col gap-2">
            <TelemetryHud telemetry={props.telemetry} />
            {props.surfaceState ? (
              <AgentView
                surface={props.surfaceState}
                cursor={props.cursorState}
                previewBase64={props.agentPreviewBase64}
                previewFrameId={props.agentPreviewFrameId}
                lastEffectText={props.agentLastEffect}
                onPause={props.onAgentPause}
                onResume={props.onAgentResume}
                onTakeOver={props.onAgentTakeOver}
                onReturnControl={props.onAgentReturnControl}
                onStop={props.onAgentStop}
              />
            ) : (
              <div className="flex flex-1 flex-col items-center justify-center rounded-xl border border-dashed border-white/10 bg-white/[0.02] p-5 text-center">
                <Globe className="mb-2 h-6 w-6 text-cyan-400/80" />
                <p className="text-[12px] font-medium text-zinc-100">Independent Agent Browser</p>
                <p className="mt-1 max-w-[300px] text-[11px] leading-relaxed text-zinc-400">
                  {props.agentBrowserAvailable
                    ? 'Ask Gemini to do any web task. It runs in a separate headless browser with its own virtual pointer — your mouse and keyboard stay 100% free.'
                    : 'Playwright browser runtime not detected. Explicit "on my Edge/Chrome" mode remains available.'}
                </p>
                <span className="mt-3 rounded-full border border-white/10 bg-white/[0.04] px-2.5 py-0.5 font-mono text-[10px] text-zinc-400">
                  Status: {props.agentBrowserAvailable ? 'Ready · 1440×900 CSS' : 'Unavailable'}
                </span>
              </div>
            )}
          </div>
        )}

        {/* WINDOWS TAB */}
        {(activeTab === 'brain' || activeTab === 'routines' || activeTab === 'memory') && (
          <BrainTab key={activeTab} section={activeTab === 'memory' ? 'memory' : activeTab === 'routines' ? 'routines' : undefined}
            teachStatus={props.teachStatus}
            onStartTeach={props.onStartTeach}
            onStopTeach={props.onStopTeach}
            onCancelTeach={props.onCancelTeach}
            routines={props.routines}
            onRunRoutine={props.onRunRoutine}
            onCreateQuickRoutine={props.onCreateQuickRoutine}
            onDeleteRoutine={props.onDeleteRoutine}
            playbooks={props.playbooks}
            onRunPlaybook={props.onRunPlaybook}
            onPromotePlaybook={props.onPromotePlaybook}
            onDeletePlaybook={props.onDeletePlaybook}
            installedApps={props.installedApps}
            appBindings={props.appBindings}
            onRescanInstalledApps={props.onRescanInstalledApps}
            onPinInstalledApp={props.onPinInstalledApp}
            onBindInstalledAppAlias={props.onBindInstalledAppAlias}
            onDeleteAppBinding={props.onDeleteAppBinding}
            preferences={props.preferences}
            memoryItems={props.memoryItems}
            memoryStats={props.memoryStats}
            onForgetMemory={props.onDeleteMemoryItem}
            onResetMemory={props.onResetMemory}
            onRecordCorrection={props.onRecordCorrection}
            errorLessons={props.errorLessons}
            logAnalysis={props.logAnalysis}
            onAnalyzeLogs={props.onAnalyzeLogs}
            onUpdateErrorLesson={props.onUpdateErrorLesson}
            onDeleteErrorLesson={props.onDeleteLesson}
          />
        )}

        {activeTab === 'windows' && (
          <div className="space-y-3">
            <div className="flex items-center gap-2.5 rounded-xl border border-white/[0.08] bg-white/[0.025] px-3 py-2">
              <button
                type="button"
                onClick={() => props.onVolumeChange(props.isMuted ? 50 : 0)}
                className="text-zinc-400 hover:text-white"
              >
                {props.isMuted || props.volumePercent === 0 ? (
                  <VolumeX className="h-3.5 w-3.5" />
                ) : (
                  <Volume2 className="h-3.5 w-3.5" />
                )}
              </button>
              <input
                type="range"
                min={0}
                max={100}
                value={props.volumePercent ?? 0}
                onChange={(e) => props.onVolumeChange(Number(e.target.value))}
                className="h-1 flex-1 cursor-pointer appearance-none rounded-full bg-zinc-700 accent-white"
              />
              <span className="tabular w-8 text-right font-mono text-[11px] text-zinc-200">
                {props.volumePercent ?? '--'}%
              </span>
            </div>

            <div className="flex items-center justify-between px-0.5 text-[11px] text-zinc-500">
              <span>{props.windows.length} open windows</span>
              <button
                type="button"
                onClick={props.onRefreshWindows}
                className="inline-flex items-center gap-1 text-zinc-400 hover:text-white"
              >
                <RefreshCw className="h-3 w-3" />
                Refresh
              </button>
            </div>

            <div className="space-y-1">
              {!props.bridgeConnected ? (
                <div className="rounded-lg border border-red-500/20 bg-red-500/5 p-3 text-[11px] text-red-300">
                  Win32 bridge offline.
                </div>
              ) : props.windows.length === 0 ? (
                <div className="py-10 text-center text-[11px] text-zinc-500">No visible windows.</div>
              ) : (
                props.windows.map((win) => (
                  <div
                    key={win.hwnd}
                    className={`group flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5 ${
                      win.is_active
                        ? 'border-white/20 bg-white/[0.07]'
                        : 'border-transparent hover:border-white/[0.08] hover:bg-white/[0.035]'
                    }`}
                  >
                    <button
                      type="button"
                      onClick={() => props.onFocusWindow(win.hwnd)}
                      className="flex min-w-0 flex-1 items-center gap-2 text-left"
                    >
                      <span
                        className={`h-1.5 w-1.5 shrink-0 rounded-full ${
                          win.is_active ? 'bg-emerald-500' : 'bg-zinc-600'
                        }`}
                      />
                      <div className="min-w-0 flex-1">
                        <div className="truncate text-[12px] text-zinc-100">{win.title}</div>
                        <div className="truncate font-mono text-[10px] text-zinc-500">
                          {win.process_name}
                        </div>
                      </div>
                    </button>
                    <div className="flex shrink-0 items-center gap-0.5 opacity-0 group-hover:opacity-100">
                      <button
                        type="button"
                        title="Snap left"
                        onClick={() => props.onSnapWindow(win.hwnd, 'snap_left')}
                        className="rounded p-1 text-zinc-400 hover:bg-white/10 hover:text-white"
                      >
                        <PanelLeft className="h-3 w-3" />
                      </button>
                      <button
                        type="button"
                        title="Snap right"
                        onClick={() => props.onSnapWindow(win.hwnd, 'snap_right')}
                        className="rounded p-1 text-zinc-400 hover:bg-white/10 hover:text-white"
                      >
                        <PanelRight className="h-3 w-3" />
                      </button>
                      <button
                        type="button"
                        title="Close"
                        onClick={() => props.onCloseWindow(win.hwnd, win.title)}
                        className="rounded p-1 text-zinc-400 hover:bg-red-500/20 hover:text-red-400"
                      >
                        <X className="h-3 w-3" />
                      </button>
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>
        )}

        {/* VISION TAB */}
        {activeTab === 'vision' && (
          <div className="space-y-2.5">
            <div className="flex items-center gap-2">
              <select
                value={props.selectedMonitor}
                onChange={(e) => props.onSelectMonitor(Number(e.target.value))}
                className="flex-1 rounded-lg border border-white/10 bg-zinc-900 px-2.5 py-1.5 text-[11px] text-zinc-200 outline-none"
              >
                {props.monitors.length === 0 ? (
                  <option value={1}>Display 1</option>
                ) : (
                  props.monitors.map((m) => (
                    <option key={m.index} value={m.index}>
                      Display {m.index} · {m.width}×{m.height}
                    </option>
                  ))
                )}
              </select>
              <select
                value={props.screenFps}
                onChange={(e) => props.onScreenFpsChange(Number(e.target.value))}
                className="w-20 rounded-lg border border-white/10 bg-zinc-900 px-2 py-1.5 text-[11px] text-zinc-200 outline-none"
              >
                <option value={0.5}>0.5 fps</option>
                <option value={1}>1 fps</option>
                <option value={2}>2 fps</option>
              </select>
            </div>

            <div className="grid grid-cols-4 gap-1.5">
              <button
                type="button"
                onClick={props.onToggleScreenStream}
                className={`inline-flex items-center justify-center gap-1 rounded-lg py-1.5 text-[11px] font-medium ${
                  props.screenStreamActive
                    ? 'bg-white text-zinc-950'
                    : 'border border-white/10 bg-white/[0.04] text-zinc-200 hover:bg-white/[0.08]'
                }`}
              >
                <Eye className="h-3.5 w-3.5" />
                {props.screenStreamActive ? 'Live' : 'Stream'}
              </button>
              <button
                type="button"
                onClick={props.onCaptureScreen}
                className="inline-flex items-center justify-center gap-1 rounded-lg border border-white/10 bg-white/[0.04] py-1.5 text-[11px] font-medium text-zinc-200 hover:bg-white/[0.08]"
              >
                <Camera className="h-3.5 w-3.5" />
                Snap
              </button>
              <button
                type="button"
                onClick={props.onInspectUi}
                className="inline-flex items-center justify-center gap-1 rounded-lg border border-white/10 bg-white/[0.04] py-1.5 text-[11px] font-medium text-zinc-200 hover:bg-white/[0.08]"
              >
                <ScanSearch className="h-3.5 w-3.5" />
                Scan UI
              </button>
              <button
                type="button"
                onClick={props.onClearOverlay}
                title="Clear on-screen drawings"
                className="inline-flex items-center justify-center gap-1 rounded-lg border border-white/10 bg-white/[0.04] py-1.5 text-[11px] font-medium text-zinc-200 hover:bg-white/[0.08]"
              >
                <Eraser className="h-3.5 w-3.5" />
                Clear
              </button>
            </div>

            <div className="overflow-hidden rounded-xl border border-white/10 bg-black">
              {props.latestFrameBase64 ? (
                <img
                  src={`data:image/jpeg;base64,${props.latestFrameBase64}`}
                  alt="Desktop capture"
                  className="aspect-video w-full object-cover"
                />
              ) : (
                <div className="flex aspect-video items-center justify-center text-[11px] text-zinc-600">
                  No frame captured
                </div>
              )}
            </div>

            {modelSpec.supportsProactiveVideo && (
              <div className="flex items-center justify-between text-[11px] text-zinc-400">
                <span>Proactive video commentary</span>
                <input
                  type="checkbox"
                  checked={props.proactiveVideo}
                  disabled={isLive}
                  onChange={(e) => props.onProactiveVideoChange(e.target.checked)}
                  className="h-3.5 w-3.5 accent-white"
                />
              </div>
            )}

            {metrics.lastCaptureMs !== null && (
              <div className="font-mono text-[10px] text-zinc-500">
                Last capture: {metrics.lastCaptureMs}ms (diff-dedup active)
              </div>
            )}

            {props.uiaElements.length > 0 && (
              <div className="rounded-lg border border-white/[0.08] bg-white/[0.02] p-2">
                <div className="mb-1.5 text-[10px] font-medium uppercase tracking-wider text-zinc-500">
                  Window + Taskbar Controls ({props.uiaElements.length})
                </div>
                <div className="max-h-28 space-y-1 overflow-y-auto font-mono text-[10px] text-zinc-300">
                  {props.uiaElements.slice(0, 25).map((el, i) => (
                    <div key={i} className="flex justify-between gap-2 truncate">
                      <span className="truncate">{el.name}</span>
                      <span className="shrink-0 text-zinc-500">
                        {el.source === 'taskbar' ? 'tb' : el.type} ({el.x},{el.y})
                      </span>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>
        )}

        {/* SETUP TAB */}
        {(activeTab === 'setup' || activeTab === 'connection') && (
          <div className="space-y-3 text-[11px]">
            {props.dashboard && (!settingsOpen ? (
              <div className="dash-directory">
                <h2>Settings</h2>
                <div className="dash-directory-list">
                  {settingsLinks.map(({ id, label, description, icon: Icon }) => (
                    <button
                      key={id}
                      type="button"
                      className="dash-directory-row"
                      onClick={() => {
                        setSettingsSection(id);
                        if (bodyRef.current) bodyRef.current.scrollTop = 0;
                      }}
                    >
                      <span className="dash-directory-icon">
                        <Icon size={16} />
                      </span>
                      <span>
                        <strong>{label}</strong>
                        <small>{description}</small>
                      </span>
                      <ChevronRight size={15} />
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              <>
                <button
                  type="button"
                  className="dash-back"
                  onClick={() => {
                    setSettingsSection(null);
                    onTabChange('setup');
                  }}
                >
                  <ChevronLeft size={16} /> Settings
                </button>
                <h2 className="dash-heading">{settingsLinks.find((item) => item.id === settingsOpen)?.label}</h2>
              </>
            ))}

            {props.dashboard && activeTab === 'setup' && settingsOpen === 'diagnostics' && (
              <TelemetryHud telemetry={props.telemetry} />
            )}

            {settingsGroup('connection', <>
              <div className="space-y-2.5 rounded-xl border border-white/[0.08] bg-[#171a21] p-3">
                <label className="block text-[10px] font-medium uppercase tracking-wider text-zinc-500">
                  AI Studio API Key
                </label>
                <div className="relative">
                  <input
                    type={showKey ? 'text' : 'password'}
                    value={props.apiKey}
                    onChange={(e) => props.onApiKeyChange(e.target.value)}
                    placeholder="AIza..."
                    autoComplete="off"
                    spellCheck={false}
                    className="w-full rounded-lg border border-white/10 bg-[#0d0f13] py-1.5 pl-2.5 pr-8 font-mono text-[11px] text-zinc-100 placeholder:text-zinc-600 focus:border-white/25 focus:outline-none"
                  />
                  <button
                    type="button"
                    onClick={() => setShowKey((s) => !s)}
                    className="absolute right-2 top-1/2 -translate-y-1/2 text-zinc-500 hover:text-zinc-200"
                  >
                    {showKey ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                  </button>
                </div>
                <div className="flex items-center justify-between pt-0.5">
                  <label className="flex cursor-pointer items-center gap-1.5 text-zinc-400">
                    <input
                      type="checkbox"
                      checked={props.rememberKey}
                      onChange={(e) => props.onRememberKeyChange(e.target.checked)}
                      className="h-3.5 w-3.5 accent-white"
                    />
                    Remember key on this device
                  </label>
                  <button
                    type="button"
                    disabled={!props.apiKey.trim() || props.keyStatus === 'verifying'}
                    onClick={props.onVerifyKey}
                    className="inline-flex items-center gap-1 rounded-md bg-white px-2.5 py-1 text-[11px] font-medium text-zinc-950 hover:bg-zinc-200 disabled:opacity-40"
                  >
                    {props.keyStatus === 'verifying' ? (
                      <Loader2 className="h-3 w-3 animate-spin" />
                    ) : props.keyStatus === 'valid' ? (
                      <Check className="h-3 w-3" />
                    ) : null}
                    Verify
                  </button>
                </div>
                {props.keyStatusMessage && (
                  <div
                    className={`font-mono text-[10px] ${
                      props.keyStatus === 'valid'
                        ? 'text-emerald-400'
                        : props.keyStatus === 'invalid'
                          ? 'text-red-400'
                          : 'text-zinc-400'
                    }`}
                  >
                    {props.keyStatusMessage}
                  </div>
                )}
              </div>

              <div className="space-y-2 rounded-xl border border-white/[0.08] bg-[#171a21] p-3 text-[11px]">
                <div className="flex items-center justify-between gap-2">
                  <span className="inline-flex items-center gap-1.5 text-[10px] font-medium uppercase tracking-wider text-zinc-400">
                    <Globe className="h-3.5 w-3.5 text-zinc-400" />
                    Browser Companion (MV3)
                  </span>
                  <span
                    className={`rounded-md px-2 py-0.5 font-mono text-[10px] ${
                      props.browserExtStatus?.connected
                        ? 'bg-emerald-500/15 text-emerald-300'
                        : 'bg-white/[0.06] text-zinc-400'
                    }`}
                  >
                    {props.browserExtStatus?.connected
                      ? `Connected · ${props.browserExtStatus.browser ?? 'browser'} · ${props.browserExtStatus.tab_count} tabs`
                      : 'Disconnected'}
                  </span>
                </div>
                {props.browserExtStatus?.pairing_token && (
                  <div className="flex items-center gap-1.5">
                    <input
                      type="password"
                      readOnly
                      value={props.browserExtStatus.pairing_token}
                      aria-label="Browser extension pairing token"
                      className="flex-1 rounded-lg border border-white/10 bg-[#0d0f13] px-2 py-1 font-mono text-[10px] text-zinc-300 outline-none"
                    />
                    <button
                      type="button"
                      onClick={() => void navigator.clipboard?.writeText(props.browserExtStatus?.pairing_token ?? '')}
                      className="rounded-md border border-white/10 px-2 py-1 text-[10px] text-zinc-300 hover:bg-white/[0.08]"
                    >
                      Copy Token
                    </button>
                    <button
                      type="button"
                      onClick={props.onRotateBrowserExtToken}
                      className="rounded-md border border-white/10 px-2 py-1 text-[10px] text-zinc-400 hover:text-white"
                      title="Rotate pairing token"
                    >
                      Rotate
                    </button>
                  </div>
                )}
                <div className="flex items-center justify-between gap-2 text-[10px] text-zinc-500">
                  <span className="truncate" title={props.browserExtStatus?.extension_dir}>
                    Load unpacked: {props.browserExtStatus?.extension_dir || 'extension/'}
                  </span>
                  <button
                    type="button"
                    onClick={props.onRefreshBrowserExt}
                    className="shrink-0 rounded p-1 text-zinc-400 hover:bg-white/[0.06] hover:text-white"
                    title="Refresh extension status"
                  >
                    <RefreshCw className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            </>)}

            {settingsGroup('voice', <>
              <div className="space-y-3 rounded-xl border border-white/[0.08] bg-[#171a21] p-3">
                <div className="space-y-1.5">
                  <span className="block text-[10px] font-medium uppercase tracking-wider text-zinc-500">
                    Voice
                  </span>
                  <select
                    value={props.selectedVoice}
                    disabled={isLive}
                    onChange={(e) => props.onSelectVoice(e.target.value)}
                    className="w-full rounded-lg border border-white/10 bg-[#0d0f13] px-2.5 py-1.5 text-[11px] text-zinc-200 outline-none disabled:opacity-50"
                  >
                    {filteredVoices.map((v) => (
                      <option key={v.name} value={v.name}>
                        {v.label}
                      </option>
                    ))}
                  </select>
                  {props.voices.length > 12 && (
                    <input
                      type="text"
                      value={voiceFilter}
                      onChange={(e) => setVoiceFilter(e.target.value)}
                      placeholder="Filter preset voices..."
                      className="w-full rounded-lg border border-white/10 bg-[#0d0f13] px-2.5 py-1 text-[11px] text-zinc-300 placeholder:text-zinc-600 outline-none"
                    />
                  )}
                </div>

                <div className="space-y-1.5 border-t border-white/[0.06] pt-3">
                  <span className="block text-[10px] font-medium uppercase tracking-wider text-zinc-500">
                    Language Policy
                  </span>
                  <select
                    value={
                      LANGUAGE_PRESETS.some((p) => p.id === currentLangPresetId)
                        ? currentLangPresetId
                        : 'auto:en-US'
                    }
                    onChange={(e) => {
                      const preset = LANGUAGE_PRESETS.find((p) => p.id === e.target.value);
                      if (preset) {
                        props.onUpdatePreferences({
                          language_mode: preset.mode,
                          preferred_language_code: preset.code,
                          preferred_language_label: preset.label,
                        });
                      }
                    }}
                    className="w-full rounded-lg border border-white/10 bg-[#0d0f13] px-2.5 py-1.5 text-[11px] text-zinc-200 outline-none"
                  >
                    {LANGUAGE_PRESETS.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.display}
                      </option>
                    ))}
                  </select>
                </div>
              </div>
            </>)}

            {settingsGroup('preferences', <>
              <div className="space-y-3 rounded-xl border border-white/[0.08] bg-[#171a21] p-3">
                <div className="space-y-1.5">
                  <span className="block text-[10px] font-medium uppercase tracking-wider text-zinc-500">
                    Preferred Browser
                  </span>
                  <select
                    value={props.preferences.preferred_browser}
                    onChange={(e) =>
                      props.onUpdatePreferences({ preferred_browser: e.target.value as BrowserChoice })
                    }
                    className="w-full rounded-lg border border-white/10 bg-[#0d0f13] px-2.5 py-1.5 text-[11px] text-zinc-200 outline-none"
                  >
                    <option value="default">Windows Default</option>
                    <option value="chrome">Google Chrome</option>
                    <option value="edge">Microsoft Edge</option>
                    <option value="brave">Brave</option>
                    <option value="firefox">Firefox</option>
                  </select>
                </div>

                <div className="grid grid-cols-2 gap-2.5">
                  <div className="space-y-1.5">
                    <span className="block text-[10px] font-medium uppercase tracking-wider text-zinc-500">
                      Action Speed
                    </span>
                    <select
                      value={props.preferences.action_speed}
                      onChange={(e) =>
                        props.onUpdatePreferences({ action_speed: e.target.value as ActionSpeedPreset })
                      }
                      className="w-full rounded-lg border border-white/10 bg-[#0d0f13] px-2.5 py-1.5 text-[11px] text-zinc-200 outline-none"
                    >
                      <option value="deliberate">Deliberate</option>
                      <option value="balanced">Balanced</option>
                      <option value="fast">Fast</option>
                    </select>
                  </div>
                  <div className="space-y-1.5">
                    <span className="block text-[10px] font-medium uppercase tracking-wider text-zinc-500">
                      Keep Focus
                    </span>
                    <select
                      value={props.preferences.keep_focus_mode}
                      onChange={(e) =>
                        props.onUpdatePreferences({ keep_focus_mode: e.target.value as KeepFocusMode })
                      }
                      className="w-full rounded-lg border border-white/10 bg-[#0d0f13] px-2.5 py-1.5 text-[11px] text-zinc-200 outline-none"
                    >
                      <option value="automatic">Automatic</option>
                      <option value="always_pill">Always Pill</option>
                      <option value="yield_to_target">Yield to Target</option>
                    </select>
                  </div>
                </div>

                <div className="grid grid-cols-2 gap-2.5">
                  <label className="flex cursor-pointer items-center justify-between rounded-lg border border-white/[0.08] bg-[#0d0f13] px-2.5 py-2 text-[11px] text-zinc-300">
                    <span>Ghost Agent Cursor</span>
                    <input
                      type="checkbox"
                      checked={props.preferences.show_ghost_cursor}
                      onChange={(e) => props.onUpdatePreferences({ show_ghost_cursor: e.target.checked })}
                      className="h-3.5 w-3.5 accent-white"
                    />
                  </label>
                  <div className="flex items-center justify-between gap-2 rounded-lg border border-white/[0.08] bg-[#0d0f13] px-2.5 py-1.5 text-[11px] text-zinc-300">
                    <span>Budget $</span>
                    <input
                      type="number"
                      min={0}
                      max={500}
                      step={0.5}
                      value={props.preferences.session_budget_usd}
                      onChange={(e) =>
                        props.onUpdatePreferences({
                          session_budget_usd: Math.max(0, Number(e.target.value) || 0),
                        })
                      }
                      className="w-16 rounded border border-white/10 bg-[#171a21] px-1.5 py-0.5 text-right font-mono text-[11px] text-zinc-100 outline-none"
                      title="0 = disabled; alerts at 10/25/50/75/90%"
                    />
                  </div>
                </div>

                <div className="space-y-1.5 border-t border-white/[0.06] pt-3">
                  <div className="flex items-center justify-between">
                    <span className="text-[10px] font-medium uppercase tracking-wider text-zinc-500">
                      Custom Instructions
                    </span>
                    {customDraft !== props.preferences.custom_instructions && (
                      <button
                        type="button"
                        onClick={() => props.onUpdatePreferences({ custom_instructions: customDraft })}
                        className="rounded bg-white px-2 py-0.5 text-[10px] font-semibold text-zinc-950 hover:bg-zinc-200"
                      >
                        Save
                      </button>
                    )}
                  </div>
                  <textarea
                    rows={3}
                    value={customDraft}
                    maxLength={2000}
                    onChange={(e) => setCustomDraft(e.target.value)}
                    onBlur={() => {
                      if (customDraft !== props.preferences.custom_instructions) {
                        props.onUpdatePreferences({ custom_instructions: customDraft });
                      }
                    }}
                    placeholder="E.g. Always keep replies concise, prefer VS Code shortcuts, never auto-send emails…"
                    className="w-full resize-none rounded-lg border border-white/10 bg-[#0d0f13] px-2.5 py-2 text-[11px] text-zinc-200 placeholder:text-zinc-600 outline-none"
                  />
                </div>
              </div>

              <div className="divide-y divide-white/[0.06] rounded-xl border border-white/[0.08] bg-[#171a21] px-3 text-zinc-300">
                <label className="flex cursor-pointer items-center justify-between py-2.5">
                  <span>Ephemeral token auth (v1beta)</span>
                  <input
                    type="checkbox"
                    checked={props.useEphemeralTokens}
                    disabled={isLive}
                    onChange={(e) => props.onUseEphemeralTokensChange(e.target.checked)}
                    className="h-3.5 w-3.5 accent-white"
                  />
                </label>
                {window.pillBridge?.isElectron && (
                  <>
                    <label className="flex cursor-pointer items-center justify-between py-2.5">
                      <span>Start with Windows (silent tray)</span>
                      <input
                        type="checkbox"
                        checked={props.autostartEnabled}
                        onChange={(e) => props.onToggleAutostart(e.target.checked)}
                        className="h-3.5 w-3.5 accent-white"
                      />
                    </label>
                    <div className="flex items-center justify-between py-2.5">
                      <span>Console-free Windows shortcuts</span>
                      <button
                        type="button"
                        onClick={props.onInstallShortcuts}
                        className="rounded-md border border-white/10 bg-white/[0.05] px-2.5 py-1 text-[10px] text-zinc-200 hover:bg-white/[0.12]"
                      >
                        Install Start Menu & Desktop
                      </button>
                    </div>
                  </>
                )}
                <div className="flex items-center justify-between py-2.5">
                  <span>Pill dock position</span>
                  <div className="flex gap-1 rounded-md bg-[#0d0f13] p-0.5">
                    {(['top', 'bottom'] as const).map((pos) => (
                      <button
                        key={pos}
                        type="button"
                        onClick={() => props.onDockPositionChange(pos)}
                        className={`rounded px-2.5 py-0.5 text-[10px] capitalize ${
                          props.dockPosition === pos ? 'bg-zinc-100 text-zinc-950 font-medium' : 'text-zinc-400 hover:text-zinc-200'
                        }`}
                      >
                        {pos}
                      </button>
                    ))}
                  </div>
                </div>
              </div>
            </>)}

            {settingsGroup('advanced', <>
              <div className="space-y-3 rounded-xl border border-white/[0.08] bg-[#171a21] p-3">
                <div className="space-y-1.5">
                  <span className="block text-[10px] font-medium uppercase tracking-wider text-zinc-500">
                    Live Model
                  </span>
                  <select
                    value={props.model}
                    disabled={isLive}
                    onChange={(e) => props.onModelChange(e.target.value)}
                    className="w-full rounded-lg border border-white/10 bg-[#0d0f13] px-2.5 py-1.5 text-[11px] text-zinc-200 outline-none disabled:opacity-50"
                  >
                    {LIVE_MODELS.map((m) => (
                      <option key={m.id} value={m.id}>
                        {m.label}
                      </option>
                    ))}
                  </select>
                </div>

                <div className="space-y-1.5 border-t border-white/[0.06] pt-3">
                  <span className="block text-[10px] font-medium uppercase tracking-wider text-zinc-500">
                    Computer Use Model
                  </span>
                  <select
                    value={props.computerUseModel}
                    onChange={(e) => props.onComputerUseModelChange(e.target.value)}
                    className="w-full rounded-lg border border-white/10 bg-[#0d0f13] px-2.5 py-1.5 text-[11px] text-zinc-200 outline-none"
                  >
                    {COMPUTER_USE_MODELS.map((m) => (
                      <option key={m.id} value={m.id}>
                        {m.label}
                      </option>
                    ))}
                  </select>
                </div>

                <div className="space-y-1.5 border-t border-white/[0.06] pt-3">
                  <span className="block text-[10px] font-medium uppercase tracking-wider text-zinc-500">
                    CU Protocol
                  </span>
                  <select
                    value={props.cuProvider}
                    onChange={(e) =>
                      props.onCuProviderChange(
                        e.target.value as 'generate' | 'generate_ref' | 'interactions' | 'vision'
                      )
                    }
                    className="w-full rounded-lg border border-white/10 bg-[#0d0f13] px-2.5 py-1.5 text-[11px] text-zinc-200 outline-none"
                  >
                    <option value="generate">GenerateContent (Control)</option>
                    <option value="generate_ref">GenerateContent ($ref)</option>
                    <option value="interactions">Interactions (Stateful)</option>
                    <option value="vision">Vision Tools (Fallback)</option>
                  </select>
                </div>
              </div>
            </>)}

            {settingsGroup('diagnostics', <>
              <DebugLogPanel
                sessionId={props.debugSessionId}
                eventCount={props.debugEventCount}
                errorCount={props.debugErrorCount}
                warnCount={props.debugWarnCount}
                loggingHealthy={props.debugLoggingHealthy}
                onCopy={props.onCopyDebugLog}
                onDownload={props.onDownloadDebugLog}
                onFetchPreview={props.onFetchDebugLogPreview}
                onNewSession={props.onNewDebugSession}
                onClear={props.onClearDebugLog}
              />
            </>)}
          </div>
        )}
      </div>

      {activeTab === 'chat' && (!props.dashboard || isLive || props.computerUseActive || feed.length > 0) && (
        <form
          onSubmit={handleSubmit}
          className="flex items-center gap-1.5 border-t border-white/[0.08] px-2.5 py-2"
        >
          <input
            ref={textInputRef}
            type="text"
            value={props.textDraft}
            disabled={!isLive && !props.computerUseActive}
            onFocus={() => props.onTextFocusChange(true)}
            onBlur={() => props.onTextFocusChange(false)}
            onChange={(e) => props.onTextDraftChange(e.target.value)}
            placeholder={
              props.computerUseActive
                ? 'Steer active task (Enter)…'
                : isLive
                  ? 'Type command…'
                  : 'Start session to chat'
            }
            className="flex-1 rounded-lg border border-white/10 bg-zinc-900 px-2.5 py-1.5 text-[12px] text-zinc-100 placeholder:text-zinc-600 focus:border-white/25 focus:outline-none disabled:opacity-50"
          />
          {feed.length > 0 && (
            <button
              type="button"
              onClick={props.onClearFeed}
              title="Clear log"
              className="flex h-7 w-7 items-center justify-center rounded-lg text-zinc-500 hover:bg-white/10 hover:text-zinc-200"
            >
              <Trash2 className="h-3.5 w-3.5" />
            </button>
          )}
          <button
            type="submit"
            disabled={(!isLive && !props.computerUseActive) || !props.textDraft.trim()}
            className="flex h-7 w-7 items-center justify-center rounded-lg bg-white text-zinc-950 hover:bg-zinc-200 disabled:opacity-30"
          >
            <Send className="h-3.5 w-3.5" />
          </button>
        </form>
      )}
      </div>
    </div>
  );
}
