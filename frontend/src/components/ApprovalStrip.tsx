/**
 * High-stakes inline confirmation strip popped beneath the Pill when a
 * destructive Windows action or Computer Use safety gate awaits approval.
 * Supports keyboard shortcuts (Enter = Allow, Esc = Deny) and live countdown.
 */

import { Check, ShieldAlert, X } from 'lucide-react';
import { useEffect, useState } from 'react';
import type { PendingApproval } from '../types/app';

export interface ApprovalStripProps {
  approval: PendingApproval;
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

export function ApprovalStrip({ approval, onApprove, onDeny }: ApprovalStripProps) {
  const timeoutSec = approval.toolName.startsWith('computer_use:') ? 45 : 30;
  const [remainingSec, setRemainingSec] = useState<number>(timeoutSec);

  useEffect(() => {
    const update = () => {
      const elapsed = Math.floor((Date.now() - approval.createdAt) / 1000);
      setRemainingSec(Math.max(0, timeoutSec - elapsed));
    };
    update();
    const id = window.setInterval(update, 500);
    return () => window.clearInterval(id);
  }, [approval.callId, approval.createdAt, timeoutSec]);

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

  return (
    <div className="pill-surface pill-no-drag flex w-[412px] items-center justify-between gap-2.5 rounded-xl border border-amber-400/35 px-3 py-2 text-[12px]">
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
          className="inline-flex h-6 items-center gap-1 rounded-md border border-white/10 px-2 text-[11px] font-medium text-zinc-300 transition hover:bg-white/10 hover:text-white"
        >
          <X className="h-3 w-3" />
          Deny
        </button>
        <button
          type="button"
          onClick={() => onApprove(approval.callId)}
          title="Allow (Enter)"
          className="inline-flex h-6 items-center gap-1 rounded-md bg-white px-2 text-[11px] font-semibold text-zinc-950 transition hover:bg-zinc-200"
        >
          <Check className="h-3 w-3" />
          Allow
        </button>
      </div>
    </div>
  );
}
