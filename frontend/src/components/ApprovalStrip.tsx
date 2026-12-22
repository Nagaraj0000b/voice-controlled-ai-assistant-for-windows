/**
 * Pure hands-free Voice Approval HUD popped beneath the Pill whenever a destructive
 * Windows action, Computer Use safety gate, Agent Browser step, Routine/Playbook gate,
 * session budget checkpoint, or keyboard preemption awaits confirmation.
 *
 * Intentionally renders zero clickable Allow/Deny buttons and no Enter-to-approve
 * shortcut so every permission decision flows strictly through voice mode (with `Esc`
 * retained solely as a silent safety abort/deny).
 */

import { Check, Loader2, Mic, MicOff, ShieldAlert, Volume2, X } from 'lucide-react';
import { type RefObject, useEffect, useRef, useState } from 'react';
import type { PendingApproval, VoiceApprovalStatus } from '../types/app';

export interface ApprovalStripProps {
  /** Active confirmation payload awaiting a spoken verdict. */
  approval: PendingApproval;
  /** Latest voice listener state transition from `VoiceApprovalController`. */
  voiceStatus?: VoiceApprovalStatus | null;
  /** Live microphone RMS ref (`0..1`) driving reactive level bars without React re-renders. */
  micRmsRef?: RefObject<number>;
  /** Silent emergency deny callback invoked strictly by pressing `Escape`. */
  onDeny?: (callId: string) => void;
  /** Whether a native Windows refractive glass panel sits beneath this HUD. */
  glassMode?: 'native' | 'css';
  /** Adaptive foreground contrast tone derived from background luminance. */
  glassTone?: 'dark' | 'light';
}

const LEVEL_WEIGHTS = [0.45, 0.78, 1.0, 0.72, 0.42] as const;

function summarizeApproval(a: PendingApproval): string {
  const target =
    (typeof a.args.reason === 'string' && a.args.reason) ||
    (typeof a.args.title_or_process === 'string' && a.args.title_or_process) ||
    (typeof a.args.action === 'string' && a.args.action) ||
    (Array.isArray(a.args.keys) && a.args.keys.join('+')) ||
    (typeof a.args.command === 'string' && a.args.command.slice(0, 60)) ||
    '';
  return target ? `${a.toolName}: ${target}` : a.toolName;
}

/**
 * Render the click-free Voice Approval HUD beneath the floating Pill.
 *
 * @param props - Approval metadata, live voice status, optional mic RMS ref, and silent `Esc` handler.
 * @returns Compact voice-only confirmation HUD element.
 */
export function ApprovalStrip({ approval, voiceStatus, micRmsRef, onDeny, glassMode = 'css', glassTone = 'dark' }: ApprovalStripProps) {
  const timeoutSec = 45;
  const [remainingSec, setRemainingSec] = useState<number>(timeoutSec);
  const barRefs = useRef<Array<HTMLSpanElement | null>>([]);

  useEffect(() => {
    const update = () => {
      const elapsed = Math.floor((Date.now() - approval.createdAt) / 1000);
      setRemainingSec(Math.max(0, timeoutSec - elapsed));
    };
    update();
    const id = window.setInterval(update, 500);
    return () => window.clearInterval(id);
  }, [approval.callId, approval.createdAt]);

  useEffect(() => {
    if (!onDeny) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        onDeny(approval.callId);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [approval.callId, onDeny]);

  const vState = voiceStatus?.state ?? 'listening';
  const approveHint = approval.approveHint ?? 'Approve';
  const denyHint = approval.denyHint ?? 'Deny';
  const useDefaultHints =
    approveHint.toLowerCase() === 'approve' && denyHint.toLowerCase() === 'deny';
  const badgeText = useDefaultHints
    ? 'Voice: “Approve / OK” · “No / Deny”'
    : `Voice: “${approveHint}” / “${denyHint}”`;
  const listeningPhrase = useDefaultHints
    ? 'Say "Approve" / "Okay" or "No" / "Deny"'
    : `Say "${approveHint}" or "${denyHint}"`;
  const isMeterActive =
    vState === 'listening' || vState === 'hearing' || vState === 'retry' || vState === 'fallback';

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.requestAnimationFrame !== 'function') return;
    let rafId = 0;
    const tick = () => {
      const rawRms = isMeterActive ? (micRmsRef?.current ?? 0) : 0;
      const norm = Math.min(1, Math.max(0, rawRms * 16));
      for (let i = 0; i < LEVEL_WEIGHTS.length; i++) {
        const el = barRefs.current[i];
        if (!el) continue;
        const scale = isMeterActive ? Math.max(0.18, norm * LEVEL_WEIGHTS[i]) : 0.14;
        el.style.transform = `scaleY(${scale.toFixed(3)})`;
      }
      rafId = window.requestAnimationFrame(tick);
    };
    rafId = window.requestAnimationFrame(tick);
    return () => window.cancelAnimationFrame(rafId);
  }, [isMeterActive, micRmsRef]);

  const vMsg =
    voiceStatus?.message ||
    (vState === 'speaking_prompt'
      ? 'Speaking prompt…'
      : vState === 'hearing'
        ? 'Hearing you…'
        : vState === 'checking'
          ? 'Checking voice…'
          : vState === 'approved'
            ? 'Approved by voice'
            : vState === 'denied'
              ? 'Denied by voice'
              : vState === 'muted'
                ? 'Opening microphone for voice approval…'
                : vState === 'fallback'
                  ? `Offline voice mode · Say "${approveHint}" or "${denyHint}"`
                  : `Listening · ${listeningPhrase}`);

  const statusColorClass =
    vState === 'denied'
      ? 'text-red-300'
      : vState === 'approved'
        ? 'text-emerald-300'
        : vState === 'retry' || vState === 'fallback'
          ? 'text-amber-300'
          : vState === 'checking' || vState === 'speaking_prompt'
            ? 'text-cyan-300'
            : vState === 'muted'
              ? 'text-zinc-400'
              : 'text-emerald-300';

  const barColorClass =
    vState === 'hearing'
      ? 'bg-emerald-400'
      : vState === 'retry' || vState === 'fallback'
        ? 'bg-amber-400'
        : 'bg-emerald-300/80';

  return (
    <div
      data-glass-mode={glassMode}
      data-glass-tone={glassTone}
      className="pill-surface pill-surface-approval pill-no-drag relative flex w-[412px] flex-col gap-1.5 rounded-xl border border-amber-400/40 px-3 py-2 text-[12px]"
      role="status"
      aria-live="polite"
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex min-w-0 flex-1 items-center gap-2">
          <ShieldAlert className="h-3.5 w-3.5 shrink-0 text-amber-400" />
          <span className="pill-fg truncate font-mono text-[11px]" title={summarizeApproval(approval)}>
            {summarizeApproval(approval)}
          </span>
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          <span className="pill-fg-muted pill-btn-muted rounded px-1.5 py-0.5 text-[9px] font-medium">
            {badgeText}
          </span>
          <span className="pill-approval-timer tabular shrink-0 rounded bg-amber-500/15 px-1.5 py-0.5 font-mono text-[9px] text-amber-300">
            {remainingSec}s
          </span>
        </div>
      </div>

      <div className={`flex items-center justify-between gap-2 text-[10px] ${statusColorClass}`}>
        <div className="flex min-w-0 flex-1 items-center gap-1.5">
          {vState === 'checking' ? (
            <Loader2 className="h-3 w-3 shrink-0 animate-spin" />
          ) : vState === 'speaking_prompt' ? (
            <Volume2 className="h-3 w-3 shrink-0 animate-pulse" />
          ) : vState === 'approved' ? (
            <Check className="h-3 w-3 shrink-0" />
          ) : vState === 'denied' ? (
            <X className="h-3 w-3 shrink-0" />
          ) : vState === 'muted' ? (
            <MicOff className="h-3 w-3 shrink-0" />
          ) : (
            <Mic className={`h-3 w-3 shrink-0 ${vState === 'listening' || vState === 'hearing' ? 'animate-pulse' : ''}`} />
          )}
          <span className="truncate font-medium" title={vMsg}>
            {vMsg}
          </span>
        </div>

        <div className="flex h-3 shrink-0 items-center gap-[2px]" aria-hidden="true">
          {LEVEL_WEIGHTS.map((_, i) => (
            <span
              key={i}
              ref={(el) => {
                barRefs.current[i] = el;
              }}
              className={`block h-3 w-[2px] origin-center rounded-full ${isMeterActive ? barColorClass : 'bg-zinc-600'}`}
              style={{ transform: 'scaleY(0.14)' }}
            />
          ))}
        </div>
      </div>
    </div>
  );
}
