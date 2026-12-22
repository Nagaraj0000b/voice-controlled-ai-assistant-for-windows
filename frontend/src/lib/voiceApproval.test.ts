import { describe, expect, it, vi } from 'vitest';
import {
  VoiceApprovalController,
  classifyTypedApprovalText,
  encodePcm16ChunksToWavBase64,
  formatSpokenApprovalPrompt,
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
    expect(classifyTypedApprovalText('okay')).toBe('approve');
    expect(classifyTypedApprovalText('sure')).toBe('approve');
    expect(classifyTypedApprovalText('fine')).toBe('approve');
    expect(classifyTypedApprovalText('sounds good')).toBe('approve');
    expect(classifyTypedApprovalText('Yes, go ahead!')).toBe('approve');
    expect(classifyTypedApprovalText('do it')).toBe('approve');
    expect(classifyTypedApprovalText('no')).toBe('deny');
    expect(classifyTypedApprovalText('no thanks')).toBe('deny');
    expect(classifyTypedApprovalText('forget it')).toBe('deny');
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

  it('uses adaptive noise-floor VAD for quiet speech and steady fan noise', async () => {
    const classify = vi.fn().mockResolvedValue({
      decision: 'approve',
      transcript: 'yes',
      confidence: 0.9,
      reason: 'explicit_approve',
    });
    const onDecision = vi.fn();

    const ctrlQuiet = new VoiceApprovalController({
      actionSummary: 'close_window: Notepad',
      classify,
      onDecision,
      startupSuppressMs: 0,
      endSilenceMs: 60,
    });

    const quietRoom = makePcmChunkBase64(512, 20);
    const softSpeech = makePcmChunkBase64(512, 400);
    for (let i = 0; i < 6; i++) ctrlQuiet.pushMicChunk(quietRoom, 0.002);
    // Quiet 128 ms speech (rms = 0.012) must open VAD and NOT be dropped by minSpeechMs!
    for (let i = 0; i < 4; i++) ctrlQuiet.pushMicChunk(softSpeech, 0.012);
    for (let i = 0; i < 3; i++) ctrlQuiet.pushMicChunk(quietRoom, 0.002);
    await new Promise((r) => setTimeout(r, 20));
    expect(classify).toHaveBeenCalledTimes(1);
    expect(onDecision).toHaveBeenCalledWith('approve', 'yes');
  });

  it('suppresses TTS speaker echo during prompt playback while allowing sustained barge-in', async () => {
    const classify = vi.fn().mockResolvedValue({
      decision: 'deny',
      transcript: 'no',
      confidence: 0.92,
      reason: 'explicit_deny',
    });
    const onBargeIn = vi.fn();
    const onDecision = vi.fn();

    const ctrl = new VoiceApprovalController({
      actionSummary: 'run_command',
      classify,
      onBargeIn,
      onDecision,
      startupSuppressMs: 0,
      endSilenceMs: 60,
      minSpeechMs: 60,
    });

    const echo = makePcmChunkBase64(512, 900);
    const loud = makePcmChunkBase64(512, 3000);
    const quiet = makePcmChunkBase64(512, 10);

    ctrl.setPromptSpeaking(true);
    for (let i = 0; i < 6; i++) ctrl.pushMicChunk(echo, 0.03);
    expect(onBargeIn).not.toHaveBeenCalled();

    // 3 consecutive loud frames (>= 0.065) break through TTS echo guard cleanly
    for (let i = 0; i < 4; i++) ctrl.pushMicChunk(loud, 0.085);
    expect(onBargeIn).toHaveBeenCalledTimes(1);
    for (let i = 0; i < 3; i++) ctrl.pushMicChunk(quiet, 0.002);
    await new Promise((r) => setTimeout(r, 20));
    expect(classify).toHaveBeenCalledTimes(1);
    expect(onDecision).toHaveBeenCalledWith('deny', 'no');
  });

  it('retries transient classifier errors and respects setPaused', async () => {
    const classify = vi
      .fn()
      .mockRejectedValueOnce(new Error('network blip 1'))
      .mockRejectedValueOnce(new Error('network blip 2'))
      .mockRejectedValueOnce(new Error('network down'));
    const onClassifierError = vi.fn();
    const onStatus = vi.fn();

    const ctrl = new VoiceApprovalController({
      actionSummary: 'close_window',
      classify,
      onDecision: vi.fn(),
      onStatus,
      onClassifierError,
      startupSuppressMs: 0,
      endSilenceMs: 60,
      minSpeechMs: 60,
      maxTransientErrors: 2,
    });

    const loud = makePcmChunkBase64(512, 2500);
    const quiet = makePcmChunkBase64(512, 10);
    const speakOnce = async () => {
      for (let i = 0; i < 4; i++) ctrl.pushMicChunk(loud, 0.08);
      for (let i = 0; i < 3; i++) ctrl.pushMicChunk(quiet, 0.002);
      await new Promise((r) => setTimeout(r, 20));
    };

    // Paused audio must be ignored completely (no classifier race with fallback)
    ctrl.setPaused(true);
    await speakOnce();
    expect(classify).not.toHaveBeenCalled();

    ctrl.setPaused(false);
    await speakOnce();
    expect(onClassifierError).not.toHaveBeenCalled();
    await speakOnce();
    expect(onClassifierError).not.toHaveBeenCalled();
    await speakOnce();
    expect(onClassifierError).toHaveBeenCalledTimes(1);
  });

  it('formats crisp spoken prompts for tools, budget, and preemption', () => {
    expect(formatSpokenApprovalPrompt('close_window', { title_or_process: 'Notepad' })).toBe(
      'Approve closing Notepad?'
    );
    expect(formatSpokenApprovalPrompt('run_command', { command: 'Get-Process' })).toBe(
      'Approve running PowerShell command? Say okay or no.'
    );
    expect(formatSpokenApprovalPrompt('budget_confirm', { pct: 50 }, 'budget')).toContain(
      '50 percent'
    );
    expect(formatSpokenApprovalPrompt('preempt_resume', {}, 'preempt')).toContain(
      'Say resume or cancel.'
    );
  });
});
