/**
 * Compact Speed, KV Cache Hit Rate, Token & Session Cost HUD (v0.7.0).
 *
 * Pricing table reflects approximate AI Studio per-1M-token rates (USD) for
 * transparent real-time session estimates (never sends network requests).
 */

import { Activity, Cpu, Zap } from 'lucide-react';
import type { SessionTelemetry } from '../types/app';

export interface TelemetryHudProps {
  telemetry: SessionTelemetry;
}

const MODEL_RATES_PER_M: Record<string, { input: number; cached: number; output: number }> = {
  'gemini-3.5-flash-lite': { input: 0.10, cached: 0.025, output: 0.40 },
  'gemini-3.8-flash': { input: 0.30, cached: 0.075, output: 1.20 },
  'gemini-4-hydrogen': { input: 0.15, cached: 0.0375, output: 0.60 },
  'gemini-4-neon': { input: 1.25, cached: 0.31, output: 5.00 },
  'gemini-live-1': { input: 0.50, cached: 0.125, output: 2.00 },
};

export function estimateTelemetryCostUsd(t: SessionTelemetry): number {
  const rate = MODEL_RATES_PER_M[t.lastModel || 'gemini-3.5-flash-lite'] ?? MODEL_RATES_PER_M['gemini-3.5-flash-lite'];
  const uncachedIn = Math.max(0, t.totalInputTokens - t.totalCachedTokens);
  const totalOut = t.totalOutputTokens + t.totalThinkingTokens;
  return (
    (uncachedIn / 1_000_000) * rate.input +
    (t.totalCachedTokens / 1_000_000) * rate.cached +
    (totalOut / 1_000_000) * rate.output
  );
}

function fmtMs(val: number | null): string {
  if (val === null || !Number.isFinite(val)) return '--';
  if (val >= 1000) return `${(val / 1000).toFixed(1)}s`;
  return `${Math.round(val)}ms`;
}

export function TelemetryHud({ telemetry }: TelemetryHudProps) {
  const cachePct =
    telemetry.totalInputTokens > 0
      ? Math.round((telemetry.totalCachedTokens / telemetry.totalInputTokens) * 100)
      : 0;
  const costUsd = estimateTelemetryCostUsd(telemetry);
  const totalTok = telemetry.totalInputTokens + telemetry.totalOutputTokens + telemetry.totalThinkingTokens;

  return (
    <div
      data-testid="telemetry-hud"
      className="mb-2 flex items-center justify-between gap-2 rounded-lg border border-white/[0.07] bg-white/[0.025] px-2.5 py-1.5 font-mono text-[10px]"
    >
      <div className="flex min-w-0 items-center gap-2 text-zinc-400">
        <span className="inline-flex items-center gap-1 text-zinc-300" title="Last turn latency breakdown (capture / AI / inject)">
          <Zap className="h-3 w-3 text-amber-400" />
          <span className="tabular truncate">
            {fmtMs(telemetry.lastCaptureMs)} · {fmtMs(telemetry.lastInferenceMs)} · {fmtMs(telemetry.lastInjectMs)}
          </span>
        </span>
        {telemetry.lastThinkingLevel && (
          <span
            className={`rounded px-1 py-0.2 text-[9px] uppercase ${
              telemetry.lastThinkingLevel === 'low' || telemetry.lastThinkingLevel === 'minimal'
                ? 'bg-emerald-500/15 text-emerald-300'
                : 'bg-amber-500/15 text-amber-300'
            }`}
            title="Adaptive thinking level"
          >
            {telemetry.lastThinkingLevel}
          </span>
        )}
      </div>

      <div className="flex shrink-0 items-center gap-2 text-zinc-400">
        <span
          className={`inline-flex items-center gap-0.5 tabular ${
            cachePct >= 50 ? 'text-emerald-400' : 'text-zinc-400'
          }`}
          title="KV prompt cache hit rate"
        >
          <Cpu className="h-2.5 w-2.5" />
          {cachePct}%
        </span>
        <span className="inline-flex items-center gap-0.5 tabular text-zinc-300" title={`Total tokens: ${totalTok}`}>
          <Activity className="h-2.5 w-2.5 text-cyan-400" />
          ${costUsd < 0.0001 && totalTok === 0 ? '0.0000' : costUsd.toFixed(4)}
        </span>
      </div>
    </div>
  );
}
