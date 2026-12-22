import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { PillBar } from './components/PillBar';
import { ApprovalStrip } from './components/ApprovalStrip';
import type { GlassClientRect, GlassSurfaceState, PillAction, PillSnapshot } from './types/electron';

const initialState: PillSnapshot = {
  connectionState: 'idle', interactionStatus: 'IDLE', activeToolVerb: null,
  computerUseActive: false, preemptState: { preempted: false, trigger: null, requiresExplicitResume: false },
  bridgeConnected: false, hasApiKey: false, micMuted: false, triggerMode: 'vad', pttActive: false,
  ttfaMs: null, lastToolMs: null, screenStreamActive: false, emergencyStopped: false,
  approval: null, voiceStatus: null,
  dockPosition: 'top',
};

const initialGlassState: GlassSurfaceState = {
  native: false,
  pillTone: 'dark',
  approvalTone: 'dark',
};

/**
 * Extract a rounded DIP client rect suitable for native backdrop panel alignment.
 *
 * @param el - Measured DOM element, or null when unmounted.
 * @returns Rounded `{ x, y, width, height }` rect, or null if unavailable/empty.
 */
function measureGlassRect(el: HTMLElement | null): GlassClientRect | null {
  if (!el) return null;
  const r = el.getBoundingClientRect();
  if (r.width < 20 || r.height < 20) return null;
  return {
    x: Math.max(0, Math.round(r.x)),
    y: Math.max(0, Math.round(r.y)),
    width: Math.round(r.width),
    height: Math.round(r.height),
  };
}

export function PillWindow() {
  const [state, setState] = useState(initialState);
  const [glassState, setGlassState] = useState<GlassSurfaceState>(initialGlassState);
  const pillWrapRef = useRef<HTMLDivElement | null>(null);
  const approvalWrapRef = useRef<HTMLDivElement | null>(null);
  const lastGlassKeyRef = useRef('');
  const micRmsRef = useRef(0);
  const speakerRmsRef = useRef(0);
  const isSpeakingRef = useRef(false);
  const bridge = window.pillBridge;

  useEffect(() => {
    if (!bridge) return;
    const offState = bridge.onPillState(setState);
    const offMeter = bridge.onPillMeter(({ mic, speaker, speaking }) => {
      micRmsRef.current = mic;
      speakerRmsRef.current = speaker;
      isSpeakingRef.current = speaking;
    });
    const offGlass = bridge.onGlassState?.(setGlassState);
    void bridge.getGlassState?.().then((next) => {
      if (next) setGlassState(next);
    });
    bridge.requestPillState();
    return () => { offState(); offMeter(); offGlass?.(); };
  }, [bridge]);

  useLayoutEffect(() => {
    if (!bridge?.setGlassRects) return;
    const sendRects = () => {
      const payload = {
        pill: measureGlassRect(pillWrapRef.current),
        approval: measureGlassRect(approvalWrapRef.current),
      };
      const key = JSON.stringify(payload);
      if (key === lastGlassKeyRef.current) return;
      lastGlassKeyRef.current = key;
      bridge.setGlassRects?.(payload);
    };
    sendRects();
    const ro = typeof ResizeObserver === 'function' ? new ResizeObserver(sendRects) : null;
    if (pillWrapRef.current) ro?.observe(pillWrapRef.current);
    if (approvalWrapRef.current) ro?.observe(approvalWrapRef.current);
    ro?.observe(document.documentElement);
    window.addEventListener('resize', sendRects);
    return () => {
      ro?.disconnect();
      window.removeEventListener('resize', sendRects);
    };
  }, [bridge, state.approval, state.dockPosition]);

  const glassMode = glassState.native ? 'native' : 'css';
  const action = (type: Exclude<PillAction['type'], 'approve' | 'deny'>) => bridge?.sendPillAction({ type });
  return (
    <main className={`flex h-full w-full items-center gap-2 p-4 ${state.dockPosition === 'bottom' ? 'flex-col-reverse' : 'flex-col'}`}>
      <div ref={pillWrapRef} className="shrink-0">
        <PillBar
          {...state}
          compactOnly
          expanded={false}
          glassMode={glassMode}
          glassTone={glassState.pillTone}
          micRmsRef={micRmsRef}
          speakerRmsRef={speakerRmsRef}
          isSpeakingRef={isSpeakingRef}
          onStartStop={() => action('start-stop')}
          onToggleMute={() => action('mute')}
          onPttDown={() => action('ptt-down')}
          onPttUp={() => action('ptt-up')}
          onToggleVision={() => action('vision')}
          onOpenDashboard={() => void bridge?.openDashboard()}
          onCancelComputerUse={() => action('cancel')}
          onResumePreempt={() => action('resume')}
          onRearmEmergencyStop={() => action('rearm')}
          onHidePill={() => void bridge?.hide()}
        />
      </div>
      {state.approval && (
        <div ref={approvalWrapRef} className="shrink-0">
          <ApprovalStrip
            approval={state.approval}
            voiceStatus={state.voiceStatus}
            glassMode={glassMode}
            glassTone={glassState.approvalTone}
            micRmsRef={micRmsRef}
            onApprove={(callId) => bridge?.sendPillAction({ type: 'approve', callId })}
            onDeny={(callId) => bridge?.sendPillAction({ type: 'deny', callId })}
          />
        </div>
      )}
    </main>
  );
}
