/**
 * Compact frameless always-on-top Floating Pill bar.
 * Displays live active tool verb when executing, rAF 5-bar micro-equalizer
 * (0 React re-renders during speech), and instant mic/vision/play/expand actions.
 */

import { ChevronDown, ChevronUp, Eye, Mic, MicOff, OctagonX, Play, RotateCcw, Square, X } from 'lucide-react';
import { useEffect, useRef, type MutableRefObject } from 'react';
import type { ConnectionState } from '../lib/geminiLiveClient';
import type { UserPreemptState } from '../types/app';

export interface PillBarProps {
  connectionState: ConnectionState;
  interactionStatus: string;
  activeToolVerb: string | null;
  computerUseActive: boolean;
  preemptState: UserPreemptState;
  bridgeConnected: boolean;
  hasApiKey: boolean;
  micMuted: boolean;
  isSpeakingRef: MutableRefObject<boolean>;
  micRmsRef: MutableRefObject<number>;
  speakerRmsRef: MutableRefObject<number>;
  ttfaMs: number | null;
  lastToolMs: number | null;
  screenStreamActive: boolean;
  expanded: boolean;
  emergencyStopped: boolean;
  onStartStop: () => void;
  onToggleMute: () => void;
  onToggleVision: () => void;
  onToggleExpand: () => void;
  onOpenSetup: () => void;
  onCancelComputerUse: () => void;
  onResumePreempt: () => void;
  onRearmEmergencyStop: () => void;
  onHidePill?: () => void;
}

const BAR_WEIGHTS = [0.55, 0.9, 1.15, 0.85, 0.5] as const;

export function PillBar({
  connectionState,
  interactionStatus,
  activeToolVerb,
  computerUseActive,
  preemptState,
  bridgeConnected,
  hasApiKey,
  micMuted,
  isSpeakingRef,
  micRmsRef,
  speakerRmsRef,
  ttfaMs,
  lastToolMs,
  screenStreamActive,
  expanded,
  emergencyStopped,
  onStartStop,
  onToggleMute,
  onToggleVision,
  onToggleExpand,
  onOpenSetup,
  onCancelComputerUse,
  onResumePreempt,
  onRearmEmergencyStop,
  onHidePill,
}: PillBarProps) {
  const barRefs = useRef<Array<HTMLSpanElement | null>>([]);
  const isLive = connectionState === 'live' || connectionState === 'resuming';
  const isConnecting = connectionState === 'connecting';

  useEffect(() => {
    let rafId = 0;
    let smooth = 0;
    let phase = 0;

    const tick = () => {
      phase += 0.12;
      const speaking = isSpeakingRef.current;
      const raw = speaking ? speakerRmsRef.current * 6.5 : !micMuted && isLive ? micRmsRef.current * 6.0 : 0;
      const target = Math.min(1, raw);
      smooth += (target - smooth) * 0.38;

      for (let i = 0; i < BAR_WEIGHTS.length; i++) {
        const el = barRefs.current[i];
        if (!el) continue;
        const idleWave = isConnecting || activeToolVerb ? 0.28 + 0.18 * Math.sin(phase + i * 0.7) : 0.14;
        const energy =
          smooth > 0.02
            ? Math.min(1, smooth * BAR_WEIGHTS[i] * (0.78 + 0.22 * Math.sin(phase * 1.9 + i * 1.1)))
            : idleWave;
        el.style.transform = `scaleY(${energy.toFixed(3)})`;
        el.style.backgroundColor = speaking
          ? '#f4f4f5'
          : activeToolVerb
            ? '#f59e0b'
            : isLive && !micMuted && smooth > 0.05
              ? '#22c55e'
              : isConnecting
                ? '#f59e0b'
                : '#52525b';
      }
      rafId = window.requestAnimationFrame(tick);
    };

    rafId = window.requestAnimationFrame(tick);
    return () => window.cancelAnimationFrame(rafId);
  }, [activeToolVerb, isConnecting, isLive, isSpeakingRef, micMuted, micRmsRef, speakerRmsRef]);

  const dotColor =
    emergencyStopped || connectionState === 'error'
      ? 'bg-red-500'
      : preemptState.preempted
        ? 'bg-amber-400 animate-pulse'
        : isConnecting || activeToolVerb || interactionStatus === 'IN_PROGRESS'
          ? 'bg-amber-400'
          : isLive
            ? 'bg-emerald-500'
            : bridgeConnected
              ? 'bg-zinc-500'
              : 'bg-red-500/80';

  const statusText = (() => {
    if (emergencyStopped) return 'Stopped';
    if (preemptState.preempted) {
      return preemptState.requiresExplicitResume ? 'Paused · You typed' : 'Paused · You took control';
    }
    if (connectionState === 'error') return 'Error';
    if (isConnecting) return 'Connecting';
    if (connectionState === 'resuming') return 'Resuming';
    if (activeToolVerb) return activeToolVerb;
    if (isLive) {
      if (interactionStatus === 'IN_PROGRESS') return 'Thinking…';
      if (micMuted) return 'Muted (Ctrl+D)';
      if (ttfaMs !== null) return `${ttfaMs}ms`;
      if (lastToolMs !== null) return `${lastToolMs}ms`;
      return 'Live';
    }
    if (!hasApiKey) return 'Add API key';
    if (!bridgeConnected) return 'Bridge offline';
    return 'Gemini Live';
  })();

  return (
    <div
      className={`group pill-drag pill-surface flex h-[48px] w-[364px] items-center justify-between gap-2 rounded-full px-3 ${
        preemptState.preempted ? 'ring-1 ring-amber-400/50' : ''
      }`}
    >
      <button
        type="button"
        onClick={!hasApiKey && !isLive ? onOpenSetup : onToggleExpand}
        className="pill-no-drag flex min-w-0 flex-1 items-center gap-2.5 text-left outline-none"
        title={expanded ? 'Collapse panel (Ctrl+Shift+L)' : 'Expand panel (Ctrl+Shift+L)'}
      >
        <span className={`h-2 w-2 shrink-0 rounded-full ${dotColor}`} />

        <div className="flex h-4 shrink-0 items-center gap-[2px]" aria-hidden="true">
          {BAR_WEIGHTS.map((_, i) => (
            <span
              key={i}
              ref={(el) => {
                barRefs.current[i] = el;
              }}
              className="block h-4 w-[2.5px] origin-center rounded-full bg-zinc-600"
              style={{ transform: 'scaleY(0.14)' }}
            />
          ))}
        </div>

        <span className="tabular truncate text-[12px] font-medium tracking-[-0.01em] text-zinc-100">
          {statusText}
        </span>
      </button>

      <div className="pill-no-drag flex shrink-0 items-center gap-0.5">
        {emergencyStopped && (
          <button
            type="button"
            onClick={onRearmEmergencyStop}
            title="Re-arm desktop control after Emergency Stop"
            className="flex h-7 items-center gap-1 rounded-full bg-red-500 px-2 text-[10px] font-semibold text-white hover:bg-red-400"
          >
            Re-Arm
          </button>
        )}

        {preemptState.preempted && (
          <button
            type="button"
            onClick={onResumePreempt}
            title="Resume agent control"
            className="flex h-7 items-center gap-1 rounded-full bg-amber-400 px-2 text-[10px] font-semibold text-zinc-950 hover:bg-amber-300"
          >
            <RotateCcw className="h-3 w-3" />
            Resume
          </button>
        )}

        {computerUseActive && (
          <button
            type="button"
            onClick={onCancelComputerUse}
            title="Stop Computer Use agent (Esc × 2, keeps voice live)"
            className="flex h-7 w-7 items-center justify-center rounded-full bg-amber-500/20 text-amber-300 hover:bg-red-500/25 hover:text-red-300"
          >
            <OctagonX className="h-3.5 w-3.5" />
          </button>
        )}

        {isLive && (
          <button
            type="button"
            onClick={onToggleMute}
            title="Mute / unmute mic (Ctrl+Shift+Space)"
            className={`flex h-7 w-7 items-center justify-center rounded-full ${
              micMuted
                ? 'bg-zinc-800 text-amber-400 hover:bg-zinc-700'
                : 'text-zinc-300 hover:bg-white/10 hover:text-white'
            }`}
          >
            {micMuted ? <MicOff className="h-3.5 w-3.5" /> : <Mic className="h-3.5 w-3.5" />}
          </button>
        )}

        <button
          type="button"
          onClick={onToggleVision}
          title={screenStreamActive ? 'Stop screen vision' : 'Stream screen to Gemini'}
          className={`flex h-7 w-7 items-center justify-center rounded-full ${
            screenStreamActive
              ? 'bg-white text-zinc-950'
              : 'text-zinc-400 hover:bg-white/10 hover:text-white'
          }`}
        >
          <Eye className="h-3.5 w-3.5" />
        </button>

        <button
          type="button"
          onClick={hasApiKey ? onStartStop : onOpenSetup}
          disabled={isConnecting}
          title={isLive ? 'End live session' : hasApiKey ? 'Start live session' : 'Configure API key'}
          className={`flex h-7 w-7 items-center justify-center rounded-full disabled:opacity-40 ${
            isLive
              ? 'bg-zinc-800 text-red-400 hover:bg-red-500/20'
              : hasApiKey
                ? 'bg-white text-zinc-950 hover:bg-zinc-200'
                : 'bg-zinc-800 text-zinc-300 hover:bg-zinc-700'
          }`}
        >
          {isLive ? (
            <Square className="h-2.5 w-2.5 fill-current" />
          ) : (
            <Play className="ml-0.5 h-3 w-3 fill-current" />
          )}
        </button>

        <button
          type="button"
          onClick={onToggleExpand}
          title={expanded ? 'Collapse (Ctrl+Shift+L)' : 'Expand (Ctrl+Shift+L)'}
          className="flex h-7 w-7 items-center justify-center rounded-full text-zinc-400 hover:bg-white/10 hover:text-white"
        >
          {expanded ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
        </button>

        {onHidePill && (
          <button
            type="button"
            onClick={onHidePill}
            title="Minimize to tray (Ctrl+Shift+L to restore)"
            className="flex h-6 w-6 items-center justify-center rounded-full text-zinc-500 opacity-0 transition group-hover:opacity-100 hover:bg-white/10 hover:text-zinc-200"
          >
            <X className="h-3 w-3" />
          </button>
        )}
      </div>
    </div>
  );
}
