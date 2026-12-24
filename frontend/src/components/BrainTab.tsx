/**
 * Redesigned Routines & Memory panel (v1.13.0).
 *
 * Clean, uncluttered desktop utility UI with zero duplicate buckets:
 * - Routines: Saved vs Detected tabs + collapsible New Routine (Teach-by-Demo or Quick Routine).
 * - Memory: Rules (with collapsible Add Rule + search), Context (standing preferences + guardrails),
 *   and Apps (searchable installed apps + voice aliases).
 */

import React, { useMemo, useState } from 'react';
import {
  AppWindow,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Circle,
  Pin,
  Play,
  Plus,
  RefreshCw,
  Search,
  Square,
  Trash2,
  X,
} from 'lucide-react';
import type {
  AppBinding,
  ErrorLesson,
  InstalledAppEntry,
  LogAnalysisSummary,
  MemoryItem,
  MemoryResetScope,
  MemoryStats,
  Playbook,
  Routine,
  RoutineStep,
  TeachTaskStatus,
  UserPreferences,
} from '../types/app';

export type BrainSubTab = 'teach' | 'apps' | 'memory' | 'logs';

export interface BrainTabProps {
  section?: 'routines' | 'memory';
  teachStatus: TeachTaskStatus;
  onStartTeach: (taskName: string, narration?: string) => Promise<void> | void;
  onStopTeach: (taskName?: string) => Promise<void> | void;
  onCancelTeach: () => Promise<void> | void;

  routines: Routine[];
  onRunRoutine: (id: string, params?: Record<string, string>) => void;
  onCreateQuickRoutine?: (name: string, steps: RoutineStep[]) => void;
  onDeleteRoutine: (id: string) => void;

  playbooks: Playbook[];
  onRunPlaybook: (id: string) => void;
  onPromotePlaybook: (id: string) => void;
  onDeletePlaybook: (id: string) => void;

  installedApps: InstalledAppEntry[];
  appBindings: AppBinding[];
  onRescanInstalledApps: () => Promise<void> | void;
  onPinInstalledApp: (appId: string, pinned: boolean) => void;
  onBindInstalledAppAlias: (app: InstalledAppEntry, alias: string) => Promise<void> | void;
  onDeleteAppBinding: (id: string) => void;

  preferences: UserPreferences;
  memoryItems: MemoryItem[];
  memoryStats: MemoryStats;
  onForgetMemory: (id: string) => void;
  onResetMemory: (scope: MemoryResetScope) => void;
  onRecordCorrection: (input: {
    mistake: string;
    correct_behavior: string;
    preferred_browser?: 'default' | 'edge' | 'chrome' | 'brave' | 'firefox';
  }) => Promise<void> | void;

  errorLessons: ErrorLesson[];
  logAnalysis: LogAnalysisSummary | null;
  onAnalyzeLogs: () => Promise<void> | void;
  onUpdateErrorLesson: (
    id: string,
    patch: { pinned?: boolean; status?: 'active' | 'resolved' }
  ) => void;
  onDeleteErrorLesson: (id: string) => void;
}

export const BrainTab: React.FC<BrainTabProps> = (props) => {
  const [subTab, setSubTab] = useState<BrainSubTab>(props.section === 'memory' ? 'memory' : 'teach');
  const [routineTab, setRoutineTab] = useState<'saved' | 'detected'>('saved');
  const [memoryTab, setMemoryTab] = useState<'rules' | 'context' | 'apps'>('rules');

  // Routines creation state
  const [showNewRoutine, setShowNewRoutine] = useState(false);
  const [newRoutineMode, setNewRoutineMode] = useState<'teach' | 'quick'>('teach');
  const [teachName, setTeachName] = useState('');
  const [teachNarration, setTeachNarration] = useState('');
  const [teachBusy, setTeachBusy] = useState(false);
  const [quickName, setQuickName] = useState('');
  const [quickKind, setQuickKind] = useState<'open_url' | 'launch_app' | 'web_search'>('open_url');
  const [quickTarget, setQuickTarget] = useState('');
  const [expandedRoutineId, setExpandedRoutineId] = useState<string | null>(null);
  const [routineParams, setRoutineParams] = useState<Record<string, Record<string, string>>>({});

  // Memory state
  const [memoryQuery, setMemoryQuery] = useState('');
  const [showAddRule, setShowAddRule] = useState(false);
  const [mistakeDraft, setMistakeDraft] = useState('');
  const [fixDraft, setFixDraft] = useState('');
  const [savingRule, setSavingRule] = useState(false);

  // Installed Apps state
  const [appQuery, setAppQuery] = useState('');
  const [rescanning, setRescanning] = useState(false);
  const [bindingAppId, setBindingAppId] = useState<string | null>(null);
  const [aliasDraft, setAliasDraft] = useState('');

  // Log analysis state
  const [analyzingLogs, setAnalyzingLogs] = useState(false);

  const filteredMemory = useMemo(() => {
    const q = memoryQuery.trim().toLowerCase();
    if (!q) return props.memoryItems.slice(0, 40);
    return props.memoryItems
      .filter(
        (m) =>
          m.title.toLowerCase().includes(q) ||
          m.content.toLowerCase().includes(q) ||
          m.category.toLowerCase().includes(q)
      )
      .slice(0, 40);
  }, [props.memoryItems, memoryQuery]);

  const filteredInstalled = useMemo(() => {
    const q = appQuery.trim().toLowerCase();
    if (!q) return props.installedApps.slice(0, 60);
    return props.installedApps
      .filter(
        (a) =>
          a.display_name.toLowerCase().includes(q) ||
          a.process_name.toLowerCase().includes(q) ||
          a.source.toLowerCase().includes(q)
      )
      .slice(0, 60);
  }, [props.installedApps, appQuery]);

  const handleStartTeach = async () => {
    const name = teachName.trim() || 'My Taught Task';
    setTeachBusy(true);
    try {
      await props.onStartTeach(name, teachNarration.trim());
    } finally {
      setTeachBusy(false);
    }
  };

  const handleStopTeach = async () => {
    setTeachBusy(true);
    try {
      await props.onStopTeach(teachName.trim() || undefined);
      setTeachName('');
      setTeachNarration('');
      setShowNewRoutine(false);
    } finally {
      setTeachBusy(false);
    }
  };

  const handleCreateQuick = (e: React.FormEvent) => {
    e.preventDefault();
    const n = quickName.trim();
    const t = quickTarget.trim();
    if (!n || !t || !props.onCreateQuickRoutine) return;
    const step: RoutineStep =
      quickKind === 'open_url'
        ? { kind: 'open_url', args: { url: t, same_tab: false }, label: `Open ${t}` }
        : quickKind === 'launch_app'
          ? { kind: 'launch_app', args: { target: t }, label: `Launch ${t}` }
          : { kind: 'web_search', args: { query: t, engine: 'youtube', same_tab: true }, label: `YouTube: ${t}` };
    props.onCreateQuickRoutine(n, [step]);
    setQuickName('');
    setQuickTarget('');
    setShowNewRoutine(false);
  };

  const handleRescan = async () => {
    setRescanning(true);
    try {
      await props.onRescanInstalledApps();
    } finally {
      setRescanning(false);
    }
  };

  const handleAnalyze = async () => {
    setAnalyzingLogs(true);
    try {
      await props.onAnalyzeLogs();
    } finally {
      setAnalyzingLogs(false);
    }
  };

  const handleAddRule = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!fixDraft.trim()) return;
    setSavingRule(true);
    try {
      await props.onRecordCorrection({
        mistake: mistakeDraft.trim() || 'Default behavior',
        correct_behavior: fixDraft.trim(),
      });
      setMistakeDraft('');
      setFixDraft('');
      setShowAddRule(false);
    } finally {
      setSavingRule(false);
    }
  };

  const showRoutinesView = props.section === 'routines' || (!props.section && subTab === 'teach');
  const showMemoryView = props.section === 'memory' || (!props.section && subTab !== 'teach');

  const activeMemoryTab = props.section
    ? memoryTab
    : subTab === 'apps'
      ? 'apps'
      : subTab === 'logs'
        ? 'context'
        : 'rules';

  return (
    <div className="space-y-3.5 text-[12.5px]">
      {/* Legacy pill-sheet sub-nav (only when section is not scoped) */}
      {!props.section && (
        <div className="flex items-center gap-4 border-b border-white/[0.08]">
          {(
            [
              { id: 'teach', label: 'Routines', count: props.routines.length },
              { id: 'memory', label: 'Rules', count: props.memoryItems.length },
              { id: 'logs', label: 'Context', count: props.errorLessons.length },
              { id: 'apps', label: 'Apps', count: props.installedApps.length },
            ] as const
          ).map((t) => (
            <button
              key={t.id}
              type="button"
              onClick={() => setSubTab(t.id)}
              className={`pb-2 text-[12px] font-medium border-b-2 transition-colors ${
                subTab === t.id
                  ? 'border-[#60a5fa] text-[#eceef2]'
                  : 'border-transparent text-[#8e95a4] hover:text-[#eceef2]'
              }`}
            >
              {t.label} <span className="text-[#5d6472] ml-0.5">{t.count}</span>
            </button>
          ))}
        </div>
      )}

      {/* ================================================================= */}
      {/* ROUTINES VIEW                                                     */}
      {/* ================================================================= */}
      {showRoutinesView && (
        <div className="space-y-3.5">
          <div className="flex items-start justify-between gap-2">
            <div>
              <h2 className="text-[15px] font-semibold tracking-[-0.01em] text-[#eceef2]">Routines</h2>
              <p className="text-[12px] text-[#8e95a4] mt-0.5">
                Show Gemini a repeatable task once, then replay it anytime.
              </p>
            </div>
            {!props.teachStatus.recording && (
              <button
                type="button"
                onClick={() => setShowNewRoutine((v) => !v)}
                className="inline-flex shrink-0 items-center gap-1 rounded-md bg-[#2563eb] px-2.5 py-1.5 text-[12px] font-medium text-white hover:bg-[#1d4ed8] transition-colors"
              >
                <Plus className="h-3.5 w-3.5" />
                <span>New routine</span>
              </button>
            )}
          </div>

          {/* Active recording state OR collapsible creation panel */}
          {(props.teachStatus.recording || showNewRoutine) && (
            <div className="rounded-lg border border-white/[0.08] bg-[#171a21] p-3.5 space-y-3">
              {props.teachStatus.recording ? (
                <div className="space-y-2.5">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-medium text-[#eceef2]">Recording demonstration</span>
                    <span className="inline-flex items-center gap-1.5 rounded-full bg-rose-500/15 px-2 py-0.5 text-[11px] font-medium text-rose-300">
                      <Circle className="h-2 w-2 animate-pulse fill-rose-400 text-rose-400" />
                      Recording · {props.teachStatus.step_count} steps
                    </span>
                  </div>
                  <p className="text-[12px] text-[#8e95a4]">
                    Demonstrating <span className="font-medium text-[#eceef2]">{props.teachStatus.task_name}</span>.
                    Perform the task normally on Windows, then click Stop &amp; Save.
                  </p>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      disabled={teachBusy}
                      onClick={handleStopTeach}
                      className="inline-flex flex-1 items-center justify-center gap-1.5 rounded-md bg-emerald-600 px-3 py-1.5 text-[12px] font-medium text-white hover:bg-emerald-500 disabled:opacity-50"
                    >
                      <Square className="h-3 w-3 fill-current" />
                      Stop &amp; Save Task
                    </button>
                    <button
                      type="button"
                      onClick={() => props.onCancelTeach()}
                      className="inline-flex items-center justify-center gap-1 rounded-md border border-white/[0.1] px-3 py-1.5 text-[12px] text-[#8e95a4] hover:text-[#eceef2]"
                    >
                      <X className="h-3.5 w-3.5" />
                      Cancel
                    </button>
                  </div>
                </div>
              ) : (
                <div className="space-y-3">
                  <div className="flex items-center justify-between">
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        onClick={() => setNewRoutineMode('teach')}
                        className={`rounded-md px-2 py-1 text-[11.5px] font-medium transition-colors ${
                          newRoutineMode === 'teach'
                            ? 'bg-white/[0.08] text-[#eceef2]'
                            : 'text-[#8e95a4] hover:text-[#eceef2]'
                        }`}
                      >
                        Record by showing
                      </button>
                      {props.onCreateQuickRoutine && (
                        <button
                          type="button"
                          onClick={() => setNewRoutineMode('quick')}
                          className={`rounded-md px-2 py-1 text-[11.5px] font-medium transition-colors ${
                            newRoutineMode === 'quick'
                              ? 'bg-white/[0.08] text-[#eceef2]'
                              : 'text-[#8e95a4] hover:text-[#eceef2]'
                          }`}
                        >
                          Quick action
                        </button>
                      )}
                    </div>
                    <button
                      type="button"
                      onClick={() => setShowNewRoutine(false)}
                      className="text-[#8e95a4] hover:text-[#eceef2]"
                      aria-label="Close new routine panel"
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  </div>

                  {newRoutineMode === 'teach' ? (
                    <div className="space-y-2.5">
                      <input
                        type="text"
                        value={teachName}
                        onChange={(e) => setTeachName(e.target.value)}
                        placeholder="Routine name (e.g. Export Weekly Report)"
                        className="w-full rounded-md border border-white/[0.09] bg-[#111318] px-2.5 py-1.5 text-[12px] text-[#eceef2] placeholder-[#5d6472] focus:border-[#60a5fa] focus:outline-none"
                      />
                      <input
                        type="text"
                        value={teachNarration}
                        onChange={(e) => setTeachNarration(e.target.value)}
                        placeholder="Optional hint (e.g. search song and click play)"
                        className="w-full rounded-md border border-white/[0.09] bg-[#111318] px-2.5 py-1.5 text-[12px] text-[#eceef2] placeholder-[#5d6472] focus:border-[#60a5fa] focus:outline-none"
                      />
                      <div className="flex justify-end gap-2">
                        <button
                          type="button"
                          onClick={() => setShowNewRoutine(false)}
                          className="rounded-md px-3 py-1.5 text-[12px] text-[#8e95a4] hover:text-[#eceef2]"
                        >
                          Cancel
                        </button>
                        <button
                          type="button"
                          disabled={teachBusy}
                          onClick={handleStartTeach}
                          className="inline-flex items-center gap-1.5 rounded-md bg-[#2563eb] px-3 py-1.5 text-[12px] font-medium text-white hover:bg-[#1d4ed8] disabled:opacity-50"
                        >
                          <Circle className="h-2.5 w-2.5 fill-white text-white" />
                          Start recording
                        </button>
                      </div>
                    </div>
                  ) : (
                    <form onSubmit={handleCreateQuick} className="space-y-2.5">
                      <input
                        type="text"
                        value={quickName}
                        onChange={(e) => setQuickName(e.target.value)}
                        placeholder="Routine name (e.g. Morning Docs)"
                        className="w-full rounded-md border border-white/[0.09] bg-[#111318] px-2.5 py-1.5 text-[12px] text-[#eceef2] placeholder-[#5d6472] focus:border-[#60a5fa] focus:outline-none"
                      />
                      <div className="flex gap-2">
                        <select
                          value={quickKind}
                          onChange={(e) => setQuickKind(e.target.value as 'open_url' | 'launch_app' | 'web_search')}
                          className="rounded-md border border-white/[0.09] bg-[#111318] px-2 py-1.5 text-[12px] text-[#eceef2] focus:border-[#60a5fa] focus:outline-none"
                        >
                          <option value="open_url">Open URL</option>
                          <option value="launch_app">Launch App</option>
                          <option value="web_search">YouTube Search</option>
                        </select>
                        <input
                          type="text"
                          value={quickTarget}
                          onChange={(e) => setQuickTarget(e.target.value)}
                          placeholder={
                            quickKind === 'open_url'
                              ? 'https://example.com'
                              : quickKind === 'launch_app'
                                ? 'Spotify'
                                : 'lofi beats'
                          }
                          className="min-w-0 flex-1 rounded-md border border-white/[0.09] bg-[#111318] px-2.5 py-1.5 text-[12px] text-[#eceef2] placeholder-[#5d6472] focus:border-[#60a5fa] focus:outline-none"
                        />
                      </div>
                      <div className="flex justify-end gap-2">
                        <button
                          type="button"
                          onClick={() => setShowNewRoutine(false)}
                          className="rounded-md px-3 py-1.5 text-[12px] text-[#8e95a4] hover:text-[#eceef2]"
                        >
                          Cancel
                        </button>
                        <button
                          type="submit"
                          disabled={!quickName.trim() || !quickTarget.trim()}
                          className="rounded-md bg-[#2563eb] px-3 py-1.5 text-[12px] font-medium text-white hover:bg-[#1d4ed8] disabled:opacity-40"
                        >
                          Save routine
                        </button>
                      </div>
                    </form>
                  )}
                </div>
              )}
            </div>
          )}

          {/* Clean Underline Tabs: Saved vs Detected */}
          <div className="flex items-center gap-4 border-b border-white/[0.08]">
            <button
              type="button"
              onClick={() => setRoutineTab('saved')}
              className={`pb-2 text-[12.5px] font-medium border-b-2 transition-colors ${
                routineTab === 'saved'
                  ? 'border-[#60a5fa] text-[#eceef2]'
                  : 'border-transparent text-[#8e95a4] hover:text-[#eceef2]'
              }`}
            >
              Saved <span className="text-[#5d6472] ml-0.5">{props.routines.length}</span>
            </button>
            <button
              type="button"
              onClick={() => setRoutineTab('detected')}
              className={`pb-2 text-[12.5px] font-medium border-b-2 transition-colors ${
                routineTab === 'detected'
                  ? 'border-[#60a5fa] text-[#eceef2]'
                  : 'border-transparent text-[#8e95a4] hover:text-[#eceef2]'
              }`}
            >
              Detected <span className="text-[#5d6472] ml-0.5">{props.playbooks.length}</span>
            </button>
          </div>

          {/* Saved Routines List */}
          {routineTab === 'saved' && (
            props.routines.length === 0 ? (
              <div className="rounded-lg border border-white/[0.08] bg-[#171a21] p-5 text-center">
                <p className="text-[13px] font-medium text-[#eceef2]">No saved routines</p>
                <p className="text-[12px] text-[#8e95a4] mt-1">
                  Click New routine to show Gemini a repeatable task once, or say &ldquo;Watch me do X&rdquo;.
                </p>
              </div>
            ) : (
              <div className="rounded-lg border border-white/[0.08] bg-[#171a21] divide-y divide-white/[0.06] overflow-hidden">
                {props.routines.map((rt) => {
                  const paramMap = routineParams[rt.id] ?? {};
                  const expanded = expandedRoutineId === rt.id;
                  return (
                    <div key={rt.id} className="p-3 space-y-2">
                      <div className="flex items-start justify-between gap-2">
                        <button
                          type="button"
                          onClick={() => setExpandedRoutineId(expanded ? null : rt.id)}
                          className="min-w-0 flex-1 text-left group"
                        >
                          <div className="flex items-center gap-1.5">
                            {expanded ? (
                              <ChevronDown className="h-3.5 w-3.5 shrink-0 text-[#5d6472] group-hover:text-[#eceef2]" />
                            ) : (
                              <ChevronRight className="h-3.5 w-3.5 shrink-0 text-[#5d6472] group-hover:text-[#eceef2]" />
                            )}
                            <span className="truncate text-[13px] font-medium text-[#eceef2]">{rt.name}</span>
                          </div>
                          <div className="pl-5 mt-0.5 text-[11.5px] text-[#8e95a4] truncate">
                            {rt.steps.length} {rt.steps.length === 1 ? 'step' : 'steps'}
                            {rt.trigger_phrases && rt.trigger_phrases.length > 0
                              ? ` · “${rt.trigger_phrases[0]}”`
                              : ''}
                          </div>
                        </button>
                        <div className="flex shrink-0 items-center gap-1">
                          <button
                            type="button"
                            onClick={() => props.onRunRoutine(rt.id, paramMap)}
                            className="inline-flex h-7 items-center gap-1 rounded-md bg-white/[0.06] px-2.5 text-[12px] font-medium text-[#eceef2] hover:bg-[#2563eb] transition-colors"
                          >
                            <Play className="h-3 w-3" />
                            <span>Run</span>
                          </button>
                          <button
                            type="button"
                            onClick={() => props.onDeleteRoutine(rt.id)}
                            title="Delete routine"
                            className="flex h-7 w-7 items-center justify-center rounded-md text-[#5d6472] hover:bg-red-500/10 hover:text-red-400 transition-colors"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </button>
                        </div>
                      </div>

                      {expanded && rt.steps.length > 0 && (
                        <ol className="ml-1.5 border-l border-white/[0.08] pl-4 space-y-1">
                          {rt.steps.map((st, idx) => (
                            <li key={idx} className="text-[11.5px] text-[#8e95a4]">
                              <span className="font-mono text-[#5d6472] mr-1.5">{idx + 1}.</span>
                              {st.label || st.kind}
                            </li>
                          ))}
                        </ol>
                      )}

                      {rt.parameters && rt.parameters.length > 0 && (
                        <div className="space-y-1.5 border-t border-white/[0.06] pt-2 pl-5">
                          {rt.parameters.map((p) => (
                            <div key={p.name} className="flex items-center gap-2">
                              <span className="shrink-0 font-mono text-[11px] text-[#60a5fa]">
                                {`{{${p.name}}}`}
                              </span>
                              <input
                                type="text"
                                value={paramMap[p.name] ?? ''}
                                onChange={(e) =>
                                  setRoutineParams((prev) => ({
                                    ...prev,
                                    [rt.id]: { ...(prev[rt.id] ?? {}), [p.name]: e.target.value },
                                  }))
                                }
                                placeholder={p.description || `Value for ${p.name}`}
                                className="min-w-0 flex-1 rounded-md border border-white/[0.09] bg-[#111318] px-2 py-1 text-[11.5px] text-[#eceef2] placeholder-[#5d6472] focus:border-[#60a5fa] focus:outline-none"
                              />
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )
          )}

          {/* Detected Patterns (Auto-learned Playbooks) */}
          {routineTab === 'detected' && (
            props.playbooks.length === 0 ? (
              <div className="rounded-lg border border-white/[0.08] bg-[#171a21] p-5 text-center">
                <p className="text-[13px] font-medium text-[#eceef2]">No detected patterns</p>
                <p className="text-[12px] text-[#8e95a4] mt-1">
                  Verified multi-step actions Gemini completes will appear here so you can save them in one click.
                </p>
              </div>
            ) : (
              <div className="rounded-lg border border-white/[0.08] bg-[#171a21] divide-y divide-white/[0.06] overflow-hidden">
                {props.playbooks.slice(0, 12).map((pb) => (
                  <div key={pb.id} className="p-3 space-y-2.5">
                    <div className="min-w-0">
                      <p className="text-[13px] font-medium text-[#eceef2] leading-snug">{pb.name}</p>
                      <p className="text-[11.5px] text-[#8e95a4] mt-0.5">
                        {pb.steps.length} {pb.steps.length === 1 ? 'step' : 'steps'}
                        {pb.app_process ? ` · ${pb.app_process}` : ''}
                        {pb.success_count > 0 ? ` · Completed ${pb.success_count}×` : ''}
                      </p>
                    </div>
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        onClick={() => props.onRunPlaybook(pb.id)}
                        className="inline-flex h-7 items-center gap-1 rounded-md bg-white/[0.06] px-2.5 text-[12px] font-medium text-[#eceef2] hover:bg-white/[0.12] transition-colors"
                      >
                        <Play className="h-3 w-3" />
                        Run
                      </button>
                      <button
                        type="button"
                        onClick={() => props.onPromotePlaybook(pb.id)}
                        className="h-7 rounded-md bg-[#2563eb] px-2.5 text-[12px] font-medium text-white hover:bg-[#1d4ed8] transition-colors"
                      >
                        Save as routine
                      </button>
                      <button
                        type="button"
                        onClick={() => props.onDeletePlaybook(pb.id)}
                        className="h-7 rounded-md border border-white/[0.08] px-2.5 text-[12px] text-[#8e95a4] hover:text-[#eceef2] hover:bg-white/[0.05] transition-colors"
                      >
                        Dismiss
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )
          )}
        </div>
      )}

      {/* ================================================================= */}
      {/* MEMORY VIEW (Rules · Context · Apps)                              */}
      {/* ================================================================= */}
      {showMemoryView && (
        <div className="space-y-3.5">
          <div className="flex items-start justify-between gap-2">
            <div>
              <h2 className="text-[15px] font-semibold tracking-[-0.01em] text-[#eceef2]">Memory</h2>
              <p className="text-[12px] text-[#8e95a4] mt-0.5">
                Rules, context, and apps Gemini uses across sessions.
              </p>
            </div>
            <div className="flex shrink-0 items-center gap-1.5">
              {activeMemoryTab === 'rules' && props.memoryItems.length > 0 && (
                <button
                  type="button"
                  onClick={() => props.onResetMemory('facts')}
                  className="h-7 rounded-md px-2 text-[11.5px] text-[#8e95a4] hover:bg-red-500/10 hover:text-red-400 transition-colors"
                >
                  Clear
                </button>
              )}
              <button
                type="button"
                onClick={() => {
                  if (props.section) setMemoryTab('rules');
                  else setSubTab('memory');
                  setShowAddRule((v) => !v);
                }}
                className="inline-flex h-7 items-center gap-1 rounded-md bg-[#2563eb] px-2.5 text-[12px] font-medium text-white hover:bg-[#1d4ed8] transition-colors"
              >
                <Plus className="h-3.5 w-3.5" />
                <span>Add rule</span>
              </button>
            </div>
          </div>

          {/* Collapsible Add Rule Form */}
          {showAddRule && (
            <form
              onSubmit={handleAddRule}
              className="rounded-lg border border-white/[0.08] bg-[#171a21] p-3.5 space-y-2.5"
            >
              <div className="flex items-center justify-between">
                <span className="text-[12.5px] font-medium text-[#eceef2]">Add a standing rule</span>
                <button
                  type="button"
                  onClick={() => setShowAddRule(false)}
                  className="text-[#8e95a4] hover:text-[#eceef2]"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
              <input
                type="text"
                value={fixDraft}
                onChange={(e) => setFixDraft(e.target.value)}
                placeholder="Always do this (e.g. Always open web links in Chrome)"
                className="w-full rounded-md border border-white/[0.09] bg-[#111318] px-2.5 py-1.5 text-[12px] text-[#eceef2] placeholder-[#5d6472] focus:border-[#60a5fa] focus:outline-none"
              />
              <input
                type="text"
                value={mistakeDraft}
                onChange={(e) => setMistakeDraft(e.target.value)}
                placeholder="Instead of / avoid (optional, e.g. Opening Edge)"
                className="w-full rounded-md border border-white/[0.09] bg-[#111318] px-2.5 py-1.5 text-[12px] text-[#eceef2] placeholder-[#5d6472] focus:border-[#60a5fa] focus:outline-none"
              />
              <div className="flex justify-end gap-2">
                <button
                  type="button"
                  onClick={() => setShowAddRule(false)}
                  className="rounded-md px-3 py-1.5 text-[12px] text-[#8e95a4] hover:text-[#eceef2]"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={savingRule || !fixDraft.trim()}
                  className="rounded-md bg-[#2563eb] px-3 py-1.5 text-[12px] font-medium text-white hover:bg-[#1d4ed8] disabled:opacity-40"
                >
                  Save rule
                </button>
              </div>
            </form>
          )}

          {/* Clean Underline Tabs for Memory */}
          {props.section === 'memory' && (
            <div className="flex items-center gap-4 border-b border-white/[0.08]">
              <button
                type="button"
                onClick={() => setMemoryTab('rules')}
                className={`pb-2 text-[12.5px] font-medium border-b-2 transition-colors ${
                  memoryTab === 'rules'
                    ? 'border-[#60a5fa] text-[#eceef2]'
                    : 'border-transparent text-[#8e95a4] hover:text-[#eceef2]'
                }`}
              >
                Rules <span className="text-[#5d6472] ml-0.5">{props.memoryItems.length}</span>
              </button>
              <button
                type="button"
                onClick={() => setMemoryTab('context')}
                className={`pb-2 text-[12.5px] font-medium border-b-2 transition-colors ${
                  memoryTab === 'context'
                    ? 'border-[#60a5fa] text-[#eceef2]'
                    : 'border-transparent text-[#8e95a4] hover:text-[#eceef2]'
                }`}
              >
                Context
              </button>
              <button
                type="button"
                onClick={() => setMemoryTab('apps')}
                className={`pb-2 text-[12.5px] font-medium border-b-2 transition-colors ${
                  memoryTab === 'apps'
                    ? 'border-[#60a5fa] text-[#eceef2]'
                    : 'border-transparent text-[#8e95a4] hover:text-[#eceef2]'
                }`}
              >
                Apps <span className="text-[#5d6472] ml-0.5">{props.installedApps.length}</span>
              </button>
            </div>
          )}

          {/* Tab 1: Rules & Memory Items */}
          {activeMemoryTab === 'rules' && (
            <div className="space-y-2.5">
              <div className="relative">
                <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-[#5d6472]" />
                <input
                  type="text"
                  value={memoryQuery}
                  onChange={(e) => setMemoryQuery(e.target.value)}
                  placeholder="Filter saved rules and memory..."
                  className="w-full rounded-md border border-white/[0.08] bg-[#14171d] py-1.5 pl-8 pr-2.5 text-[12px] text-[#eceef2] placeholder-[#5d6472] focus:border-[#60a5fa] focus:outline-none"
                />
              </div>

              {filteredMemory.length === 0 ? (
                <div className="rounded-lg border border-white/[0.08] bg-[#171a21] p-5 text-center">
                  <p className="text-[13px] font-medium text-[#eceef2]">
                    {memoryQuery.trim() ? 'No matching rules' : 'No saved rules yet'}
                  </p>
                  <p className="text-[12px] text-[#8e95a4] mt-1">
                    Add rules to guide Gemini across sessions, or say &ldquo;remember that...&rdquo;.
                  </p>
                </div>
              ) : (
                <div className="rounded-lg border border-white/[0.08] bg-[#171a21] divide-y divide-white/[0.06] overflow-hidden">
                  {filteredMemory.map((m) => (
                    <div key={m.id} className="px-3.5 py-2.5 flex items-start justify-between gap-3">
                      <div className="min-w-0 flex-1">
                        <p className="text-[12.5px] font-medium text-[#eceef2] leading-snug">{m.title}</p>
                        {m.content && (
                          <p className="mt-0.5 line-clamp-2 text-[11.5px] text-[#8e95a4]">{m.content}</p>
                        )}
                      </div>
                      <button
                        type="button"
                        onClick={() => props.onForgetMemory(m.id)}
                        title="Remove rule"
                        className="flex h-6 w-6 shrink-0 items-center justify-center rounded text-[#5d6472] hover:bg-red-500/10 hover:text-red-400 transition-colors"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

          {/* Tab 2: Context (Standing Preferences + Guardrails) */}
          {activeMemoryTab === 'context' && (
            <div className="space-y-3.5">
              <div className="rounded-lg border border-white/[0.08] bg-[#171a21] divide-y divide-white/[0.06] overflow-hidden">
                <div className="px-3.5 py-2.5 flex items-center justify-between gap-3">
                  <span className="text-[12px] text-[#8e95a4]">Browser</span>
                  <span className="text-[12px] font-medium text-[#eceef2] capitalize">
                    {props.preferences.preferred_browser}
                  </span>
                </div>
                <div className="px-3.5 py-2.5 flex items-center justify-between gap-3">
                  <span className="text-[12px] text-[#8e95a4]">Language</span>
                  <span className="text-[12px] font-medium text-[#eceef2]">
                    {props.preferences.preferred_language_label}
                  </span>
                </div>
                <div className="px-3.5 py-2.5 flex items-center justify-between gap-3">
                  <span className="text-[12px] text-[#8e95a4]">Focus</span>
                  <span className="text-[12px] font-medium text-[#eceef2] capitalize">
                    {props.preferences.keep_focus_mode.replace('_', ' ')}
                  </span>
                </div>
                <div className="px-3.5 py-2.5 flex items-center justify-between gap-3">
                  <span className="text-[12px] text-[#8e95a4]">Action speed</span>
                  <span className="text-[12px] font-medium text-[#eceef2] capitalize">
                    {props.preferences.action_speed}
                  </span>
                </div>
              </div>

              {/* Guardrails & Log Analysis */}
              <div className="space-y-2">
                <div className="flex items-center justify-between">
                  <span className="text-[12px] font-medium text-[#eceef2]">
                    Learned guardrails ({props.errorLessons.length})
                  </span>
                  <button
                    type="button"
                    disabled={analyzingLogs}
                    onClick={handleAnalyze}
                    className="inline-flex items-center gap-1 rounded-md border border-white/[0.09] bg-white/[0.03] px-2.5 py-1 text-[11.5px] text-[#cfd4de] hover:bg-white/[0.07] disabled:opacity-50"
                  >
                    <RefreshCw className={`h-3 w-3 ${analyzingLogs ? 'animate-spin' : ''}`} />
                    Analyze logs
                  </button>
                </div>

                {props.logAnalysis && (
                  <div className="grid grid-cols-3 gap-2">
                    <div className="rounded-lg border border-white/[0.08] bg-[#171a21] p-2.5">
                      <div className="text-[10.5px] text-[#8e95a4]">Verified</div>
                      <div className="font-mono text-[13.5px] font-medium text-emerald-400 mt-0.5">
                        {props.logAnalysis.success_rate_pct}%
                      </div>
                    </div>
                    <div className="rounded-lg border border-white/[0.08] bg-[#171a21] p-2.5">
                      <div className="text-[10.5px] text-[#8e95a4]">Caught</div>
                      <div className="font-mono text-[13.5px] font-medium text-amber-300 mt-0.5">
                        {props.logAnalysis.verification_failures}
                      </div>
                    </div>
                    <div className="rounded-lg border border-white/[0.08] bg-[#171a21] p-2.5">
                      <div className="text-[10.5px] text-[#8e95a4]">Guardrails</div>
                      <div className="font-mono text-[13.5px] font-medium text-[#eceef2] mt-0.5">
                        {props.errorLessons.length}
                      </div>
                    </div>
                  </div>
                )}

                {props.errorLessons.length === 0 ? (
                  <div className="rounded-lg border border-white/[0.08] bg-[#171a21] p-4 text-center text-[12px] text-[#8e95a4]">
                    No mistake guardrails recorded yet.
                  </div>
                ) : (
                  <div className="rounded-lg border border-white/[0.08] bg-[#171a21] divide-y divide-white/[0.06] overflow-hidden">
                    {props.errorLessons.map((les) => (
                      <div
                        key={les.id}
                        className={`px-3.5 py-2.5 flex items-start justify-between gap-2.5 ${
                          les.status === 'resolved' ? 'opacity-55' : ''
                        }`}
                      >
                        <div className="min-w-0 flex-1">
                          <p className="text-[12px] font-medium text-[#eceef2] leading-snug">{les.avoid_rule}</p>
                          {les.resolution && (
                            <p className="text-[11.5px] text-[#8e95a4] mt-0.5">Fix: {les.resolution}</p>
                          )}
                        </div>
                        <div className="flex shrink-0 items-center gap-1">
                          <button
                            type="button"
                            onClick={() => props.onUpdateErrorLesson(les.id, { pinned: !les.pinned })}
                            title={les.pinned ? 'Unpin guardrail' : 'Pin guardrail'}
                            className={`flex h-6 w-6 items-center justify-center rounded transition-colors ${
                              les.pinned
                                ? 'bg-amber-500/15 text-amber-300'
                                : 'text-[#5d6472] hover:bg-white/[0.06] hover:text-[#eceef2]'
                            }`}
                          >
                            <Pin className="h-3 w-3" />
                          </button>
                          <button
                            type="button"
                            onClick={() =>
                              props.onUpdateErrorLesson(les.id, {
                                status: les.status === 'resolved' ? 'active' : 'resolved',
                              })
                            }
                            title={les.status === 'resolved' ? 'Re-activate' : 'Mark resolved'}
                            className="flex h-6 w-6 items-center justify-center rounded text-[#5d6472] hover:bg-white/[0.06] hover:text-emerald-400"
                          >
                            <CheckCircle2 className="h-3 w-3" />
                          </button>
                          <button
                            type="button"
                            onClick={() => props.onDeleteErrorLesson(les.id)}
                            title="Delete guardrail"
                            className="flex h-6 w-6 items-center justify-center rounded text-[#5d6472] hover:bg-red-500/10 hover:text-red-400"
                          >
                            <Trash2 className="h-3 w-3" />
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          )}

          {/* Tab 3: Apps Map & Voice Aliases */}
          {activeMemoryTab === 'apps' && (
            <div className="space-y-3">
              <div className="flex items-center gap-2">
                <div className="relative flex-1">
                  <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-[#5d6472]" />
                  <input
                    type="text"
                    value={appQuery}
                    onChange={(e) => setAppQuery(e.target.value)}
                    placeholder="Search installed Windows apps..."
                    className="w-full rounded-md border border-white/[0.08] bg-[#14171d] py-1.5 pl-8 pr-2.5 text-[12px] text-[#eceef2] placeholder-[#5d6472] focus:border-[#60a5fa] focus:outline-none"
                  />
                </div>
                <button
                  type="button"
                  disabled={rescanning}
                  onClick={handleRescan}
                  className="inline-flex h-[32px] shrink-0 items-center gap-1.5 rounded-md border border-white/[0.09] bg-white/[0.03] px-2.5 text-[12px] text-[#cfd4de] hover:bg-white/[0.07] disabled:opacity-50"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${rescanning ? 'animate-spin' : ''}`} />
                  Rescan
                </button>
              </div>

              {props.appBindings.length > 0 && (
                <div className="space-y-1.5">
                  <span className="text-[11px] font-medium text-[#8e95a4]">
                    Voice aliases ({props.appBindings.length})
                  </span>
                  <div className="rounded-lg border border-white/[0.08] bg-[#171a21] divide-y divide-white/[0.06] overflow-hidden">
                    {props.appBindings.map((b) => (
                      <div key={b.id} className="px-3.5 py-2.5 flex items-center justify-between gap-2">
                        <div className="min-w-0">
                          <div className="truncate text-[12.5px] font-medium text-[#eceef2]">
                            {b.canonical_name}
                          </div>
                          <div className="truncate text-[11px] text-[#8e95a4]">
                            {b.aliases.join(', ')} · {b.process_name || b.launch_kind}
                          </div>
                        </div>
                        <button
                          type="button"
                          onClick={() => props.onDeleteAppBinding(b.id)}
                          title="Delete alias"
                          className="flex h-6 w-6 items-center justify-center rounded text-[#5d6472] hover:bg-red-500/10 hover:text-red-400"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {filteredInstalled.length === 0 ? (
                <div className="rounded-lg border border-white/[0.08] bg-[#171a21] p-5 text-center text-[12px] text-[#8e95a4]">
                  No synced apps match. Click Rescan to index your Windows apps.
                </div>
              ) : (
                <div className="rounded-lg border border-white/[0.08] bg-[#171a21] divide-y divide-white/[0.06] overflow-hidden">
                  {filteredInstalled.map((app) => (
                    <div key={app.id} className="px-3.5 py-2.5 space-y-2">
                      <div className="flex items-center justify-between gap-2">
                        <div className="min-w-0 flex items-center gap-2.5">
                          <AppWindow className="h-4 w-4 shrink-0 text-[#5d6472]" />
                          <div className="min-w-0">
                            <div className="truncate text-[12.5px] font-medium text-[#eceef2]">
                              {app.display_name}
                            </div>
                            <div className="truncate font-mono text-[11px] text-[#5d6472]">
                              {app.process_name || app.launch_kind}
                            </div>
                          </div>
                        </div>
                        <div className="flex shrink-0 items-center gap-1">
                          <button
                            type="button"
                            onClick={() => props.onPinInstalledApp(app.id, !app.pinned)}
                            title={app.pinned ? 'Unpin app' : 'Pin app in Live context'}
                            className={`flex h-7 w-7 items-center justify-center rounded-md transition-colors ${
                              app.pinned
                                ? 'bg-amber-500/15 text-amber-300'
                                : 'text-[#5d6472] hover:bg-white/[0.06] hover:text-[#eceef2]'
                            }`}
                          >
                            <Pin className="h-3.5 w-3.5" />
                          </button>
                          <button
                            type="button"
                            onClick={() => {
                              setBindingAppId(bindingAppId === app.id ? null : app.id);
                              setAliasDraft('');
                            }}
                            className="h-7 rounded-md bg-white/[0.05] px-2 text-[11.5px] text-[#cfd4de] hover:bg-white/[0.1]"
                          >
                            Alias
                          </button>
                        </div>
                      </div>
                      {bindingAppId === app.id && (
                        <div className="flex items-center gap-2 pt-0.5">
                          <input
                            type="text"
                            value={aliasDraft}
                            onChange={(e) => setAliasDraft(e.target.value)}
                            placeholder={`Voice alias for ${app.display_name}`}
                            className="min-w-0 flex-1 rounded-md border border-white/[0.1] bg-[#111318] px-2.5 py-1 text-[11.5px] text-[#eceef2] focus:border-[#60a5fa] focus:outline-none"
                          />
                          <button
                            type="button"
                            onClick={async () => {
                              if (!aliasDraft.trim()) return;
                              await props.onBindInstalledAppAlias(app, aliasDraft.trim());
                              setBindingAppId(null);
                              setAliasDraft('');
                            }}
                            className="rounded-md bg-[#2563eb] px-2.5 py-1 text-[11.5px] font-medium text-white hover:bg-[#1d4ed8]"
                          >
                            Save
                          </button>
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
};
