import { useEffect, useRef, useState } from 'react';
import { PillBar } from './components/PillBar';
import { ApprovalStrip } from './components/ApprovalStrip';
import type { PillAction, PillSnapshot } from './types/electron';

const initialState: PillSnapshot = {
  connectionState: 'idle', interactionStatus: 'IDLE', activeToolVerb: null,
  computerUseActive: false, preemptState: { preempted: false, trigger: null, requiresExplicitResume: false },
  bridgeConnected: false, hasApiKey: false, micMuted: false, triggerMode: 'vad', pttActive: false,
  ttfaMs: null, lastToolMs: null, screenStreamActive: false, emergencyStopped: false,
  approval: null, voiceStatus: null,
  dockPosition: 'top',
};

export function PillWindow() {
  const [state, setState] = useState(initialState);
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
    bridge.requestPillState();
    return () => { offState(); offMeter(); };
  }, [bridge]);

  const action = (type: Exclude<PillAction['type'], 'deny'>) => bridge?.sendPillAction({ type });
  return (
    <main className={`flex h-full w-full items-center gap-2 p-3 ${state.dockPosition === 'bottom' ? 'flex-col-reverse' : 'flex-col'}`}>
      <PillBar
        {...state}
        compactOnly
        expanded={false}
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
      {state.approval && <ApprovalStrip
        approval={state.approval}
        voiceStatus={state.voiceStatus}
        micRmsRef={micRmsRef}
        onDeny={(callId) => bridge?.sendPillAction({ type: 'deny', callId })}
      />}
    </main>
  );
}
