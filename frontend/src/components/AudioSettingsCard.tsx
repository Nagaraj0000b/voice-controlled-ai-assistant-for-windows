/**
 * Compact Setup card for selecting separate microphone & speaker devices,
 * toggling table-fan filtering / WebRTC DSP, and managing Windows Communications ducking.
 */

import { Headphones, Mic, RefreshCw, Volume2 } from 'lucide-react';
import type { AudioDeviceOption, AudioPreferences } from '../lib/audioConfig';
import type { AudioDuckingState } from '../types/electron';

export interface AudioSettingsCardProps {
  audioPrefs: AudioPreferences;
  onUpdateAudioPrefs: (patch: Partial<AudioPreferences>) => void;
  audioInputs: AudioDeviceOption[];
  audioOutputs: AudioDeviceOption[];
  audioLabelsUnlocked: boolean;
  onRefreshAudioDevices: (probeLabels?: boolean) => void;
  audioDucking: AudioDuckingState | null;
  onFixDucking?: () => void;
  onOpenSoundSettings?: () => void;
}

/**
 * Render the Audio & Headset configuration card inside the Setup tab.
 *
 * @param props - Current device lists, preferences, ducking status, and callbacks.
 */
export function AudioSettingsCard(props: AudioSettingsCardProps) {
  const { audioPrefs, audioInputs, audioOutputs, audioDucking } = props;
  const selectedInput = audioInputs.find((d) => d.deviceId === audioPrefs.inputDeviceId);
  const sinkIdSupported =
    typeof AudioContext !== 'undefined' && typeof (AudioContext.prototype as { setSinkId?: unknown }).setSinkId === 'function';
  const duckingNeedsFix = Boolean(audioDucking && audioDucking.supported && audioDucking.value !== 3);

  return (
    <div className="space-y-2 rounded-lg border border-white/[0.08] bg-white/[0.02] p-2.5 text-[10px]">
      <div className="flex items-center justify-between gap-2">
        <span className="inline-flex items-center gap-1 font-medium uppercase tracking-wider text-cyan-300">
          <Headphones className="h-3 w-3" />
          Audio &amp; Headset
        </span>
        <button
          type="button"
          onClick={() => props.onRefreshAudioDevices(!props.audioLabelsUnlocked)}
          className="inline-flex items-center gap-1 rounded border border-white/10 px-1.5 py-0.5 text-[9px] text-zinc-300 hover:bg-white/10"
          title={
            props.audioLabelsUnlocked
              ? 'Refresh connected microphones and speakers'
              : 'Show full microphone and speaker names'
          }
        >
          <RefreshCw className="h-2.5 w-2.5" />
          {props.audioLabelsUnlocked ? 'Refresh' : 'Show names'}
        </button>
      </div>

      <div className="grid grid-cols-2 gap-2">
        <div className="space-y-1">
          <label
            htmlFor="audio-input-select"
            className="inline-flex items-center gap-1 text-[9px] uppercase tracking-wider text-zinc-500"
          >
            <Mic className="h-2.5 w-2.5" />
            Microphone
          </label>
          <select
            id="audio-input-select"
            value={audioPrefs.inputDeviceId}
            onChange={(e) => props.onUpdateAudioPrefs({ inputDeviceId: e.target.value })}
            className="w-full rounded-lg border border-white/10 bg-zinc-900 px-2 py-1.5 text-[10px] text-zinc-200 outline-none"
          >
            <option value="">System Default</option>
            {audioInputs.map((dev) => (
              <option key={dev.deviceId} value={dev.deviceId}>
                {dev.isBluetoothHandsFree ? `${dev.label} (BT)` : dev.label}
              </option>
            ))}
          </select>
        </div>

        <div className="space-y-1">
          <label
            htmlFor="audio-output-select"
            className="inline-flex items-center gap-1 text-[9px] uppercase tracking-wider text-zinc-500"
          >
            <Volume2 className="h-2.5 w-2.5" />
            Speaker / Earphones
          </label>
          <select
            id="audio-output-select"
            value={audioPrefs.outputDeviceId}
            disabled={!sinkIdSupported}
            onChange={(e) => props.onUpdateAudioPrefs({ outputDeviceId: e.target.value })}
            className="w-full rounded-lg border border-white/10 bg-zinc-900 px-2 py-1.5 text-[10px] text-zinc-200 outline-none disabled:opacity-50"
            title={sinkIdSupported ? 'Choose where Gemini voice plays' : 'Speaker switching unavailable in this browser'}
          >
            <option value="">System Default</option>
            {audioOutputs.map((dev) => (
              <option key={dev.deviceId} value={dev.deviceId}>
                {dev.label}
              </option>
            ))}
          </select>
        </div>
      </div>

      {selectedInput?.isBluetoothHandsFree && (
        <p className="rounded border border-amber-500/25 bg-amber-950/30 px-2 py-1 text-[9px] leading-snug text-amber-200">
          Bluetooth Hands-Free mic selected — classic Bluetooth lowers music quality while the mic is open. Pick your
          laptop&apos;s built-in mic to keep earphones in clear stereo mode.
        </p>
      )}

      {!selectedInput && audioPrefs.inputDeviceId === '' && (
        <p className="text-[9px] leading-snug text-zinc-500">
          Tip: Pick your laptop&apos;s built-in mic above and keep Bluetooth earphones for listening so music stays clear.
        </p>
      )}

      <div className="grid grid-cols-2 gap-1.5 pt-0.5">
        <label className="flex cursor-pointer items-center justify-between rounded border border-white/[0.07] bg-zinc-950/50 px-2 py-1 text-zinc-300">
          <span>Table fan filter (120 Hz)</span>
          <input
            type="checkbox"
            checked={audioPrefs.fanFilterEnabled}
            onChange={(e) => props.onUpdateAudioPrefs({ fanFilterEnabled: e.target.checked })}
            className="h-3 w-3 accent-cyan-400"
          />
        </label>
        <label className="flex cursor-pointer items-center justify-between rounded border border-white/[0.07] bg-zinc-950/50 px-2 py-1 text-zinc-300">
          <span>Noise suppression</span>
          <input
            type="checkbox"
            checked={audioPrefs.noiseSuppression}
            onChange={(e) => props.onUpdateAudioPrefs({ noiseSuppression: e.target.checked })}
            className="h-3 w-3 accent-cyan-400"
          />
        </label>
        <label className="flex cursor-pointer items-center justify-between rounded border border-white/[0.07] bg-zinc-950/50 px-2 py-1 text-zinc-300">
          <span>Auto gain control</span>
          <input
            type="checkbox"
            checked={audioPrefs.autoGainControl}
            onChange={(e) => props.onUpdateAudioPrefs({ autoGainControl: e.target.checked })}
            className="h-3 w-3 accent-cyan-400"
          />
        </label>
        <label
          className="flex cursor-pointer items-center justify-between rounded border border-white/[0.07] bg-zinc-950/50 px-2 py-1 text-zinc-300"
          title="Turn off when wearing earphones to reduce processing and ducking"
        >
          <span>Echo cancellation</span>
          <input
            type="checkbox"
            checked={audioPrefs.echoCancellation}
            onChange={(e) => props.onUpdateAudioPrefs({ echoCancellation: e.target.checked })}
            className="h-3 w-3 accent-cyan-400"
          />
        </label>
      </div>

      <label className="flex cursor-pointer items-center justify-between rounded border border-white/[0.07] bg-zinc-950/50 px-2 py-1 text-zinc-300">
        <span>Release mic when muted / Push-to-Talk idle</span>
        <input
          type="checkbox"
          checked={audioPrefs.releaseMicWhenMuted}
          onChange={(e) => props.onUpdateAudioPrefs({ releaseMicWhenMuted: e.target.checked })}
          className="h-3 w-3 accent-emerald-400"
        />
      </label>

      {audioDucking?.supported && (
        <div className="flex items-center justify-between gap-2 rounded border border-white/[0.07] bg-zinc-950/60 px-2 py-1.5">
          <div className="min-w-0">
            <span className="block text-[9px] text-zinc-500">Windows call volume ducking</span>
            <span
              className={`font-mono text-[9px] font-medium ${
                duckingNeedsFix ? 'text-amber-300' : 'text-emerald-300'
              }`}
            >
              {audioDucking.label}
              {audioDucking.isDefault ? ' (Windows default)' : ''}
            </span>
          </div>
          <div className="flex shrink-0 items-center gap-1">
            {duckingNeedsFix && props.onFixDucking && (
              <button
                type="button"
                onClick={props.onFixDucking}
                className="rounded bg-amber-300 px-2 py-0.5 text-[9px] font-semibold text-zinc-950 hover:bg-amber-200"
              >
                Fix 80% drop
              </button>
            )}
            {props.onOpenSoundSettings && (
              <button
                type="button"
                onClick={props.onOpenSoundSettings}
                className="rounded border border-white/10 px-1.5 py-0.5 text-[9px] text-zinc-300 hover:bg-white/10"
              >
                Open Sound
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
