// Turns mic audio into 20 ms frames of 16 kHz mono PCM16 for the bridge.
// Decimates from the context rate with a box filter: crude, but enough for speech.
class MicCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.step = sampleRate / 16000;
    this.phase = 0;
    this.sum = 0;
    this.count = 0;
    this.frame = new Int16Array(320);
    this.filled = 0;
    this.muted = false;
    this.port.onmessage = (event) => { this.muted = !!event.data.muted; };
  }
  process(inputs) {
    const input = inputs[0] && inputs[0][0];
    if (!input) return true;
    for (let i = 0; i < input.length; i++) {
      this.sum += input[i];
      this.count += 1;
      this.phase += 1;
      if (this.phase >= this.step) {
        this.phase -= this.step;
        const value = this.muted ? 0 : this.sum / this.count;
        this.sum = 0;
        this.count = 0;
        this.frame[this.filled++] = Math.max(-1, Math.min(1, value)) * 0x7fff;
        if (this.filled === this.frame.length) {
          this.port.postMessage(this.frame.buffer.slice(0));
          this.filled = 0;
        }
      }
    }
    return true;
  }
}
registerProcessor("mic-capture", MicCapture);
