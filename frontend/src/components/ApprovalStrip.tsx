/**
 * Instant Approval HUD popped beneath the Pill whenever a gated Windows action,
 * Computer Use safety gate, Agent Browser step, Routine/Playbook gate, session
 * budget checkpoint, or keyboard preemption awaits confirmation (in Tiered or
 * Confirm All modes).
 *
 * Supports instant 1-click Allow/Deny buttons, `Enter`/`Esc` keyboard shortcuts,
 * AND hands-free voice approval simultaneously so confirmations never stall.
 */

import { Check, Loader2, Mic, MicOff, ShieldAlert, Volume2, X } from 'lucide-react';
import { type RefObject, useEffect, useRef, useState } from 'react';
import type { PendingApproval, VoiceApprovalStatus } from '../types/app';

export interface ApprovalStripProps {
  /** Active confirmation payload awaiting a verdict. */
  approval: PendingApproval;
  /** Latest voice listener state transition from `VoiceApprovalController`. */
  voiceStatus?: VoiceApprovalStatus | null;
  /** Live microphone RMS ref (`0..1`) driving reactive level bars without React re-renders. */
  micRmsRef?: RefObject<number>;
  /** Instant approval callback invoked by clicking Allow or pressing `Enter`. */
  onApprove?: (callId: string) => void;
  /** Instant deny callback invoked by clicking Deny or pressing `Escape`. */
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
 * Render the instant-action + voice-ready Approval HUD beneath the floating Pill.
 *
 * @param props - Approval metadata, live voice status, mic RMS ref, and instant approve/deny handlers.
 * @returns Compact confirmation HUD element with 1-click buttons and keyboard/voice controls.
 */
export function ApprovalStrip({
  approval,
  voiceStatus,
  micRmsRef,
  onApprove,
  onDeny,
  glassMode = 'css',
  glassTone = 'dark',
}: ApprovalStripProps) {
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
    if (!onApprove && !onDeny) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && onDeny) {
        e.preventDefault();
        onDeny(approval.callId);
        return;
      }
      if (e.key === 'Enter' && onApprove) {
        const tag = (e.target as HTMLElement | null)?.tagName;
        if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
        e.preventDefault();
        onApprove(approval.callId);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [approval.callId, onApprove, onDeny]);

  const vState = voiceStatus?.state ?? 'listening';
  const approveHint = approval.approveHint ?? 'Allow';
  const denyHint = approval.denyHint ?? 'Deny';
  const useDefaultHints =
    (approveHint.toLowerCase() === 'approve' || approveHint.toLowerCase() === 'allow') &&
    denyHint.toLowerCase() === 'deny';
  const listeningPhrase = useDefaultHints
    ? 'Click Allow, press Enter, or say "OK"'
    : `Click ${approveHint}, press Enter, or say "${approveHint}"`;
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
            ? 'Approved'
            : vState === 'denied'
              ? 'Denied'
              : vState === 'muted'
                ? 'Click Allow or press Enter'
                : vState === 'fallback'
                  ? `Offline voice · Say "${approveHint}" or click Allow`
                  : listeningPhrase);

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
          {onApprove && (
            <button
              type="button"
              onClick={() => onApprove(approval.callId)}
              className="flex items-center gap-1 rounded-md bg-emerald-500/25 px-2 py-0.5 text-[10px] font-semibold text-emerald-200 transition hover:bg-emerald-500/40 focus-visible:outline focus-visible:outline-2 focus-visible:outline-emerald-300"
              title={`${approveHint} (Enter)`}
            >
              <Check className="h-3 w-3" />
              {approveHint}
            </button>
          )}
          {onDeny && (
            <button
              type="button"
              onClick={() => onDeny(approval.callId)}
              className="flex items-center gap-1 rounded-md bg-red-500/20 px-2 py-0.5 text-[10px] font-semibold text-red-200 transition hover:bg-red-500/35 focus-visible:outline focus-visible:outline-2 focus-visible:outline-red-300"
              title={`${denyHint} (Esc)`}
            >
              <X className="h-3 w-3" />
              {denyHint}
            </button>
          )}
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
