/**
 * Dedicated Dashboard "Brain / Teach" tab (v1.10.0).
 *
 * Splits the heavy learning, installed-apps map, Teach-by-Demonstration recorder,
 * memory/preferences, and error-log analysis tools out of Setup into four focused
 * sub-views: Teach, Apps, Memory, and Logs.
 */

import React, { useMemo, useState } from 'react';
import {
  Activity,
  AppWindow,
  Brain,
  CheckCircle2,
  Circle,
  Pin,
  Play,
  Plus,
  RefreshCw,
  Search,
  ShieldAlert,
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

/**
 * Modular Brain & Teach panel providing full inspection and control over:
 * 1. Show-Once Teach Mode + Parameterized Routines/Playbooks
 * 2. Ground-Truth Synced Installed Apps Map + Learned Aliases
 * 3. Memory, Preferences & Instant Correction Rules
 * 4. RunTrace Reliability Metrics + Scored Error Lessons
 */
export const BrainTab: React.FC<BrainTabProps> = (props) => {
  const [subTab, setSubTab] = useState<BrainSubTab>(props.section === 'memory' ? 'memory' : 'teach');

  // Teach Mode state
  const [teachName, setTeachName] = useState('');
  const [teachNarration, setTeachNarration] = useState('');
  const [teachBusy, setTeachBusy] = useState(false);
  const [routineParams, setRoutineParams] = useState<Record<string, Record<string, string>>>({});

  // Installed Apps state
  const [appQuery, setAppQuery] = useState('');
  const [rescanning, setRescanning] = useState(false);
  const [bindingAppId, setBindingAppId] = useState<string | null>(null);
  const [aliasDraft, setAliasDraft] = useState('');

  // Correction / Rule form
  const [mistakeDraft, setMistakeDraft] = useState('');
  const [fixDraft, setFixDraft] = useState('');
  const [savingRule, setSavingRule] = useState(false);

  // Log analysis busy state
  const [analyzingLogs, setAnalyzingLogs] = useState(false);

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
    } finally {
      setTeachBusy(false);
    }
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
    if (!mistakeDraft.trim() || !fixDraft.trim()) return;
    setSavingRule(true);
    try {
      await props.onRecordCorrection({
        mistake: mistakeDraft.trim(),
        correct_behavior: fixDraft.trim(),
      });
      setMistakeDraft('');
      setFixDraft('');
    } finally {
      setSavingRule(false);
    }
  };

  const subTabs: Array<{ id: BrainSubTab; label: string; count?: number }> = [
    { id: 'teach', label: 'Teach', count: props.routines.length },
    { id: 'apps', label: 'Apps Map', count: props.installedApps.length },
    { id: 'memory', label: 'Memory', count: props.memoryItems.length },
    { id: 'logs', label: 'Logs & Rules', count: props.errorLessons.length },
  ];

  return (
    <div className="space-y-3 text-[11px]">
      {/* Sub-navigation bar */}
      <div className="flex items-center gap-1 rounded-xl border border-white/[0.08] bg-white/[0.025] p-1">
        {subTabs.filter(t => !props.section || (props.section === 'routines' ? t.id === 'teach' : t.id !== 'teach')).map((t) => (
          <button
            key={t.id}
            type="button"
            onClick={() => setSubTab(t.id)}
            className={`flex flex-1 items-center justify-center gap-1 rounded-lg px-2 py-1 text-[10.5px] font-medium transition-colors ${
              subTab === t.id
                ? 'bg-zinc-100 text-zinc-950'
                : 'text-zinc-400 hover:bg-white/[0.05] hover:text-zinc-100'
            }`}
          >
            <span>{t.label}</span>
            {typeof t.count === 'number' && (
              <span
                className={`rounded-full px-1.5 py-0.2 text-[9px] ${
                  subTab === t.id ? 'bg-zinc-900/15 text-zinc-900' : 'bg-white/[0.08] text-zinc-400'
                }`}
              >
                {t.count}
              </span>
            )}
          </button>
        ))}
      </div>

      {/* 1. TEACH MODE & PARAMETERIZED ROUTINES */}
      {subTab === 'teach' && (
        <div className="space-y-3">
          <div className="rounded-xl border border-white/[0.08] bg-white/[0.025] p-3 space-y-2.5">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-1.5">
                <Brain className="h-3.5 w-3.5 text-cyan-400" />
                <span className="font-semibold text-zinc-100">Show-Once Teach Mode</span>
              </div>
              {props.teachStatus.recording ? (
                <span className="inline-flex items-center gap-1.5 rounded-full bg-rose-500/20 px-2 py-0.5 text-[10px] font-medium text-rose-300">
                  <Circle className="h-2 w-2 animate-pulse fill-rose-400 text-rose-400" />
                  Recording · {props.teachStatus.step_count} steps
                </span>
              ) : (
                <span className="text-[10px] text-zinc-500">PrivacyShield auto-redacts secrets</span>
              )}
            </div>

            {!props.teachStatus.recording ? (
              <div className="space-y-2">
                <input
                  type="text"
                  value={teachName}
                  onChange={(e) => setTeachName(e.target.value)}
                  placeholder="Task name (e.g. Play Song on Spotify, Export Weekly Report)"
                  className="w-full rounded-lg border border-white/[0.09] bg-black/30 px-2.5 py-1.5 text-[11px] text-zinc-100 placeholder-zinc-500 focus:border-cyan-400/50 focus:outline-none"
                />
                <input
                  type="text"
                  value={teachNarration}
                  onChange={(e) => setTeachNarration(e.target.value)}
                  placeholder="Optional hint (e.g. search song name and click first play button)"
                  className="w-full rounded-lg border border-white/[0.09] bg-black/30 px-2.5 py-1.5 text-[11px] text-zinc-100 placeholder-zinc-500 focus:border-cyan-400/50 focus:outline-none"
                />
                <button
                  type="button"
                  disabled={teachBusy}
                  onClick={handleStartTeach}
                  className="flex w-full items-center justify-center gap-1.5 rounded-lg bg-cyan-500/20 px-3 py-1.5 font-medium text-cyan-200 hover:bg-cyan-500/30 disabled:opacity-50"
                >
                  <Circle className="h-3 w-3 fill-cyan-300 text-cyan-300" />
                  Start Teaching (Show Once)
                </button>
              </div>
            ) : (
              <div className="space-y-2">
                <div className="rounded-lg border border-rose-500/25 bg-rose-500/10 px-2.5 py-2 text-[10.5px] text-rose-100">
                  Demonstrating <span className="font-semibold">{props.teachStatus.task_name}</span>. Perform the task
                  normally on Windows, then click Stop &amp; Save (or say &ldquo;I&apos;m done showing you&rdquo;).
                </div>
                <div className="flex gap-2">
                  <button
                    type="button"
                    disabled={teachBusy}
                    onClick={handleStopTeach}
                    className="flex flex-1 items-center justify-center gap-1.5 rounded-lg bg-emerald-500/25 px-3 py-1.5 font-medium text-emerald-200 hover:bg-emerald-500/35 disabled:opacity-50"
                  >
                    <Square className="h-3 w-3 fill-current" />
                    Stop &amp; Save Task
                  </button>
                  <button
                    type="button"
                    onClick={() => props.onCancelTeach()}
                    className="flex items-center justify-center gap-1 rounded-lg border border-white/[0.1] px-2.5 py-1.5 text-zinc-400 hover:text-zinc-100"
                  >
                    <X className="h-3 w-3" />
                    Cancel
                  </button>
                </div>
              </div>
            )}
          </div>

          {/* Taught & Saved Routines */}
          <div className="space-y-1.5">
            <div className="flex items-center justify-between px-0.5">
              <span className="text-[10px] font-semibold uppercase tracking-wider text-zinc-400">
                Taught Tasks &amp; Routines ({props.routines.length})
              </span>
            </div>
            {props.routines.length === 0 ? (
              <div className="rounded-xl border border-dashed border-white/[0.08] p-3 text-center text-zinc-500">
                No taught tasks yet. Click &ldquo;Start Teaching&rdquo; or say &ldquo;Watch me do X&rdquo;.
              </div>
            ) : (
              props.routines.map((rt) => {
                const paramMap = routineParams[rt.id] ?? {};
                return (
                  <div
                    key={rt.id}
                    className="rounded-xl border border-white/[0.08] bg-white/[0.025] p-2.5 space-y-2"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <div className="flex items-center gap-1.5">
                          <span className="truncate font-medium text-zinc-100">{rt.name}</span>
                          {rt.source === 'user_demo' && (
                            <span className="rounded bg-cyan-500/20 px-1.5 py-0.5 text-[9px] font-medium text-cyan-300">
                              TAUGHT
                            </span>
                          )}
                          <span className="text-[10px] text-zinc-500">
                            {rt.steps.length} step{rt.steps.length === 1 ? '' : 's'}
                          </span>
                        </div>
                        <div className="mt-0.5 truncate text-[10px] text-zinc-500">
                          {rt.steps.map((s) => s.label || s.kind).join(' → ')}
                        </div>
                      </div>
                      <div className="flex shrink-0 items-center gap-1">
                        <button
                          type="button"
                          onClick={() => props.onRunRoutine(rt.id, paramMap)}
                          title="Run task"
                          className="rounded-lg bg-emerald-500/20 p-1.5 text-emerald-300 hover:bg-emerald-500/30"
                        >
                          <Play className="h-3 w-3" />
                        </button>
                        <button
                          type="button"
                          onClick={() => props.onDeleteRoutine(rt.id)}
                          title="Delete task"
                          className="rounded-lg p-1.5 text-zinc-500 hover:bg-rose-500/15 hover:text-rose-300"
                        >
                          <Trash2 className="h-3 w-3" />
                        </button>
                      </div>
                    </div>
                    {rt.parameters && rt.parameters.length > 0 && (
                      <div className="grid grid-cols-1 gap-1.5 border-t border-white/[0.06] pt-2">
                        {rt.parameters.map((p) => (
                          <div key={p.name} className="flex items-center gap-1.5">
                            <span className="shrink-0 rounded bg-white/[0.06] px-1.5 py-0.5 font-mono text-[9.5px] text-cyan-300">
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
                              className="min-w-0 flex-1 rounded border border-white/[0.08] bg-black/30 px-2 py-0.5 text-[10px] text-zinc-100 placeholder-zinc-500 focus:border-cyan-400/40 focus:outline-none"
                            />
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                );
              })
            )}
          </div>

          {props.playbooks.length > 0 && (
            <div className="space-y-1.5">
              <span className="px-0.5 text-[10px] font-semibold uppercase tracking-wider text-zinc-400">
                Auto-Learned Playbooks ({props.playbooks.length})
              </span>
              {props.playbooks.slice(0, 6).map((pb) => (
                <div
                  key={pb.id}
                  className="flex items-center justify-between gap-2 rounded-xl border border-white/[0.07] bg-white/[0.02] px-2.5 py-2"
                >
                  <div className="min-w-0">
                    <div className="truncate font-medium text-zinc-200">{pb.name}</div>
                    <div className="text-[10px] text-zinc-500">
                      conf {Math.round(pb.confidence * 100)}% · ok {pb.success_count}
                    </div>
                  </div>
                  <div className="flex shrink-0 items-center gap-1">
                    <button
                      type="button"
                      onClick={() => props.onRunPlaybook(pb.id)}
                      className="rounded-lg bg-white/[0.06] px-2 py-1 text-[10px] text-zinc-200 hover:bg-white/[0.12]"
                    >
                      Run
                    </button>
                    <button
                      type="button"
                      onClick={() => props.onPromotePlaybook(pb.id)}
                      className="rounded-lg bg-cyan-500/15 px-2 py-1 text-[10px] text-cyan-300 hover:bg-cyan-500/25"
                    >
                      Save
                    </button>
                    <button
                      type="button"
                      onClick={() => props.onDeletePlaybook(pb.id)}
                      className="rounded-lg p-1 text-zinc-500 hover:text-rose-300"
                    >
                      <Trash2 className="h-3 w-3" />
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* 2. INSTALLED APPS MAP & LEARNED ALIASES */}
      {subTab === 'apps' && (
        <div className="space-y-3">
          <div className="flex items-center gap-1.5">
            <div className="relative flex-1">
              <Search className="pointer-events-none absolute left-2.5 top-2 h-3 w-3 text-zinc-500" />
              <input
                type="text"
                value={appQuery}
                onChange={(e) => setAppQuery(e.target.value)}
                placeholder="Search installed Windows apps..."
                className="w-full rounded-lg border border-white/[0.09] bg-black/30 py-1.5 pl-7 pr-2.5 text-[11px] text-zinc-100 placeholder-zinc-500 focus:border-cyan-400/50 focus:outline-none"
              />
            </div>
            <button
              type="button"
              disabled={rescanning}
              onClick={handleRescan}
              className="flex shrink-0 items-center gap-1 rounded-lg bg-cyan-500/20 px-2.5 py-1.5 font-medium text-cyan-200 hover:bg-cyan-500/30 disabled:opacity-50"
            >
              <RefreshCw className={`h-3 w-3 ${rescanning ? 'animate-spin' : ''}`} />
              Rescan
            </button>
          </div>

          {props.appBindings.length > 0 && (
            <div className="space-y-1.5">
              <span className="px-0.5 text-[10px] font-semibold uppercase tracking-wider text-zinc-400">
                Pinned Voice Aliases ({props.appBindings.length})
              </span>
              {props.appBindings.map((b) => (
                <div
                  key={b.id}
                  className="flex items-center justify-between gap-2 rounded-xl border border-cyan-500/20 bg-cyan-500/[0.06] px-2.5 py-2"
                >
                  <div className="min-w-0">
                    <div className="truncate font-medium text-zinc-100">{b.canonical_name}</div>
                    <div className="truncate text-[10px] text-cyan-300/80">
                      Aliases: {b.aliases.join(', ')} · {b.process_name || b.launch_kind}
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={() => props.onDeleteAppBinding(b.id)}
                    title="Delete alias"
                    className="rounded-lg p-1 text-zinc-400 hover:text-rose-300"
                  >
                    <Trash2 className="h-3 w-3" />
                  </button>
                </div>
              ))}
            </div>
          )}

          <div className="space-y-1.5">
            <div className="flex items-center justify-between px-0.5">
              <span className="text-[10px] font-semibold uppercase tracking-wider text-zinc-400">
                Ground-Truth Installed Apps ({props.installedApps.length})
              </span>
              <span className="text-[10px] text-zinc-500">Pin favorite apps to prioritize in Live</span>
            </div>
            {filteredInstalled.length === 0 ? (
              <div className="rounded-xl border border-dashed border-white/[0.08] p-3 text-center text-zinc-500">
                No synced apps match. Click &ldquo;Rescan&rdquo; to index your Windows apps.
              </div>
            ) : (
              <div className="space-y-1.5">
                {filteredInstalled.map((app) => (
                  <div
                    key={app.id}
                    className="rounded-xl border border-white/[0.07] bg-white/[0.02] px-2.5 py-2 space-y-1.5"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="min-w-0 flex items-center gap-2">
                        <AppWindow className="h-3.5 w-3.5 shrink-0 text-zinc-400" />
                        <div className="min-w-0">
                          <div className="truncate font-medium text-zinc-100">{app.display_name}</div>
                          <div className="truncate text-[10px] text-zinc-500">
                            {app.process_name || app.launch_kind} · {app.source}
                          </div>
                        </div>
                      </div>
                      <div className="flex shrink-0 items-center gap-1">
                        <button
                          type="button"
                          onClick={() => props.onPinInstalledApp(app.id, !app.pinned)}
                          title={app.pinned ? 'Unpin app' : 'Pin app in Live context'}
                          className={`rounded-lg p-1.5 transition-colors ${
                            app.pinned
                              ? 'bg-amber-500/20 text-amber-300'
                              : 'text-zinc-500 hover:bg-white/[0.06] hover:text-zinc-200'
                          }`}
                        >
                          <Pin className="h-3 w-3" />
                        </button>
                        <button
                          type="button"
                          onClick={() => {
                            setBindingAppId(bindingAppId === app.id ? null : app.id);
                            setAliasDraft('');
                          }}
                          className="rounded-lg bg-white/[0.06] px-2 py-1 text-[10px] text-zinc-200 hover:bg-white/[0.12]"
                        >
                          Alias
                        </button>
                      </div>
                    </div>
                    {bindingAppId === app.id && (
                      <div className="flex items-center gap-1.5 pt-1">
                        <input
                          type="text"
                          value={aliasDraft}
                          onChange={(e) => setAliasDraft(e.target.value)}
                          placeholder={`Voice alias for ${app.display_name}`}
                          className="min-w-0 flex-1 rounded border border-white/[0.1] bg-black/30 px-2 py-1 text-[10.5px] text-zinc-100 focus:border-cyan-400/50 focus:outline-none"
                        />
                        <button
                          type="button"
                          onClick={async () => {
                            if (!aliasDraft.trim()) return;
                            await props.onBindInstalledAppAlias(app, aliasDraft.trim());
                            setBindingAppId(null);
                            setAliasDraft('');
                          }}
                          className="rounded bg-cyan-500/25 px-2.5 py-1 text-[10px] font-medium text-cyan-200 hover:bg-cyan-500/35"
                        >
                          Bind
                        </button>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {/* 3. MEMORY, PREFERENCES & CORRECTIONS */}
      {subTab === 'memory' && (
        <div className="space-y-3">
          <div className="rounded-xl border border-white/[0.08] bg-white/[0.025] p-2.5 space-y-1">
            <div className="text-[10px] font-semibold uppercase tracking-wider text-zinc-400">
              Active Standing Preferences
            </div>
            <div className="flex flex-wrap gap-1.5 pt-1">
              <span className="rounded-md bg-white/[0.06] px-2 py-0.5 text-[10px] text-zinc-200">
                Browser: {props.preferences.preferred_browser}
              </span>
              <span className="rounded-md bg-white/[0.06] px-2 py-0.5 text-[10px] text-zinc-200">
                Speed: {props.preferences.action_speed}
              </span>
              <span className="rounded-md bg-white/[0.06] px-2 py-0.5 text-[10px] text-zinc-200">
                Focus: {props.preferences.keep_focus_mode}
              </span>
              <span className="rounded-md bg-white/[0.06] px-2 py-0.5 text-[10px] text-zinc-200">
                Language: {props.preferences.preferred_language_label}
              </span>
            </div>
          </div>

          <form
            onSubmit={handleAddRule}
            className="rounded-xl border border-white/[0.08] bg-white/[0.025] p-2.5 space-y-2"
          >
            <div className="flex items-center gap-1.5 text-[10.5px] font-semibold text-zinc-200">
              <Plus className="h-3.5 w-3.5 text-cyan-400" />
              Teach a Permanent Rule / Correction
            </div>
            <input
              type="text"
              value={mistakeDraft}
              onChange={(e) => setMistakeDraft(e.target.value)}
              placeholder="Mistake to avoid (e.g. Opening Edge instead of Chrome)"
              className="w-full rounded-lg border border-white/[0.09] bg-black/30 px-2.5 py-1.5 text-[11px] text-zinc-100 placeholder-zinc-500 focus:border-cyan-400/50 focus:outline-none"
            />
            <input
              type="text"
              value={fixDraft}
              onChange={(e) => setFixDraft(e.target.value)}
              placeholder="Correct behavior (e.g. Always open web links in Chrome)"
              className="w-full rounded-lg border border-white/[0.09] bg-black/30 px-2.5 py-1.5 text-[11px] text-zinc-100 placeholder-zinc-500 focus:border-cyan-400/50 focus:outline-none"
            />
            <button
              type="submit"
              disabled={savingRule || !mistakeDraft.trim() || !fixDraft.trim()}
              className="w-full rounded-lg bg-cyan-500/20 px-3 py-1.5 font-medium text-cyan-200 hover:bg-cyan-500/30 disabled:opacity-40"
            >
              Pin Rule Forever
            </button>
          </form>

          <div className="space-y-1.5">
            <div className="flex items-center justify-between px-0.5">
              <span className="text-[10px] font-semibold uppercase tracking-wider text-zinc-400">
                Memory Items ({props.memoryItems.length})
              </span>
              {props.memoryItems.length > 0 && (
                <button
                  type="button"
                  onClick={() => props.onResetMemory('facts')}
                  className="text-[10px] text-zinc-500 hover:text-rose-300"
                >
                  Clear facts
                </button>
              )}
            </div>
            {props.memoryItems.length === 0 ? (
              <div className="rounded-xl border border-dashed border-white/[0.08] p-3 text-center text-zinc-500">
                No saved memory items yet.
              </div>
            ) : (
              props.memoryItems.slice(0, 25).map((m) => (
                <div
                  key={m.id}
                  className="flex items-start justify-between gap-2 rounded-xl border border-white/[0.07] bg-white/[0.02] px-2.5 py-2"
                >
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5">
                      <span className="rounded bg-white/[0.07] px-1.5 py-0.5 text-[9px] uppercase text-zinc-400">
                        {m.category.replace('_', ' ')}
                      </span>
                      <span className="truncate font-medium text-zinc-100">{m.title}</span>
                    </div>
                    <p className="mt-0.5 line-clamp-2 text-[10.5px] text-zinc-400">{m.content}</p>
                  </div>
                  <button
                    type="button"
                    onClick={() => props.onForgetMemory(m.id)}
                    className="rounded-lg p-1 text-zinc-500 hover:text-rose-300"
                  >
                    <Trash2 className="h-3 w-3" />
                  </button>
                </div>
              ))
            )}
          </div>
        </div>
      )}

      {/* 4. ERROR LOGS & SELF-IMPROVEMENT */}
      {subTab === 'logs' && (
        <div className="space-y-3">
          <div className="rounded-xl border border-white/[0.08] bg-white/[0.025] p-3 space-y-2">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-1.5">
                <Activity className="h-3.5 w-3.5 text-emerald-400" />
                <span className="font-semibold text-zinc-100">Reliability &amp; Log Analysis</span>
              </div>
              <button
                type="button"
                disabled={analyzingLogs}
                onClick={handleAnalyze}
                className="flex items-center gap-1 rounded-lg bg-emerald-500/20 px-2.5 py-1 text-[10px] font-medium text-emerald-200 hover:bg-emerald-500/30 disabled:opacity-50"
              >
                <RefreshCw className={`h-3 w-3 ${analyzingLogs ? 'animate-spin' : ''}`} />
                Analyze Logs
              </button>
            </div>
            {props.logAnalysis ? (
              <div className="grid grid-cols-3 gap-1.5 pt-1 text-center">
                <div className="rounded-lg bg-black/25 px-2 py-1.5">
                  <div className="text-[13px] font-semibold text-emerald-300">
                    {props.logAnalysis.success_rate_pct}%
                  </div>
                  <div className="text-[9.5px] text-zinc-500">
                    Verified ({props.logAnalysis.succeeded_runs}/{props.logAnalysis.total_runs})
                  </div>
                </div>
                <div className="rounded-lg bg-black/25 px-2 py-1.5">
                  <div className="text-[13px] font-semibold text-amber-300">
                    {props.logAnalysis.verification_failures}
                  </div>
                  <div className="text-[9.5px] text-zinc-500">False-Done Caught</div>
                </div>
                <div className="rounded-lg bg-black/25 px-2 py-1.5">
                  <div className="text-[13px] font-semibold text-cyan-300">
                    {props.errorLessons.length}
                  </div>
                  <div className="text-[9.5px] text-zinc-500">Active Guardrails</div>
                </div>
              </div>
            ) : (
              <p className="text-[10.5px] text-zinc-500">
                Click &ldquo;Analyze Logs&rdquo; to mine recent RunTrace logs for recurring mistakes and update
                guardrails.
              </p>
            )}
          </div>

          <div className="space-y-1.5">
            <span className="px-0.5 text-[10px] font-semibold uppercase tracking-wider text-zinc-400">
              Learned Mistake Guardrails ({props.errorLessons.length})
            </span>
            {props.errorLessons.length === 0 ? (
              <div className="rounded-xl border border-dashed border-white/[0.08] p-3 text-center text-zinc-500">
                No error lessons recorded yet — failures and verbal corrections automatically appear here.
              </div>
            ) : (
              props.errorLessons.map((les) => (
                <div
                  key={les.id}
                  className={`rounded-xl border px-2.5 py-2 space-y-1 ${
                    les.pinned
                      ? 'border-amber-500/30 bg-amber-500/[0.06]'
                      : les.status === 'resolved'
                        ? 'border-white/[0.05] bg-white/[0.015] opacity-75'
                        : 'border-white/[0.08] bg-white/[0.025]'
                  }`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 flex items-center flex-wrap gap-1">
                      <ShieldAlert className="h-3 w-3 shrink-0 text-amber-400" />
                      <span className="rounded bg-white/[0.07] px-1.5 py-0.5 text-[9px] uppercase text-zinc-300">
                        {les.severity} · x{les.occurrence_count}
                      </span>
                      {typeof les.confidence === 'number' && (
                        <span className="text-[9.5px] text-zinc-500">
                          {Math.round(les.confidence * 100)}%
                        </span>
                      )}
                      {les.prevented_count > 0 && (
                        <span className="text-[9.5px] text-emerald-400">
                          prevented {les.prevented_count}x
                        </span>
                      )}
                      {les.source && (
                        <span className="rounded bg-cyan-500/10 px-1 py-0.5 text-[9px] text-cyan-300">
                          {les.source.replace('_', ' ')}
                        </span>
                      )}
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      <button
                        type="button"
                        onClick={() => props.onUpdateErrorLesson(les.id, { pinned: !les.pinned })}
                        title={les.pinned ? 'Unpin guardrail' : 'Pin guardrail'}
                        className={`rounded p-1 ${
                          les.pinned ? 'text-amber-300' : 'text-zinc-500 hover:text-zinc-200'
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
                        title={les.status === 'resolved' ? 'Reactivate lesson' : 'Mark resolved'}
                        className={`rounded p-1 ${
                          les.status === 'resolved' ? 'text-emerald-400' : 'text-zinc-500 hover:text-emerald-300'
                        }`}
                      >
                        <CheckCircle2 className="h-3 w-3" />
                      </button>
                      <button
                        type="button"
                        onClick={() => props.onDeleteErrorLesson(les.id)}
                        title="Delete lesson"
                        className="rounded p-1 text-zinc-500 hover:text-rose-300"
                      >
                        <Trash2 className="h-3 w-3" />
                      </button>
                    </div>
                  </div>
                  <div className="text-[10.5px] font-medium text-zinc-200">{les.avoid_rule}</div>
                  {les.resolution && (
                    <div className="text-[10px] text-emerald-300/90">Fix: {les.resolution}</div>
                  )}
                </div>
              ))
            )}
          </div>
        </div>
      )}
    </div>
  );
};
