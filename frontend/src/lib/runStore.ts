/**
 * Canonical single-source task & Live call state store (Phase 4).
 *
 * Guarantees:
 * - Maps `(sessionEpoch, liveCallId) -> requestId -> runId`.
 * - Ignores duplicate or out-of-order `seq` and lower `revision` events.
 * - Enforces EXACTLY ONE terminal response per valid uncancelled Live call and
 *   suppresses late responses after session reconnect or provider cancellation.
 * - Automatically clears orphaned approvals on every revision bump or terminal state.
 */

import type { CanonicalRunTrace, TerminalRunState } from '../types/app';
import type {
  ComputerUseAccepted,
  ComputerUseConfirmV2,
  ComputerUseProgressV2,
  ComputerUseSteered,
  RunHeartbeat,
} from './runEvents';

export interface ActiveRunState {
  sessionEpoch: number;
  liveCallId: string | null;
  requestId: string;
  runId: string | null;
  taskId: string | null;
  revision: number;
  lastSeq: number;
  phase: string;
  detail: string;
  elapsedMs: number;
  terminal: boolean;
  liveResponded: boolean;
  cancelledByLive: boolean;
  pendingConfirm: ComputerUseConfirmV2 | null;
  outcome: CanonicalRunTrace | null;
}

export class RunStore {
  private sessionEpoch = 0;
  private runsByRequest = new Map<string, ActiveRunState>();
  private requestByRun = new Map<string, string>();
  private requestByLiveCall = new Map<string, string>();

  get currentEpoch(): number {
    return this.sessionEpoch;
  }

  /** Advance epoch on every Live session connect/reconnect so stale sessions never receive old replies. */
  bumpSessionEpoch(): number {
    this.sessionEpoch += 1;
    return this.sessionEpoch;
  }

  registerCall(requestId: string, liveCallId: string | null): ActiveRunState {
    const state: ActiveRunState = {
      sessionEpoch: this.sessionEpoch,
      liveCallId,
      requestId,
      runId: null,
      taskId: null,
      revision: 1,
      lastSeq: 0,
      phase: 'accepted',
      detail: 'Submitting…',
      elapsedMs: 0,
      terminal: false,
      liveResponded: false,
      cancelledByLive: false,
      pendingConfirm: null,
      outcome: null,
    };
    this.runsByRequest.set(requestId, state);
    if (liveCallId) {
      this.requestByLiveCall.set(`${this.sessionEpoch}:${liveCallId}`, requestId);
    }
    return state;
  }

  getByRequest(requestId: string): ActiveRunState | undefined {
    return this.runsByRequest.get(requestId);
  }

  getByRun(runId: string): ActiveRunState | undefined {
    const reqId = this.requestByRun.get(runId);
    return reqId ? this.runsByRequest.get(reqId) : undefined;
  }

  applyAccepted(ev: ComputerUseAccepted): ActiveRunState | null {
    const run = this.runsByRequest.get(ev.request_id);
    if (!run || run.terminal) return null;
    if (ev.seq <= run.lastSeq || ev.revision < run.revision) return null;
    run.runId = ev.run_id;
    run.taskId = ev.task_id;
    run.revision = ev.revision;
    run.lastSeq = ev.seq;
    run.phase = 'accepted';
    this.requestByRun.set(ev.run_id, ev.request_id);
    return run;
  }

  applyProgress(ev: ComputerUseProgressV2): ActiveRunState | null {
    const run = this.runsByRequest.get(ev.request_id) ?? this.getByRun(ev.run_id);
    if (!run || run.terminal) return null;
    if (ev.revision < run.revision || ev.seq <= run.lastSeq) return null;
    run.runId = ev.run_id;
    run.revision = ev.revision;
    run.lastSeq = ev.seq;
    run.phase = ev.phase;
    run.detail = ev.detail;
    run.elapsedMs = ev.elapsed_ms;
    return run;
  }

  applyHeartbeat(ev: RunHeartbeat): ActiveRunState | null {
    const run = this.getByRun(ev.run_id);
    if (!run || run.terminal) return null;
    if (ev.revision < run.revision || ev.seq <= run.lastSeq) return null;
    run.lastSeq = ev.seq;
    run.elapsedMs = ev.elapsed_ms;
    return run;
  }

  applyConfirm(ev: ComputerUseConfirmV2): ActiveRunState | null {
    const run = this.runsByRequest.get(ev.request_id) ?? this.getByRun(ev.run_id);
    if (!run || run.terminal) return null;
    if (ev.revision < run.revision || ev.seq <= run.lastSeq) return null;
    run.lastSeq = ev.seq;
    run.revision = ev.revision;
    run.phase = 'awaiting_approval';
    run.pendingConfirm = ev;
    return run;
  }

  applySteered(ev: ComputerUseSteered): ActiveRunState | null {
    const run = this.getByRun(ev.run_id);
    if (!run || run.terminal) return null;
    if (ev.revision <= run.revision || ev.seq <= run.lastSeq) return null;
    run.revision = ev.revision;
    run.lastSeq = ev.seq;
    run.phase = ev.state;
    // Clear any orphaned confirmation tied to the superseded revision!
    run.pendingConfirm = null;
    return run;
  }

  markCancelledByLive(liveCallId: string): ActiveRunState | null {
    const reqId = this.requestByLiveCall.get(`${this.sessionEpoch}:${liveCallId}`);
    if (!reqId) return null;
    const run = this.runsByRequest.get(reqId);
    if (!run) return null;
    run.cancelledByLive = true;
    run.pendingConfirm = null;
    return run;
  }

  /**
   * Apply the single terminal result via compare-and-set semantics.
   * Returns `{ applied, shouldNotifyLive }` so duplicate terminals or stale epochs
   * NEVER emit duplicate or wrong-session Live tool responses!
   */
  applyTerminal(
    requestId: string,
    outcome: CanonicalRunTrace,
    seq = 0
  ): { applied: boolean; shouldNotifyLive: boolean; run: ActiveRunState | null } {
    const run = this.runsByRequest.get(requestId);
    if (!run) {
      return { applied: false, shouldNotifyLive: false, run: null };
    }
    if (run.terminal) {
      return { applied: false, shouldNotifyLive: false, run };
    }
    run.terminal = true;
    run.lastSeq = Math.max(run.lastSeq, seq);
    run.phase = outcome.state;
    run.detail = outcome.summary;
    run.pendingConfirm = null;
    run.outcome = outcome;

    const sameEpoch = run.sessionEpoch === this.sessionEpoch;
    const canReply = Boolean(run.liveCallId) && sameEpoch && !run.cancelledByLive && !run.liveResponded;
    if (canReply) {
      run.liveResponded = true;
    }
    return { applied: true, shouldNotifyLive: canReply, run };
  }

  /** Helper mapping raw tool response payload to canonical TerminalRunState (guards legacy ok:true,completed:false). */
  static normalizeOutcome(ok: boolean, data: Record<string, unknown>, error?: string | null): CanonicalRunTrace {
    const rawState = typeof data.state === 'string' ? (data.state as TerminalRunState) : undefined;
    const legacyIncomplete = ok && data.completed === false;
    const state: TerminalRunState =
      rawState ?? (ok && data.completed !== false ? 'succeeded' : legacyIncomplete ? 'partial' : 'failed');
    const canonicalOk = state === 'succeeded' && ok && data.completed !== false;
    const summary =
      typeof data.summary === 'string' && data.summary.trim()
        ? data.summary.trim()
        : error || (canonicalOk ? 'Completed.' : `Stopped (${state}).`);
    return {
      runId: typeof data.run_id === 'string' ? data.run_id : undefined,
      state,
      ok: canonicalOk,
      completed: canonicalOk,
      stoppedReason: canonicalOk ? null : (typeof data.stopped_reason === 'string' ? data.stopped_reason : state),
      summary,
      model: typeof data.model === 'string' ? data.model : undefined,
      mode: typeof data.mode === 'string' ? data.mode : undefined,
      turns: typeof data.turns === 'number' ? data.turns : undefined,
      issuedMutations: typeof data.issued_mutations === 'number' ? data.issued_mutations : undefined,
      verifiedActions: typeof data.verified_actions === 'number' ? data.verified_actions : undefined,
      effect: (typeof data.effect === 'string' ? data.effect : 'none') as CanonicalRunTrace['effect'],
      lastVerified: typeof data.last_verified === 'string' ? data.last_verified : null,
      pendingAction: typeof data.pending_action === 'string' ? data.pending_action : null,
      diagnostic: (data.diagnostic as CanonicalRunTrace['diagnostic']) ?? null,
      phaseTimingsMs: (data.phase_timings_ms as Record<string, number>) ?? undefined,
      actions: Array.isArray(data.actions) ? (data.actions as CanonicalRunTrace['actions']) : undefined,
      loggingHealthy: typeof data.logging_healthy === 'boolean' ? data.logging_healthy : true,
    };
  }
}
