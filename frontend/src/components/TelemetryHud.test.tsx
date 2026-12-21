import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { TelemetryHud, estimateTelemetryCostUsd } from './TelemetryHud';

describe('TelemetryHud', () => {
  it('renders latency breakdown, cache hit %, thinking badge, and estimated cost', () => {
    const t = {
      totalInputTokens: 4000,
      totalCachedTokens: 3000,
      totalOutputTokens: 200,
      totalThinkingTokens: 50,
      lastCaptureMs: 42,
      lastInferenceMs: 1450,
      lastInjectMs: 18,
      lastModel: 'gemini-3.5-flash-lite',
      lastThinkingLevel: 'low',
      lastSource: 'computer_use',
      turns: 3,
    };

    const html = renderToStaticMarkup(<TelemetryHud telemetry={t} />);
    expect(html).toContain('telemetry-hud');
    expect(html).toContain('42ms · 1.4s · 18ms');
    expect(html).toContain('75%');
    expect(html).toContain('low');
    expect(estimateTelemetryCostUsd(t)).toBeGreaterThan(0);
  });
});
