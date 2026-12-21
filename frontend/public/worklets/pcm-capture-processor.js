/**
 * Anti-aliased 16 kHz AudioWorklet capture processor for Gemini Live 1.
 *
 * Why box-averaged decimation matters:
 *   Point-sampling 48 kHz -> 16 kHz (3:1) without low-pass filtering aliases
 *   high-frequency sibilants ("s", "ch", "t", "k") back into the voice band,
 *   causing ASR mishears like "chess.com" -> "church.com". Averaging across each
 *   decimation window acts as a zero-latency anti-aliasing filter directly on
 *   the audio render thread, producing dramatically clearer speech at 16 kHz.
 *   Chunk size is 32 ms (512 samples = 1024 bytes, ~31 WS frames/sec) for ultra-low
 *   latency with lower WebSocket framing overhead.
 */
class PcmCaptureProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super(options);
    this.targetSampleRate = 16000;
    this.chunkSamples = 512; // 32 ms at 16 kHz
    this.ratio = sampleRate / this.targetSampleRate;
    this.acc = 0;
    this.accWeight = 0;
    this.buffer = new Int16Array(this.chunkSamples);
    this.bufferIndex = 0;
    this.muted = false;
    this.sumSq = 0;
    this.rmsCount = 0;

    this.port.onmessage = (event) => {
      if (event.data && typeof event.data.muted === 'boolean') {
        this.muted = event.data.muted;
        if (this.muted) {
          this.bufferIndex = 0;
          this.acc = 0;
          this.accWeight = 0;
          this.sumSq = 0;
          this.rmsCount = 0;
        }
      }
    };
  }

  process(inputs) {
    const channel = inputs?.[0]?.[0];
    if (!channel || channel.length === 0 || this.muted) {
      return true;
    }

    const ratio = this.ratio;
    for (let i = 0; i < channel.length; i++) {
      const s = channel[i];
      const remaining = ratio - this.accWeight;
      if (remaining > 1) {
        this.acc += s;
        this.accWeight += 1;
      } else {
        // Fractional boundary: finish current output sample, carry remainder into next
        this.acc += s * remaining;
        const avg = this.acc / ratio;
        this.sumSq += avg * avg;
        this.rmsCount += 1;

        const clamped = Math.max(-1, Math.min(1, avg));
        this.buffer[this.bufferIndex++] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;

        if (this.bufferIndex >= this.chunkSamples) {
          const out = this.buffer.slice(0);
          const rms = this.rmsCount > 0 ? Math.sqrt(this.sumSq / this.rmsCount) : 0;
          this.port.postMessage({ type: 'pcm', buffer: out.buffer, rms }, [out.buffer]);
          this.bufferIndex = 0;
          this.sumSq = 0;
          this.rmsCount = 0;
        }

        const leftover = 1 - remaining;
        this.acc = s * leftover;
        this.accWeight = leftover;
      }
    }

    return true;
  }
}

registerProcessor('pcm-capture-processor', PcmCaptureProcessor);
