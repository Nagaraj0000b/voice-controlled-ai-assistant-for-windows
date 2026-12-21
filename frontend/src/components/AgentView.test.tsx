import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { AgentView } from './AgentView';

describe('AgentView component (Sol Delivery 3)', () => {
  it('renders independent Agent Browser badge, virtual cursor, and verified effect', () => {
    const html = renderToStaticMarkup(
      <AgentView
        surface={{
          runId: 'r1',
          revision: 1,
          surfaceId: 'b1',
          kind: 'browser',
          isolation: 'independent',
          epoch: 2,
          inputSpace: 'css',
          width: 1440,
          height: 900,
          paused: false,
          humanTakeover: false,
        }}
        cursor={{
          surfaceId: 'b1',
          epoch: 2,
          frameId: 'f8',
          cursorSeq: 5,
          actionId: 'a1',
          space: 'css',
          x: 720,
          y: 450,
          phase: 'pressed',
          buttons: ['left'],
          semanticLabel: null,
          updatedAtMs: Date.now(),
        }}
        previewBase64={null}
        previewFrameId="f8"
        lastEffectText="review_visible"
        onPause={() => {}}
        onResume={() => {}}
        onTakeOver={() => {}}
        onReturnControl={() => {}}
        onStop={() => {}}
      />
    );
    expect(html).toContain('Agent Browser · Independent');
    expect(html).toContain('agent-virtual-cursor');
    expect(html).toContain('Verified: review_visible');
    expect(html).toContain('Take Over');
  });

  it('renders amber Using your mouse badge for assisted host mode', () => {
    const html = renderToStaticMarkup(
      <AgentView
        surface={{
          runId: 'r2',
          revision: 1,
          surfaceId: 'h1',
          kind: 'host_assisted',
          isolation: 'assisted',
          epoch: 1,
          inputSpace: 'physical_px',
          width: 1920,
          height: 1080,
          paused: false,
          humanTakeover: false,
        }}
        cursor={null}
        previewBase64={null}
        previewFrameId={null}
        onPause={() => {}}
        onResume={() => {}}
        onTakeOver={() => {}}
        onReturnControl={() => {}}
        onStop={() => {}}
      />
    );
    expect(html).toContain('Using your mouse · Assisted');
    expect(html).toContain('border-amber-500/40');
  });
});
