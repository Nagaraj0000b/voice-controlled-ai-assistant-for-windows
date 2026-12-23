import { describe, expect, it } from 'vitest';
import {
  DEFAULT_AUDIO_PREFERENCES,
  STORAGE_KEY_AUDIO_PREFS,
  isLikelyBluetoothHandsFree,
  loadAudioPreferences,
  saveAudioPreferences,
} from './audioConfig';

function makeMemoryStorage() {
  const map = new Map<string, string>();
  return {
    getItem: (k: string) => map.get(k) ?? null,
    setItem: (k: string, v: string) => {
      map.set(k, v);
    },
    dump: () => map,
  };
}

describe('audioConfig helpers', () => {
  it('returns safe defaults when storage is empty or corrupted', () => {
    const store = makeMemoryStorage();
    expect(loadAudioPreferences(store)).toEqual(DEFAULT_AUDIO_PREFERENCES);

    store.setItem(STORAGE_KEY_AUDIO_PREFS, '{bad-json');
    expect(loadAudioPreferences(store)).toEqual(DEFAULT_AUDIO_PREFERENCES);

    store.setItem(STORAGE_KEY_AUDIO_PREFS, JSON.stringify({ echoCancellation: 'nope' }));
    expect(loadAudioPreferences(store)).toEqual(DEFAULT_AUDIO_PREFERENCES);
  });

  it('round-trips valid audio preferences via Zod schema', () => {
    const store = makeMemoryStorage();
    const custom = {
      ...DEFAULT_AUDIO_PREFERENCES,
      inputDeviceId: 'laptop-mic-123',
      outputDeviceId: 'bt-stereo-456',
      echoCancellation: false,
      fanFilterEnabled: true,
      releaseMicWhenMuted: true,
    };
    expect(saveAudioPreferences(custom, store)).toBe(true);
    expect(loadAudioPreferences(store)).toEqual(custom);
  });

  it('detects likely Bluetooth Hands-Free labels without flagging built-in mics', () => {
    expect(isLikelyBluetoothHandsFree('Headset (boAt Rockerz Hands-Free AG Audio)')).toBe(true);
    expect(isLikelyBluetoothHandsFree('Bluetooth Audio Input')).toBe(true);
    expect(isLikelyBluetoothHandsFree('AirPods Hands-Free')).toBe(true);
    expect(isLikelyBluetoothHandsFree('Microphone Array (Realtek(R) Audio)')).toBe(false);
    expect(isLikelyBluetoothHandsFree('Internal Microphone (Intel Smart Sound)')).toBe(false);
  });
});
