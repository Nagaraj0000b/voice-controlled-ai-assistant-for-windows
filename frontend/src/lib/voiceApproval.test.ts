import { describe, expect, it, vi } from 'vitest';
import {
  VoiceApprovalController,
  classifyTypedApprovalText,
  encodePcm16ChunksToWavBase64,
} from './voiceApproval';

function makePcmChunkBase64(samples = 512, value = 1000): string {
  const buf = new ArrayBuffer(samples * 2);
  const view = new DataView(buf);
  for (let i = 0; i < samples; i++) {
    view.setInt16(i * 2, value, true);
  }
  const bytes = new Uint8Array(buf);
  let bin = '';
  for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
  return btoa(bin);
}

describe('voiceApproval', () => {
  it('encodes PCM16 chunks into a valid 44-byte RIFF/WAVE header', () => {
    const chunk = new Uint8Array(1024);
    const b64 = encodePcm16ChunksToWavBase64([chunk], 16000);
    const bin = atob(b64);
    expect(bin.slice(0, 4)).toBe('RIFF');
    expect(bin.slice(8, 12)).toBe('WAVE');
    expect(bin.length).toBe(44 + 1024);
  });

  it('classifies typed approval text with strict fail-closed negation handling', () => {
    expect(classifyTypedApprovalText('approve')).toBe('approve');
    expect(classifyTypedApprovalText('Yes, go ahead!')).toBe('approve');
    expect(classifyTypedApprovalText('do it')).toBe('approve');
    expect(classifyTypedApprovalText('no')).toBe('deny');
    expect(classifyTypedApprovalText('cancel')).toBe('deny');
    expect(classifyTypedApprovalText("don't approve")).toBe('deny');
    expect(classifyTypedApprovalText('wait a moment')).toBeNull();
    expect(classifyTypedApprovalText('what is this?')).toBeNull();
  });

  it('retries cleanly on unclear audio and resolves on clear approve', async () => {
    const classify = vi
      .fn()
      .mockResolvedValueOnce({ decision: 'unclear', transcript: 'hmm', confidence: 0.3, reason: 'low_confidence' })
      .mockResolvedValueOnce({ decision: 'approve', transcript: 'yes go ahead', confidence: 0.94, reason: 'explicit_approve' });
    const onDecision = vi.fn();
    const onStatus = vi.fn();
    const onBargeIn = vi.fn();

    const ctrl = new VoiceApprovalController({
      actionSummary: 'close_window: Notepad',
      classify,
      onDecision,
      onStatus,
      onBargeIn,
      startupSuppressMs: 0,
      minSpeechMs: 60,
      endSilenceMs: 60,
    });

    const loud = makePcmChunkBase64(512, 2000);
    const quiet = makePcmChunkBase64(512, 10);

    // 1st utterance -> unclear (must stay alive and retry!)
    for (let i = 0; i < 4; i++) ctrl.pushMicChunk(loud, 0.08);
    for (let i = 0; i < 3; i++) ctrl.pushMicChunk(quiet, 0.002);
    await new Promise((r) => setTimeout(r, 20));
    expect(classify).toHaveBeenCalledTimes(1);
    expect(onDecision).not.toHaveBeenCalled();
    expect(onBargeIn).toHaveBeenCalledTimes(1);
    expect(onStatus).toHaveBeenCalledWith(expect.objectContaining({ state: 'retry' }));

    // 2nd utterance -> approve
    for (let i = 0; i < 4; i++) ctrl.pushMicChunk(loud, 0.08);
    for (let i = 0; i < 3; i++) ctrl.pushMicChunk(quiet, 0.002);
    await new Promise((r) => setTimeout(r, 20));
    expect(classify).toHaveBeenCalledTimes(2);
    expect(onDecision).toHaveBeenCalledWith('approve', 'yes go ahead');
  });
});
