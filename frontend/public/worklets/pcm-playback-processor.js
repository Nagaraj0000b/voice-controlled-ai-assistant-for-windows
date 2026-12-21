/**
 * AudioWorkletProcessor providing ultra-low-latency 24 kHz PCM playback with
 * an instant (<10 ms) barge-in clear command for Gemini 4 Live audio output.
 *
 * Strategy:
 *   Uses a pre-allocated circular Float32 ring buffer (8 seconds capacity at
 *   24 kHz = 192,000 samples) to eliminate heap allocations during playback and
 *   keep jitter buffer delay minimal (~20 ms pre-roll). Tracks ring depth,
 *   underruns, overruns, and clean end-of-turn tail drain.
 */
class PcmPlaybackProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.capacity = 24000 * 8; // 8 seconds ring buffer at 24 kHz
    this.ring = new Float32Array(this.capacity);
    this.readPtr = 0;
    this.writePtr = 0;
    this.available = 0;
    this.preRollSamples = 480; // 20 ms pre-roll to prevent underrun clicks
    this.playing = false;
    this.meterCounter = 0;
    this.meterSumSq = 0;
    this.overruns = 0;
    this.underruns = 0;

    this.port.onmessage = (event) => {
      const msg = event.data;
      if (!msg) return;

      if (msg.type === 'clear') {
        this.readPtr = 0;
        this.writePtr = 0;
        this.available = 0;
        this.playing = false;
        this.port.postMessage({ type: 'rms', rms: 0, speaking: false });
        return;
      }

      if (msg.type === 'pcm' && msg.buffer) {
        const int16 = new Int16Array(msg.buffer);
        for (let i = 0; i < int16.length; i++) {
          if (this.available >= this.capacity) {
            // Drop oldest sample if overrun occurs and count telemetry
            this.readPtr = (this.readPtr + 1) % this.capacity;
            this.available--;
            this.overruns++;
          }
          this.ring[this.writePtr] = int16[i] / 32768.0;
          this.writePtr = (this.writePtr + 1) % this.capacity;
          this.available++;
        }
        if (!this.playing && this.available >= this.preRollSamples) {
          this.playing = true;
        }
      }
    };
  }

  /**
   * Drain queued 24 kHz audio into output speakers and emit RMS telemetry.
   *
   * @param {Float32Array[][]} _inputs - Unused inputs.
   * @param {Float32Array[][]} outputs - Audio output channels.
   * @returns {boolean} True to keep processor alive.
   */
  process(_inputs, outputs) {
    const outChannel = outputs?.[0]?.[0];
    if (!outChannel) return true;

    const len = outChannel.length;
    if (!this.playing || this.available === 0) {
      outChannel.fill(0);
      if (this.playing && this.available === 0) {
        this.playing = false;
        this.port.postMessage({ type: 'rms', rms: 0, speaking: false });
      }
      return true;
    }

    for (let i = 0; i < len; i++) {
      if (this.available > 0) {
        const sample = this.ring[this.readPtr];
        this.readPtr = (this.readPtr + 1) % this.capacity;
        this.available--;
        outChannel[i] = sample;
        this.meterSumSq += sample * sample;
      } else {
        outChannel[i] = 0;
        this.underruns++;
      }
      this.meterCounter++;
    }

    if (this.meterCounter >= 1024) {
      const rms = Math.sqrt(this.meterSumSq / this.meterCounter);
      this.port.postMessage({
        type: 'rms',
        rms,
        speaking: this.available > 0,
        ringDepthSamples: this.available,
        overruns: this.overruns,
        underruns: this.underruns,
      });
      this.meterCounter = 0;
      this.meterSumSq = 0;
    }

    return true;
  }
}

registerProcessor('pcm-playback-processor', PcmPlaybackProcessor);
