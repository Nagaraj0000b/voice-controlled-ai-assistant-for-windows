/**
 * Docked Agent View displaying the bound execution surface, live page preview,
 * composited virtual cursor, and Pause / Take Over / Return Control / Stop controls (Sol Delivery 3).
 */

import { Hand, Pause, Play, Square } from 'lucide-react';
import type { SurfaceBindingState, VirtualCursorState } from '../lib/cursorStore';
import { AgentCursor } from './AgentCursor';

export interface AgentViewProps {
  surface: SurfaceBindingState | null;
  cursor: VirtualCursorState | null;
  previewBase64: string | null;
  previewFrameId: string | null;
  lastEffectText?: string | null;
  onPause: () => void;
  onResume: () => void;
  onTakeOver: () => void;
  onReturnControl: () => void;
  onStop: () => void;
}

const PREVIEW_W = 416;
const PREVIEW_H = 260;

export function AgentView({
  surface,
  cursor,
  previewBase64,
  previewFrameId,
  lastEffectText,
  onPause,
  onResume,
  onTakeOver,
  onReturnControl,
  onStop,
}: AgentViewProps) {
  if (!surface) return null;

  const isAssisted = surface.isolation === 'assisted';
  const badgeLabel =
    surface.kind === 'browser'
      ? 'Agent Browser · Independent'
      : surface.kind === 'guest'
        ? 'Agent PC · Isolated'
        : isAssisted
          ? 'Using your mouse · Assisted'
          : 'This PC · Background';

  return (
    <div
      data-testid="agent-view"
      className={`rounded-xl border p-2 ${
        isAssisted
          ? 'border-amber-500/40 bg-amber-950/20'
          : 'border-cyan-500/30 bg-zinc-950/90'
      }`}
    >
      <div className="mb-1.5 flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5">
          <span
            className={`h-2 w-2 rounded-full ${
              isAssisted ? 'bg-amber-400' : 'bg-cyan-400'
            }`}
          />
          <span className="font-mono text-[10px] font-medium text-zinc-100">{badgeLabel}</span>
          <span className="font-mono text-[9px] text-zinc-500">
            {surface.width}×{surface.height}
          </span>
        </div>

        <div className="flex items-center gap-1">
          {surface.paused ? (
            <button
              type="button"
              onClick={surface.humanTakeover ? onReturnControl : onResume}
              className="flex items-center gap-1 rounded bg-emerald-600/80 px-1.5 py-0.5 text-[10px] text-white hover:bg-emerald-500"
            >
              <Play className="h-2.5 w-2.5" />
              {surface.humanTakeover ? 'Return' : 'Resume'}
            </button>
          ) : (
            <>
              <button
                type="button"
                onClick={onPause}
                title="Pause agent"
                className="flex items-center gap-1 rounded bg-white/10 px-1.5 py-0.5 text-[10px] text-zinc-200 hover:bg-white/20"
              >
                <Pause className="h-2.5 w-2.5" />
                Pause
              </button>
              <button
                type="button"
                onClick={onTakeOver}
                title="Take over surface"
                className="flex items-center gap-1 rounded bg-white/10 px-1.5 py-0.5 text-[10px] text-zinc-200 hover:bg-white/20"
              >
                <Hand className="h-2.5 w-2.5" />
                Take Over
              </button>
            </>
          )}
          <button
            type="button"
            onClick={onStop}
            title="Stop run"
            className="flex items-center gap-1 rounded bg-red-600/80 px-1.5 py-0.5 text-[10px] text-white hover:bg-red-500"
          >
            <Square className="h-2.5 w-2.5" />
            Stop
          </button>
        </div>
      </div>

      <div
        className="relative overflow-hidden rounded-lg border border-white/10 bg-black"
        style={{ width: `${PREVIEW_W}px`, height: `${PREVIEW_H}px` }}
      >
        {previewBase64 ? (
          <img
            src={`data:image/png;base64,${previewBase64}`}
            alt="Agent surface preview"
            className="h-full w-full object-contain"
          />
        ) : (
          <div className="flex h-full w-full items-center justify-center font-mono text-[10px] text-zinc-500">
            Waiting for surface observation…
          </div>
        )}
        <AgentCursor
          cursor={cursor}
          sourceWidth={surface.width}
          sourceHeight={surface.height}
          viewWidth={PREVIEW_W}
          viewHeight={PREVIEW_H}
          currentFrameId={previewFrameId}
        />
      </div>

      {lastEffectText && (
        <div className="mt-1.5 truncate font-mono text-[10px] text-emerald-300/90">
          Verified: {lastEffectText}
        </div>
      )}
    </div>
  );
}
