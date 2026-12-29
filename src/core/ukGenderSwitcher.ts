// In-browser real-time F0 pitch gender detector for automatic Ostap/Polina switching.
// Runs purely on the user's <video> element via Web Audio API (no YouTube server requests).

export type DetectedVoice = "ostap" | "polina";

type SwitcherState = {
  video: HTMLVideoElement;
  audioCtx: AudioContext;
  source: MediaElementAudioSourceNode;
  analyser: AnalyserNode;
  timer: ReturnType<typeof setInterval> | null;
  samples: number[];
  currentVoice: DetectedVoice;
  lastSwitchAt: number;
  confirmCount: number;
  pendingVoice: DetectedVoice | null;
  onVoiceChange: (voice: DetectedVoice) => void;
};

let activeState: SwitcherState | null = null;
const createdSources = new WeakMap<HTMLVideoElement, { ctx: AudioContext; source: MediaElementAudioSourceNode }>();

function detectPitchHz(buffer: Float32Array, sampleRate: number, gainComp: number): number | null {
  let rms = 0;
  for (let i = 0; i < buffer.length; i++) {
    const v = buffer[i] * gainComp;
    rms += v * v;
  }
  rms = Math.sqrt(rms / buffer.length);
  if (rms < 0.015) return null;

  const size = buffer.length;
  const minLag = Math.floor(sampleRate / 300);
  const maxLag = Math.min(size - 1, Math.floor(sampleRate / 75));

  let bestLag = -1;
  let bestCorr = 0;
  for (let lag = minLag; lag <= maxLag; lag++) {
    let corr = 0;
    let normA = 0;
    let normB = 0;
    for (let i = 0; i < size - lag; i += 2) {
      const a = buffer[i];
      const b = buffer[i + lag];
      corr += a * b;
      normA += a * a;
      normB += b * b;
    }
    const denom = Math.sqrt(normA * normB);
    if (denom > 0) {
      const val = corr / denom;
      if (val > bestCorr) {
        bestCorr = val;
        bestLag = lag;
      }
    }
  }

  if (bestCorr < 0.58 || bestLag <= 0) return null;
  return sampleRate / bestLag;
}

function median(values: number[]): number {
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

export function stopGenderSwitcher(): void {
  if (!activeState) return;
  if (activeState.timer) {
    clearInterval(activeState.timer);
    activeState.timer = null;
  }
  activeState = null;
}

export function startGenderSwitcher(
  video: HTMLVideoElement | undefined,
  onVoiceChange: (voice: DetectedVoice) => void,
): void {
  if (!video) return;
  stopGenderSwitcher();

  try {
    const AudioCtx = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
    if (!AudioCtx) return;

    let reused = createdSources.get(video);
    if (!reused) {
      const ctx = new AudioCtx();
      const source = ctx.createMediaElementSource(video);
      source.connect(ctx.destination);
      reused = { ctx, source };
      createdSources.set(video, reused);
    }

    if (reused.ctx.state === "suspended") {
      reused.ctx.resume().catch(() => {});
    }

    const analyser = reused.ctx.createAnalyser();
    analyser.fftSize = 2048;
    reused.source.connect(analyser);

    const state: SwitcherState = {
      video,
      audioCtx: reused.ctx,
      source: reused.source,
      analyser,
      timer: null,
      samples: [],
      currentVoice: "ostap",
      lastSwitchAt: 0,
      confirmCount: 0,
      pendingVoice: null,
      onVoiceChange,
    };

    const buf = new Float32Array(analyser.fftSize);
    state.timer = setInterval(() => {
      if (!activeState || state.video.paused || state.video.ended) return;
      if (state.video.volume < 0.03) return;

      analyser.getFloatTimeDomainData(buf);
      const gainComp = Math.min(10, 1 / Math.max(0.08, state.video.volume));
      const hz = detectPitchHz(buf, state.audioCtx.sampleRate, gainComp);
      if (!hz) return;

      state.samples.push(hz);
      if (state.samples.length > 10) state.samples.shift();
      if (state.samples.length < 4) return;

      const med = median(state.samples);
      let candidate: DetectedVoice | null = null;
      if (med < 150) candidate = "ostap";
      else if (med > 160) candidate = "polina";
      if (!candidate || candidate === state.currentVoice) {
        state.pendingVoice = null;
        state.confirmCount = 0;
        return;
      }

      if (state.pendingVoice === candidate) {
        state.confirmCount += 1;
      } else {
        state.pendingVoice = candidate;
        state.confirmCount = 1;
      }

      const now = Date.now();
      if (state.confirmCount >= 3 && now - state.lastSwitchAt > 2500) {
        state.currentVoice = candidate;
        state.lastSwitchAt = now;
        state.confirmCount = 0;
        state.pendingVoice = null;
        console.log(`[VOT-UK] Auto voice switch -> ${candidate} (${Math.round(med)} Hz)`);
        state.onVoiceChange(candidate);
      }
    }, 250);

    activeState = state;
    console.log("[VOT-UK] Auto gender switcher started");
  } catch (err) {
    console.warn("[VOT-UK] Auto gender switcher unavailable:", err);
  }
}
