/**
 * Compact frameless always-on-top Floating Pill bar.
 * Displays live active tool verb when executing, rAF 5-bar micro-equalizer
 * (0 React re-renders during speech), and instant mic/vision/play/expand actions.
 */

import { ChevronDown, ChevronUp, Eye, GripVertical, Mic, MicOff, OctagonX, PanelTop, Play, RotateCcw, Square, X } from 'lucide-react';
import { useEffect, useRef, type MutableRefObject, type PointerEvent as ReactPointerEvent } from 'react';
import type { ConnectionState } from '../lib/geminiLiveClient';
import type { UserPreemptState } from '../types/app';

export const PILL_DRAG_THRESHOLD_PX = 4;

export interface PillBarProps {
  compactOnly?: boolean;
  connectionState: ConnectionState;
  interactionStatus: string;
  activeToolVerb: string | null;
  computerUseActive: boolean;
  preemptState: UserPreemptState;
  bridgeConnected: boolean;
  hasApiKey: boolean;
  micMuted: boolean;
  triggerMode?: 'vad' | 'ptt';
  pttActive?: boolean;
  isSpeakingRef: MutableRefObject<boolean>;
  micRmsRef: MutableRefObject<number>;
  speakerRmsRef: MutableRefObject<number>;
  ttfaMs: number | null;
  lastToolMs: number | null;
  screenStreamActive: boolean;
  expanded: boolean;
  emergencyStopped: boolean;
  glassMode?: 'native' | 'css';
  glassTone?: 'dark' | 'light';
  onStartStop: () => void;
  onToggleMute: () => void;
  onPttDown?: () => void;
  onPttUp?: () => void;
  onToggleVision: () => void;
  onToggleExpand?: () => void;
  onOpenSetup?: () => void;
  onOpenDashboard?: () => void;
  onCancelComputerUse: () => void;
  onResumePreempt: () => void;
  onRearmEmergencyStop: () => void;
  onHidePill?: () => void;
}

const BAR_WEIGHTS = [0.55, 0.9, 1.15, 0.85, 0.5] as const;

export function PillBar({
  compactOnly = false,
  connectionState,
  interactionStatus,
  activeToolVerb,
  computerUseActive,
  preemptState,
  bridgeConnected,
  hasApiKey,
  micMuted,
  triggerMode = 'vad',
  pttActive = false,
  isSpeakingRef,
  micRmsRef,
  speakerRmsRef,
  screenStreamActive,
  expanded,
  emergencyStopped,
  glassMode = 'css',
  glassTone = 'dark',
  onStartStop,
  onToggleMute,
  onPttDown,
  onPttUp,
  onToggleVision,
  onToggleExpand,
  onOpenSetup,
  onOpenDashboard,
  onCancelComputerUse,
  onResumePreempt,
  onRearmEmergencyStop,
  onHidePill,
}: PillBarProps) {
  const barRefs = useRef<Array<HTMLSpanElement | null>>([]);
  const dragRef = useRef<{
    pointerId: number;
    startX: number;
    startY: number;
    lastX: number;
    lastY: number;
    dragging: boolean;
  } | null>(null);
  const suppressClickRef = useRef(false);
  const isLive = connectionState === 'live' || connectionState === 'resuming';
  const isConnecting = connectionState === 'connecting';
  const isPttMode = triggerMode === 'ptt';

  useEffect(() => {
    let rafId = 0;
    let smooth = 0;
    let phase = 0;
    const animated = isConnecting || isLive || Boolean(activeToolVerb);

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
          ? (glassTone === 'light' ? '#0f172a' : '#f4f4f5')
          : activeToolVerb
            ? '#f59e0b'
            : isLive && !micMuted && smooth > 0.05
              ? '#22c55e'
              : isConnecting
                ? '#f59e0b'
                : (glassTone === 'light' ? 'rgba(15, 23, 42, 0.38)' : 'rgba(255, 255, 255, 0.34)');
      }
      if (animated) rafId = window.requestAnimationFrame(tick);
    };

    tick();
    return () => window.cancelAnimationFrame(rafId);
  }, [activeToolVerb, glassTone, isConnecting, isLive, isSpeakingRef, micMuted, micRmsRef, speakerRmsRef]);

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
      return preemptState.requiresExplicitResume ? 'Paused · Say Resume' : 'Paused · You took control';
    }
    if (connectionState === 'error') return 'Error';
    if (isConnecting) return pttActive ? 'PTT Connecting…' : 'Connecting';
    if (connectionState === 'resuming') return 'Resuming';
    if (activeToolVerb) return activeToolVerb;
    if (pttActive) return 'Listening · PTT';
    if (isLive) {
      if (interactionStatus === 'IN_PROGRESS') return 'Thinking…';
      if (micMuted) return isPttMode ? 'Hold RAlt+,' : 'Muted (Ctrl+D)';
      if (screenStreamActive) return 'Sharing';
      return 'Listening';
    }
    if (!hasApiKey) return compactOnly ? 'Set up via tray' : 'Add API key';
    if (!bridgeConnected) return 'Bridge offline';
    return 'Gemini Live';
  })();

  /**
   * Handle pointer drag-vs-click on the Pill status surface:
   * movement > 4 px drags the Electron window cleanly; short click expands/collapses.
   */
  const handleStatusPointerDown = (e: ReactPointerEvent<HTMLButtonElement>) => {
    if (e.button !== 0 || !window.pillBridge?.isElectron) return;
    suppressClickRef.current = false;
    dragRef.current = {
      pointerId: e.pointerId,
      startX: e.screenX,
      startY: e.screenY,
      lastX: e.screenX,
      lastY: e.screenY,
      dragging: false,
    };
    try {
      e.currentTarget.setPointerCapture(e.pointerId);
    } catch {}
  };

  const handleStatusPointerMove = (e: ReactPointerEvent<HTMLButtonElement>) => {
    const st = dragRef.current;
    if (!st || st.pointerId !== e.pointerId) return;
    const totalDx = e.screenX - st.startX;
    const totalDy = e.screenY - st.startY;
    if (!st.dragging && Math.hypot(totalDx, totalDy) >= PILL_DRAG_THRESHOLD_PX) {
      st.dragging = true;
      suppressClickRef.current = true;
      if (window.pillBridge?.dragStart) {
        void window.pillBridge.dragStart();
      }
    }
    if (st.dragging) {
      if (window.pillBridge?.dragMove) {
        void window.pillBridge.dragMove();
      } else {
        const dx = e.screenX - st.lastX;
        const dy = e.screenY - st.lastY;
        if (dx !== 0 || dy !== 0) void window.pillBridge?.moveBy(dx, dy);
      }
      st.lastX = e.screenX;
      st.lastY = e.screenY;
    }
  };

  const handleStatusPointerEnd = (e: ReactPointerEvent<HTMLButtonElement>) => {
    const st = dragRef.current;
    if (!st || st.pointerId !== e.pointerId) return;
    if (st.dragging && window.pillBridge?.dragEnd) {
      void window.pillBridge.dragEnd();
    }
    dragRef.current = null;
    try {
      if (e.currentTarget.hasPointerCapture(e.pointerId)) {
        e.currentTarget.releasePointerCapture(e.pointerId);
      }
    } catch {}
  };

  const micTooltip = isPttMode
    ? 'Hold to talk (Right Alt + ,) · Right Alt + . toggles session'
    : isLive
      ? 'Mute / unmute (Ctrl+Shift+Space) · Hold Right Alt + , for PTT'
      : 'Start Live session · Hold Right Alt + , for PTT · Right Alt + . toggles session';

  return (
    <div
      data-glass-mode={glassMode}
      data-glass-tone={glassTone}
      className={`group pill-drag pill-surface pill-redesign relative flex h-[48px] w-[364px] items-center justify-between gap-1.5 rounded-full px-2.5 ${
        pttActive
          ? 'ring-1 ring-emerald-400/75'
          : preemptState.preempted
            ? 'ring-1 ring-amber-400/50'
            : ''
      }`}
    >
      <div
        className="pill-drag pill-fg-subtle flex h-7 w-4 shrink-0 cursor-grab items-center justify-center transition active:cursor-grabbing"
        title="Drag to move Pill"
        aria-label="Drag handle"
      >
        <GripVertical className="h-3.5 w-3.5" />
      </div>

      <button
        type="button"
        onPointerDown={handleStatusPointerDown}
        onPointerMove={handleStatusPointerMove}
        onPointerUp={handleStatusPointerEnd}
        onPointerCancel={handleStatusPointerEnd}
        onClick={() => {
          if (suppressClickRef.current) {
            suppressClickRef.current = false;
            return;
          }
          if (compactOnly) return;
          if (!hasApiKey && !isLive) onOpenSetup?.();
          else onToggleExpand?.();
        }}
        className="pill-no-drag flex min-w-0 flex-1 cursor-grab items-center gap-2 text-left outline-none active:cursor-grabbing"
        title={compactOnly ? 'Drag to move Pill' : expanded ? 'Drag to move · Click to collapse (Ctrl+Shift+L)' : 'Drag to move · Click to expand (Ctrl+Shift+L)'}
      >
        <span className={`h-2 w-2 shrink-0 rounded-full ${pttActive ? 'bg-emerald-400 animate-pulse' : dotColor}`} />

        <div className="flex h-4 shrink-0 items-center gap-[2px]" aria-hidden="true">
          {BAR_WEIGHTS.map((_, i) => (
            <span
              key={i}
              ref={(el) => {
                barRefs.current[i] = el;
              }}
              className="block h-4 w-[2.5px] origin-center rounded-full"
              style={{
                transform: 'scaleY(0.14)',
                backgroundColor: glassTone === 'light' ? 'rgba(15, 23, 42, 0.38)' : 'rgba(255, 255, 255, 0.34)',
              }}
            />
          ))}
        </div>

        <span className="pill-fg tabular truncate text-[12px] font-medium tracking-[-0.01em]">
          {statusText}
        </span>
      </button>

      <div className="pill-no-drag pill-controls flex shrink-0 items-center gap-0.5">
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

        <button
          type="button"
          onPointerDown={(e) => {
            if (compactOnly && !hasApiKey) return;
            if (!isPttMode || e.button !== 0) return;
            try {
              e.currentTarget.setPointerCapture(e.pointerId);
            } catch {}
            onPttDown?.();
          }}
          onPointerUp={() => {
            if (isPttMode) onPttUp?.();
          }}
          onPointerCancel={() => {
            if (isPttMode) onPttUp?.();
          }}
          onLostPointerCapture={() => {
            if (isPttMode) onPttUp?.();
          }}
          onClick={() => {
            if (isPttMode) return;
            if (!hasApiKey && !isLive) {
              if (!compactOnly) onOpenSetup?.();
              return;
            }
            if (isLive) onToggleMute();
            else onStartStop();
          }}
          title={micTooltip}
          aria-label={isPttMode ? 'Push to talk' : 'Microphone toggle'}
          aria-pressed={pttActive || (isLive && !micMuted)}
          className={`pill-action-button flex h-7 w-7 items-center justify-center rounded-full transition ${
            pttActive
              ? 'bg-emerald-500 text-zinc-950 shadow-[0_0_12px_rgba(16,185,129,0.55)]'
              : isLive && micMuted
                ? 'pill-btn-muted text-amber-400'
                : isLive
                  ? 'pill-icon-btn pill-fg'
                  : isPttMode
                    ? 'pill-btn-ptt-idle'
                    : 'pill-icon-btn pill-fg-muted'
          }`}
        >
          {isLive && micMuted && !pttActive ? <MicOff className="h-3.5 w-3.5" /> : <Mic className="h-3.5 w-3.5" />}
        </button>

        <button
          type="button"
          onClick={onToggleVision}
          title={screenStreamActive ? 'Stop screen vision' : 'Stream screen to Gemini'}
          className={`pill-action-button flex h-7 w-7 items-center justify-center rounded-full transition ${
            screenStreamActive
              ? 'pill-btn-primary'
              : 'pill-icon-btn pill-fg-muted'
          }`}
        >
          <Eye className="h-3.5 w-3.5" />
        </button>

        <button
          type="button"
          onClick={hasApiKey ? onStartStop : onOpenSetup}
          disabled={isConnecting || (compactOnly && !hasApiKey && !isLive)}
          title={isLive ? 'End live session' : hasApiKey ? 'Start live session' : compactOnly ? 'Configure API key in dashboard from the tray' : 'Configure API key'}
          className={`pill-action-button flex h-7 w-7 items-center justify-center rounded-full transition disabled:opacity-40 ${
            isLive
              ? 'pill-btn-live-end'
              : hasApiKey
                ? 'pill-btn-primary'
                : 'pill-btn-muted pill-fg'
          }`}
        >
          {isLive ? (
            <Square className="h-2.5 w-2.5 fill-current" />
          ) : (
            <Play className="ml-0.5 h-3 w-3 fill-current" />
          )}
        </button>

        {!compactOnly && <button
          type="button"
          onClick={onToggleExpand}
          title={expanded ? 'Collapse (Ctrl+Shift+L)' : 'Expand (Ctrl+Shift+L)'}
          className="pill-icon-btn pill-fg-muted pill-action-button flex h-7 w-7 items-center justify-center rounded-full transition"
        >
          {expanded ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
        </button>}

        {onOpenDashboard && (
          <><span className="pill-control-divider pill-fg-muted" aria-hidden="true"/><button type="button" onClick={onOpenDashboard} aria-label="Open dashboard" title="Open dashboard (Ctrl+Shift+L)" className="pill-icon-btn pill-fg-muted pill-action-button flex h-7 w-7 items-center justify-center rounded-full transition">
            <PanelTop className="h-3.5 w-3.5" />
          </button></>
        )}

        {onHidePill && (
          <button
            type="button"
            onClick={onHidePill}
            aria-label="Hide pill"
            title={compactOnly ? 'Hide Pill (restore from tray menu)' : 'Minimize to tray (Ctrl+Shift+L to restore)'}
            className="pill-icon-btn pill-fg-subtle flex h-6 w-6 items-center justify-center rounded-full transition hover:opacity-100"
          >
            <X className="h-3 w-3" />
          </button>
        )}
      </div>
    </div>
  );
}
