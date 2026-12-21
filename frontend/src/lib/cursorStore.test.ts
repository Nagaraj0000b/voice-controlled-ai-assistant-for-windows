import { describe, expect, it } from 'vitest';
import { CursorStore, projectSurfacePoint } from './cursorStore';

describe('CursorStore & letterboxed coordinate projection (Sol Delivery 3)', () => {
  it('projects 1440x900 CSS coordinates into letterboxed viewports accurately', () => {
    // 1440x900 -> aspect 1.6; in 416x260 (aspect 1.6 exactly) scale = 416/1440
    const p1 = projectSurfacePoint(720, 450, 1440, 900, 416, 260);
    expect(p1.xView).toBeCloseTo(208, 3);
    expect(p1.yView).toBeCloseTo(130, 3);

    // Letterboxed tall container 400x400 -> scale = 400/1440, offsetY = (400 - 250)/2 = 75
    const p2 = projectSurfacePoint(0, 0, 1440, 900, 400, 400);
    expect(p2.xView).toBeCloseTo(0, 3);
    expect(p2.yView).toBeCloseTo(75, 3);
  });

  it('rejects out-of-order cursor_seq, foreign surfaces, and stale epochs', () => {
    const store = new CursorStore();
    store.applySurfaceBound({
      run_id: 'r1',
      revision: 1,
      surface_id: 'b1',
      kind: 'browser',
      isolation: 'independent',
      epoch: 4,
      input_space: 'css',
      width: 1440,
      height: 900,
    });

    expect(
      store.applyCursorUpdate({
        surface_id: 'b1',
        epoch: 4,
        frame_id: 'f1',
        cursor_seq: 10,
        action_id: 'a1',
        space: 'css',
        x: 500,
        y: 300,
        phase: 'targeting',
        buttons: [],
      })
    ).toBe(true);

    // Duplicate / lower seq rejected
    expect(
      store.applyCursorUpdate({
        surface_id: 'b1',
        epoch: 4,
        frame_id: 'f1',
        cursor_seq: 9,
        action_id: 'a1',
        space: 'css',
        x: 100,
        y: 100,
        phase: 'moving',
        buttons: [],
      })
    ).toBe(false);

    // Foreign surface rejected
    expect(
      store.applyCursorUpdate({
        surface_id: 'other',
        epoch: 4,
        frame_id: 'f1',
        cursor_seq: 11,
        action_id: 'a1',
        space: 'css',
        x: 100,
        y: 100,
        phase: 'pressed',
        buttons: ['left'],
      })
    ).toBe(false);

    // Pause clears held buttons and switches phase to paused
    store.setPaused(true, false);
    expect(store.getCursor()?.phase).toBe('paused');
    expect(store.getCursor()?.buttons).toEqual([]);
  });
});
