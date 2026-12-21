/**
 * Composited virtual pointer rendered strictly inside the Pill's Agent View (Sol Delivery 3).
 *
 * - Renders actual executed pointer coordinates in preview space (never predicted ahead).
 * - Displays "Selected by control" pill for semantic DOM actions without raw pointer travel.
 * - Hides cleanly on pause, takeover, or stale frame mismatch.
 */

import { projectSurfacePoint, type VirtualCursorState } from '../lib/cursorStore';

export interface AgentCursorProps {
  cursor: VirtualCursorState | null;
  sourceWidth: number;
  sourceHeight: number;
  viewWidth: number;
  viewHeight: number;
  currentFrameId?: string | null;
}

export function AgentCursor({
  cursor,
  sourceWidth,
  sourceHeight,
  viewWidth,
  viewHeight,
  currentFrameId,
}: AgentCursorProps) {
  if (!cursor || cursor.phase === 'hidden' || cursor.phase === 'idle') {
    return null;
  }
  const stale = Boolean(currentFrameId && cursor.frameId && currentFrameId !== cursor.frameId);
  const pt = projectSurfacePoint(cursor.x, cursor.y, sourceWidth, sourceHeight, viewWidth, viewHeight);
  const isPressed = cursor.phase === 'pressed' || cursor.phase === 'dragging';

  return (
    <div
      data-testid="agent-virtual-cursor"
      data-phase={cursor.phase}
      data-stale={stale ? 'true' : 'false'}
      style={{
        position: 'absolute',
        left: `${pt.xView}px`,
        top: `${pt.yView}px`,
        transform: 'translate(-2px, -2px)',
        pointerEvents: 'none',
        opacity: stale || cursor.phase === 'paused' ? 0.45 : 1,
        transition: 'left 40ms linear, top 40ms linear',
      }}
    >
      {cursor.semanticLabel ? (
        <div className="rounded-md border border-cyan-400/70 bg-cyan-950/85 px-1.5 py-0.5 font-mono text-[9px] text-cyan-100 shadow-lg">
          {cursor.semanticLabel}
        </div>
      ) : (
        <div className="relative flex items-center">
          {isPressed && (
            <span className="absolute -left-2 -top-2 h-5 w-5 rounded-full border-2 border-cyan-400/80 bg-cyan-400/20" />
          )}
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-label="Agent virtual cursor">
            <path
              d="M2 1.5L13 8.2L7.7 9.4L5.6 14.5L2 1.5Z"
              fill={isPressed ? '#22d3ee' : '#f4f4f5'}
              stroke="#09090b"
              strokeWidth="1.2"
              strokeLinejoin="round"
            />
          </svg>
        </div>
      )}
    </div>
  );
}
