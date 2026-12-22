import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { PillBar, type PillBarProps } from './PillBar';

function makeProps(overrides: Partial<PillBarProps> = {}): PillBarProps {
  return {
    connectionState: 'idle',
    interactionStatus: 'IDLE',
    activeToolVerb: null,
    computerUseActive: false,
    preemptState: { preempted: false, trigger: null, requiresExplicitResume: false },
    bridgeConnected: true,
    hasApiKey: true,
    micMuted: false,
    triggerMode: 'vad',
    pttActive: false,
    isSpeakingRef: { current: false },
    micRmsRef: { current: 0 },
    speakerRmsRef: { current: 0 },
    ttfaMs: null,
    lastToolMs: null,
    screenStreamActive: false,
    expanded: false,
    emergencyStopped: false,
    onStartStop: vi.fn(),
    onToggleMute: vi.fn(),
    onPttDown: vi.fn(),
    onPttUp: vi.fn(),
    onToggleVision: vi.fn(),
    onToggleExpand: vi.fn(),
    onOpenSetup: vi.fn(),
    onCancelComputerUse: vi.fn(),
    onResumePreempt: vi.fn(),
    onRearmEmergencyStop: vi.fn(),
    ...overrides,
  };
}

describe('PillBar (v1.4.0 PTT button & comfortable drag affordances)', () => {
  it('keeps desktop pill navigation separate from the dashboard', () => {
    const html = renderToStaticMarkup(<PillBar {...makeProps({ compactOnly: true, hasApiKey: false, onOpenDashboard: vi.fn() })} />);
    expect(html).toContain('Set up via tray');
    expect(html).toContain('Drag to move Pill');
    expect(html).not.toContain('Click to expand');
    expect(html).not.toContain('title="Expand (Ctrl+Shift+L)"');
    expect(html).toContain('aria-label="Open dashboard"');
    expect(html).toContain('Configure API key in dashboard from the tray');
  });

  it('renders drag handle and always-visible Mic button even when idle', () => {
    const html = renderToStaticMarkup(<PillBar {...makeProps({ connectionState: 'idle' })} />);
    expect(html).toContain('aria-label="Drag handle"');
    expect(html).toContain('aria-label="Microphone toggle"');
    expect(html).toContain('Right Alt + ,');
    expect(html).toContain('Right Alt + .');
  });

  it('shows active emerald PTT glow and Listening · PTT status when holding PTT', () => {
    const html = renderToStaticMarkup(
      <PillBar
        {...makeProps({
          connectionState: 'live',
          triggerMode: 'ptt',
          pttActive: true,
          micMuted: false,
        })}
      />
    );
    expect(html).toContain('Listening · PTT');
    expect(html).toContain('aria-label="Push to talk"');
    expect(html).toContain('ring-emerald-400/75');
    expect(html).toContain('bg-emerald-500');
  });

  it('hints Hold RAlt+, when live and muted in PTT mode', () => {
    const html = renderToStaticMarkup(
      <PillBar
        {...makeProps({
          connectionState: 'live',
          triggerMode: 'ptt',
          pttActive: false,
          micMuted: true,
        })}
      />
    );
    expect(html).toContain('Hold RAlt+,');
  });
});
