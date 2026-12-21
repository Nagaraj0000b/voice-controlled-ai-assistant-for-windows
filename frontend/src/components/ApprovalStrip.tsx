/**
 * Voice-first inline confirmation strip popped beneath the Pill when a
 * destructive Windows action, routine step, or Computer Use safety gate awaits approval.
 * Displays live voice recognition status while keeping Allow/Deny buttons & Enter/Esc as fallbacks.
 */

import { Check, Loader2, Mic, MicOff, ShieldAlert, X } from 'lucide-react';
import { useEffect, useState } from 'react';
import type { PendingApproval, VoiceApprovalStatus } from '../types/app';

export interface ApprovalStripProps {
  approval: PendingApproval;
  voiceStatus?: VoiceApprovalStatus | null;
  onApprove: (callId: string) => void;
  onDeny: (callId: string) => void;
}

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

export function ApprovalStrip({ approval, voiceStatus, onApprove, onDeny }: ApprovalStripProps) {
  const timeoutSec = 45;
  const [remainingSec, setRemainingSec] = useState<number>(timeoutSec);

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
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.ctrlKey && !e.altKey) {
        e.preventDefault();
        onApprove(approval.callId);
      } else if (e.key === 'Escape') {
        e.preventDefault();
        onDeny(approval.callId);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [approval.callId, onApprove, onDeny]);

  const vState = voiceStatus?.state ?? 'listening';
  const vMsg =
    voiceStatus?.message ||
    (vState === 'muted'
      ? 'Mic muted · Type Approve/Deny or click'
      : vState === 'checking'
        ? 'Checking voice…'
        : 'Listening · Say "Approve" or "Deny"');

  return (
    <div className="pill-surface pill-no-drag flex w-[412px] flex-col gap-1.5 rounded-xl border border-amber-400/35 px-3 py-2 text-[12px]">
      <div className="flex items-center justify-between gap-2">
        <div className="flex min-w-0 flex-1 items-center gap-2">
          <ShieldAlert className="h-3.5 w-3.5 shrink-0 text-amber-400" />
          <span className="truncate font-mono text-[11px] text-zinc-100" title={summarizeApproval(approval)}>
            {summarizeApproval(approval)}
          </span>
          <span className="tabular shrink-0 rounded bg-amber-500/15 px-1.5 py-0.5 font-mono text-[9px] text-amber-300">
            {remainingSec}s
          </span>
        </div>
        <div className="flex shrink-0 items-center gap-1">
          <button
            type="button"
            onClick={() => onDeny(approval.callId)}
            title="Deny (Esc)"
            className="inline-flex h-6 items-center gap-1 rounded-md border border-white/10 px-2 text-[10px] font-medium text-zinc-300 transition hover:bg-white/10 hover:text-white"
          >
            <X className="h-3 w-3" />
            Deny
          </button>
          <button
            type="button"
            onClick={() => onApprove(approval.callId)}
            title="Allow (Enter)"
            className="inline-flex h-6 items-center gap-1 rounded-md bg-white px-2 text-[10px] font-semibold text-zinc-950 transition hover:bg-zinc-200"
          >
            <Check className="h-3 w-3" />
            Allow
          </button>
        </div>
      </div>

      <div
        className={`flex items-center gap-1.5 text-[10px] ${
          vState === 'retry'
            ? 'text-amber-300'
            : vState === 'checking'
              ? 'text-cyan-300'
              : vState === 'muted'
                ? 'text-zinc-400'
                : 'text-emerald-300'
        }`}
      >
        {vState === 'checking' ? (
          <Loader2 className="h-3 w-3 shrink-0 animate-spin" />
        ) : vState === 'muted' ? (
          <MicOff className="h-3 w-3 shrink-0" />
        ) : (
          <Mic className={`h-3 w-3 shrink-0 ${vState === 'listening' ? 'animate-pulse' : ''}`} />
        )}
        <span className="truncate font-medium" title={vMsg}>
          {vMsg}
        </span>
      </div>
    </div>
  );
}
