import { describe, expect, it } from 'vitest';
import { RunStore } from './runStore';

describe('RunStore v2 canonical state & epoch isolation', () => {
  it('guards legacy ok:true, completed:false as failure/partial', () => {
    const out = RunStore.normalizeOutcome(true, { completed: false, summary: 'Stopped after 1 step' });
    expect(out.ok).toBe(false);
    expect(out.completed).toBe(false);
    expect(out.state).toBe('partial');
  });

  it('ignores duplicate/stale seq, lower revisions, and clears orphaned approvals on steer & terminal', () => {
    const store = new RunStore();
    store.bumpSessionEpoch();
    store.registerCall('q1', 'lc1');

    expect(
      store.applyAccepted({
        v: 2,
        type: 'computer_use_accepted',
        request_id: 'q1',
        run_id: 'r1',
        task_id: 't1',
        seq: 1,
        revision: 1,
        deadline_ms: 150000,
      })?.runId
    ).toBe('r1');

    // Confirm attaches to revision 1
    const cRun = store.applyConfirm({
      v: 2,
      type: 'computer_use_confirm',
      request_id: 'q1',
      run_id: 'r1',
      seq: 2,
      revision: 1,
      confirm_id: 'c1',
      action_id: 'a1',
      action: 'invite',
      target: 'Mira Test',
      effect_preview: 'Send 10m match',
      expires_in_ms: 45000,
    });
    expect(cRun?.pendingConfirm?.confirm_id).toBe('c1');

    // Duplicate seq=2 is ignored
    expect(
      store.applyProgress({
        v: 2,
        type: 'computer_use_progress',
        request_id: 'q1',
        run_id: 'r1',
        seq: 2,
        revision: 1,
        phase: 'acting',
        turn: 1,
        action_index: 1,
        max_steps: 14,
        elapsed_ms: 500,
        detail: 'stale',
      })
    ).toBeNull();

    // Steering bumps revision -> clears orphaned confirmation!
    const steered = store.applySteered({
      v: 2,
      type: 'computer_use_steered',
      run_id: 'r1',
      revision: 2,
      seq: 3,
      state: 'observing',
    });
    expect(steered?.revision).toBe(2);
    expect(steered?.pendingConfirm).toBeNull();

    // Lower revision progress is rejected
    expect(
      store.applyProgress({
        v: 2,
        type: 'computer_use_progress',
        request_id: 'q1',
        run_id: 'r1',
        seq: 4,
        revision: 1,
        phase: 'acting',
        turn: 1,
        action_index: 1,
        max_steps: 14,
        elapsed_ms: 600,
        detail: 'old rev',
      })
    ).toBeNull();

    // Terminal CAS: first applies and notifies Live; duplicate does NOT!
    const okOut = RunStore.normalizeOutcome(true, { state: 'succeeded', completed: true, summary: 'Done' });
    const t1 = store.applyTerminal('q1', okOut, 5);
    expect(t1.applied).toBe(true);
    expect(t1.shouldNotifyLive).toBe(true);

    const t2 = store.applyTerminal('q1', okOut, 6);
    expect(t2.applied).toBe(false);
    expect(t2.shouldNotifyLive).toBe(false);
  });

  it('suppresses late terminal replies after session epoch bump or Live cancellation', () => {
    const store = new RunStore();
    store.bumpSessionEpoch();
    store.registerCall('q_old', 'lc_old');
    // Reconnect advances epoch!
    store.bumpSessionEpoch();
    const res = store.applyTerminal('q_old', RunStore.normalizeOutcome(true, { state: 'succeeded', completed: true, summary: 'Late' }));
    expect(res.applied).toBe(true);
    expect(res.shouldNotifyLive).toBe(false);

    // Cancelled call never replies to Live
    store.registerCall('q_can', 'lc_can');
    store.markCancelledByLive('lc_can');
    const resCan = store.applyTerminal('q_can', RunStore.normalizeOutcome(false, { state: 'cancelled', summary: 'Cancelled' }));
    expect(resCan.shouldNotifyLive).toBe(false);
  });
});
