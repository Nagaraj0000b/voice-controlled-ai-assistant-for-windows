/**
 * Audio device & signal-processing preferences (machine-local hardware settings).
 *
 * Persisted in `localStorage` with strict Zod validation because browser `deviceId`
 * values are scoped to the local Windows audio stack and should not pollute
 * server-synced user preferences.
 */

import { z } from 'zod';

/** Storage key for machine-local microphone/speaker & fan-filter settings. */
export const STORAGE_KEY_AUDIO_PREFS = 'gemini_live_win_audio_prefs_v1';

/** Validated schema for persisted audio preferences. */
export const AudioPreferencesSchema = z.object({
  inputDeviceId: z.string().max(512).default(''),
  outputDeviceId: z.string().max(512).default(''),
  echoCancellation: z.boolean().default(true),
  noiseSuppression: z.boolean().default(true),
  autoGainControl: z.boolean().default(true),
  fanFilterEnabled: z.boolean().default(true),
  releaseMicWhenMuted: z.boolean().default(false),
});

/** Persisted microphone, speaker, and signal-processing configuration. */
export type AudioPreferences = z.infer<typeof AudioPreferencesSchema>;

/** Safe default audio preferences (fan filter ON for steady room/fan noise). */
export const DEFAULT_AUDIO_PREFERENCES: AudioPreferences = {
  inputDeviceId: '',
  outputDeviceId: '',
  echoCancellation: true,
  noiseSuppression: true,
  autoGainControl: true,
  fanFilterEnabled: true,
  releaseMicWhenMuted: false,
};

/** Lightweight serializable descriptor for a selectable audio device. */
export interface AudioDeviceOption {
  deviceId: string;
  label: string;
  kind: 'audioinput' | 'audiooutput';
  isBluetoothHandsFree: boolean;
}

const BT_HANDS_FREE_RE = /\b(?:hands[-\s]?free|headset|hfp|ag\s*audio|bluetooth)\b/i;

/**
 * Heuristic check identifying Bluetooth Hands-Free (HFP/SCO) microphone or output
 * entries that force classic Bluetooth headsets out of stereo A2DP music mode.
 *
 * @param label - Human-readable device label from `MediaDeviceInfo.label`.
 * @returns `true` if the device label suggests a Bluetooth Hands-Free profile endpoint.
 */
export function isLikelyBluetoothHandsFree(label: string): boolean {
  if (!label) return false;
  return BT_HANDS_FREE_RE.test(label);
}

/**
 * Load and validate machine-local audio preferences from `localStorage`.
 * Falls back cleanly to `DEFAULT_AUDIO_PREFERENCES` on missing or corrupted data.
 *
 * @param storage - Optional Storage implementation (defaults to `window.localStorage`).
 * @returns Validated `AudioPreferences` object.
 */
export function loadAudioPreferences(storage?: Pick<Storage, 'getItem'>): AudioPreferences {
  try {
    const store = storage ?? (typeof localStorage !== 'undefined' ? localStorage : undefined);
    if (!store) return { ...DEFAULT_AUDIO_PREFERENCES };
    const raw = store.getItem(STORAGE_KEY_AUDIO_PREFS);
    if (!raw) return { ...DEFAULT_AUDIO_PREFERENCES };
    const parsed = JSON.parse(raw);
    const result = AudioPreferencesSchema.safeParse(parsed);
    if (!result.success) return { ...DEFAULT_AUDIO_PREFERENCES };
    return result.data;
  } catch {
    return { ...DEFAULT_AUDIO_PREFERENCES };
  }
}

/**
 * Validate and persist machine-local audio preferences to `localStorage`.
 *
 * @param prefs - Candidate preferences to save.
 * @param storage - Optional Storage implementation (defaults to `window.localStorage`).
 * @returns `true` if persisted cleanly, `false` if storage was unavailable or rejected.
 */
export function saveAudioPreferences(
  prefs: AudioPreferences,
  storage?: Pick<Storage, 'setItem'>
): boolean {
  try {
    const store = storage ?? (typeof localStorage !== 'undefined' ? localStorage : undefined);
    if (!store) return false;
    const validated = AudioPreferencesSchema.parse(prefs);
    store.setItem(STORAGE_KEY_AUDIO_PREFS, JSON.stringify(validated));
    return true;
  } catch {
    return false;
  }
}

/**
 * Enumerate available audio input (microphone) and output (speaker/earphones) devices.
 * De-duplicates virtual `'default'` / `'communications'` aliases when real IDs exist,
 * while keeping explicit OS labels clear for the user.
 *
 * @returns Lists of selectable input and output devices, plus whether labels are unlocked.
 */
export async function listAudioDevices(): Promise<{
  inputs: AudioDeviceOption[];
  outputs: AudioDeviceOption[];
  labelsUnlocked: boolean;
}> {
  if (typeof navigator === 'undefined' || !navigator.mediaDevices?.enumerateDevices) {
    return { inputs: [], outputs: [], labelsUnlocked: false };
  }
  try {
    const devices = await navigator.mediaDevices.enumerateDevices();
    const inputs: AudioDeviceOption[] = [];
    const outputs: AudioDeviceOption[] = [];
    let labelsUnlocked = false;
    const seenInputIds = new Set<string>();
    const seenOutputIds = new Set<string>();

    for (const d of devices) {
      if (d.kind !== 'audioinput' && d.kind !== 'audiooutput') continue;
      if (!d.deviceId || d.deviceId === 'default' || d.deviceId === 'communications') continue;
      if (d.label) labelsUnlocked = true;

      if (d.kind === 'audioinput') {
        if (seenInputIds.has(d.deviceId)) continue;
        seenInputIds.add(d.deviceId);
        const fallbackLabel = `Microphone ${inputs.length + 1}`;
        const label = d.label?.trim() || fallbackLabel;
        inputs.push({
          deviceId: d.deviceId,
          label,
          kind: 'audioinput',
          isBluetoothHandsFree: isLikelyBluetoothHandsFree(label),
        });
      } else {
        if (seenOutputIds.has(d.deviceId)) continue;
        seenOutputIds.add(d.deviceId);
        const fallbackLabel = `Speaker ${outputs.length + 1}`;
        const label = d.label?.trim() || fallbackLabel;
        outputs.push({
          deviceId: d.deviceId,
          label,
          kind: 'audiooutput',
          isBluetoothHandsFree: isLikelyBluetoothHandsFree(label),
        });
      }
    }

    return { inputs, outputs, labelsUnlocked };
  } catch {
    return { inputs: [], outputs: [], labelsUnlocked: false };
  }
}

/**
 * Briefly request microphone access solely to unlock browser `MediaDeviceInfo.label`
 * strings in Chromium, then immediately stop every track so Bluetooth headsets are
 * never held open.
 *
 * @returns `true` if permission succeeded and labels should now be populated.
 */
export async function probeAudioDeviceLabels(): Promise<boolean> {
  if (typeof navigator === 'undefined' || !navigator.mediaDevices?.getUserMedia) {
    return false;
  }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
    for (const track of stream.getTracks()) {
      track.stop();
    }
    return true;
  } catch {
    return false;
  }
}
