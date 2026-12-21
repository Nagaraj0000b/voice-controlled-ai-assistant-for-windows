/**
 * Monotonic virtual cursor & surface preview store for Independent Agent View (Sol Delivery 3).
 *
 * Guarantees:
 * - Tracks `cursor_seq` monotonically per `(surface_id, epoch)` so out-of-order or stale
 *   pointer updates never jump backwards or animate after stop/takeover.
 * - Projects source CSS/physical coordinates into any letterboxed Agent View container using
 *   exact uniform scaling: `s = min(W/w, H/h)`, `x_view = (W - w*s)/2 + x*s`, `y_view = (H - h*s)/2 + y*s`.
 * - Never touches or infers host mouse coordinates.
 */

export type SurfaceKind = 'browser' | 'host_background' | 'host_assisted' | 'guest';
export type SurfaceIsolation = 'independent' | 'background' | 'assisted';
export type CursorPhase =
  | 'idle'
  | 'targeting'
  | 'moving'
  | 'pressed'
  | 'dragging'
  | 'released'
  | 'paused'
  | 'hidden';

export interface SurfaceBindingState {
  runId: string;
  revision: number;
  surfaceId: string;
  kind: SurfaceKind;
  isolation: SurfaceIsolation;
  epoch: number;
  inputSpace: 'css' | 'physical_px';
  width: number;
  height: number;
  paused: boolean;
  humanTakeover: boolean;
}

export interface VirtualCursorState {
  surfaceId: string;
  epoch: number;
  frameId: string;
  cursorSeq: number;
  actionId: string | null;
  space: 'css' | 'physical_px';
  x: number;
  y: number;
  phase: CursorPhase;
  buttons: string[];
  semanticLabel: string | null;
  updatedAtMs: number;
}

export interface ProjectedPoint {
  xView: number;
  yView: number;
  scale: number;
  offsetX: number;
  offsetY: number;
}

/**
 * Project source `(x, y)` in `w x h` input space into a `W x H` preview viewport
 * with exact aspect-preserving letterboxing.
 */
export function projectSurfacePoint(
  x: number,
  y: number,
  sourceWidth: number,
  sourceHeight: number,
  viewWidth: number,
  viewHeight: number
): ProjectedPoint {
  const sw = Math.max(1, sourceWidth);
  const sh = Math.max(1, sourceHeight);
  const vw = Math.max(1, viewWidth);
  const vh = Math.max(1, viewHeight);
  const scale = Math.min(vw / sw, vh / sh);
  const offsetX = (vw - sw * scale) / 2;
  const offsetY = (vh - sh * scale) / 2;
  return {
    xView: offsetX + x * scale,
    yView: offsetY + y * scale,
    scale,
    offsetX,
    offsetY,
  };
}

export class CursorStore {
  private surface: SurfaceBindingState | null = null;
  private cursor: VirtualCursorState | null = null;
  private previewFrameBase64: string | null = null;
  private previewFrameId: string | null = null;

  getSurface(): SurfaceBindingState | null {
    return this.surface ? { ...this.surface } : null;
  }

  getCursor(): VirtualCursorState | null {
    return this.cursor ? { ...this.cursor, buttons: [...this.cursor.buttons] } : null;
  }

  getPreviewFrame(): { base64: string | null; frameId: string | null } {
    return { base64: this.previewFrameBase64, frameId: this.previewFrameId };
  }

  applySurfaceBound(ev: {
    run_id: string;
    revision: number;
    surface_id: string;
    kind: SurfaceKind;
    isolation: SurfaceIsolation;
    epoch: number;
    input_space: 'css' | 'physical_px';
    width: number;
    height: number;
  }): SurfaceBindingState {
    this.surface = {
      runId: ev.run_id,
      revision: ev.revision,
      surfaceId: ev.surface_id,
      kind: ev.kind,
      isolation: ev.isolation,
      epoch: ev.epoch,
      inputSpace: ev.input_space,
      width: ev.width,
      height: ev.height,
      paused: false,
      humanTakeover: false,
    };
    this.cursor = null;
    return this.getSurface()!;
  }

  applyCursorUpdate(ev: {
    surface_id: string;
    epoch: number;
    frame_id: string;
    cursor_seq: number;
    action_id: string | null;
    space: 'css' | 'physical_px';
    x: number;
    y: number;
    phase: CursorPhase;
    buttons: string[];
    semantic_label?: string;
  }): boolean {
    if (this.surface && ev.surface_id !== this.surface.surfaceId) return false;
    if (this.surface && ev.epoch < this.surface.epoch) return false;
    if (this.cursor && ev.epoch === this.cursor.epoch && ev.cursor_seq <= this.cursor.cursorSeq) {
      return false;
    }
    this.cursor = {
      surfaceId: ev.surface_id,
      epoch: ev.epoch,
      frameId: ev.frame_id,
      cursorSeq: ev.cursor_seq,
      actionId: ev.action_id,
      space: ev.space,
      x: ev.x,
      y: ev.y,
      phase: ev.phase,
      buttons: [...ev.buttons],
      semanticLabel: ev.semantic_label ?? null,
      updatedAtMs: Date.now(),
    };
    return true;
  }

  applyPreviewFrame(surfaceId: string, epoch: number, frameId: string, base64: string): boolean {
    if (this.surface && (surfaceId !== this.surface.surfaceId || epoch < this.surface.epoch)) {
      return false;
    }
    this.previewFrameBase64 = base64;
    this.previewFrameId = frameId;
    return true;
  }

  setPaused(paused: boolean, humanTakeover = false): void {
    if (!this.surface) return;
    this.surface = { ...this.surface, paused, humanTakeover };
    if (paused && this.cursor) {
      this.cursor = { ...this.cursor, phase: humanTakeover ? 'hidden' : 'paused', buttons: [] };
    }
  }

  reset(): void {
    this.surface = null;
    this.cursor = null;
    this.previewFrameBase64 = null;
    this.previewFrameId = null;
  }
}
