// In-browser real-time YIN CMNDF F0 pitch gender detector for automatic Ostap/Polina switching on YouTube.
// Uses a single shared AudioContext (zero context/node leaks!) and WebAudio hardware bandpass (85..900 Hz)
// + YIN first-minimum periodicity threshold to avoid 2T subharmonic octave errors and music/noise false flips.

export type DetectedVoice = "ostap" | "polina";

type AudioPipeline = {
  ctx: AudioContext;
  source: MediaElementAudioSourceNode;
  hpFilter: BiquadFilterNode;
  lpFilter: BiquadFilterNode;
  analyser: AnalyserNode;
};

type SwitcherState = {
  video: HTMLVideoElement;
  pipeline: AudioPipeline;
  timer: ReturnType<typeof setInterval> | null;
  samples: number[];
  currentVoice: DetectedVoice;
  lastSwitchAt: number;
  confirmCount: number;
  pendingVoice: DetectedVoice | null;
  onVoiceChange: (voice: DetectedVoice) => void;
};

let activeState: SwitcherState | null = null;
let fallbackAudioCtx: AudioContext | null = null;
const createdPipelines = new WeakMap<HTMLVideoElement, AudioPipeline>();
const failedVideos = new WeakSet<HTMLVideoElement>();

function getOrCreateSharedContext(preferred?: AudioContext): AudioContext | null {
  if (preferred && preferred.state !== "closed") {
    return preferred;
  }
  if (fallbackAudioCtx && fallbackAudioCtx.state !== "closed") {
    return fallbackAudioCtx;
  }
  const AudioCtx =
    window.AudioContext ||
    (window as unknown as { webkitAudioContext?: typeof AudioContext })
      .webkitAudioContext;
  if (!AudioCtx) return null;
  fallbackAudioCtx = new AudioCtx();
  return fallbackAudioCtx;
}

function detectPitchYinHz(
  buffer: Float32Array,
  sampleRate: number,
  gainComp: number,
): number | null {
  let sumSq = 0;
  for (let i = 0; i < buffer.length; i++) {
    const v = buffer[i] * gainComp;
    sumSq += v * v;
  }
  const rms = Math.sqrt(sumSq / buffer.length);
  if (rms < 0.012) return null;

  const half = buffer.length >> 1;
  const minLag = Math.max(2, Math.floor(sampleRate / 305));
  const maxLag = Math.min(half - 2, Math.floor(sampleRate / 78));
  if (minLag >= maxLag) return null;

  const diff = new Float32Array(maxLag + 2);
  const cmndf = new Float32Array(maxLag + 2);
  cmndf[0] = 1;

  let runningSum = 0;
  for (let tau = 1; tau <= maxLag + 1; tau++) {
    let sum = 0;
    for (let i = 0; i < half; i += 2) {
      const delta = buffer[i] - buffer[i + tau];
      sum += delta * delta;
    }
    diff[tau] = sum;
    runningSum += sum;
    cmndf[tau] = runningSum > 1e-12 ? (sum * tau) / runningSum : 1;
  }

  // YIN first-minimum search below strict periodicity threshold (0.16):
  // stops at fundamental period T (e.g. 220 Hz female) and never falls through to 2T (110 Hz male)!
  let chosenTau = -1;
  for (let tau = minLag; tau <= maxLag; tau++) {
    if (cmndf[tau] < 0.16) {
      while (tau + 1 <= maxLag && cmndf[tau + 1] <= cmndf[tau]) {
        tau++;
      }
      chosenTau = tau;
      break;
    }
  }

  if (chosenTau < 0) return null;

  let refinedTau = chosenTau;
  if (chosenTau > 1 && chosenTau <= maxLag) {
    const y0 = cmndf[chosenTau - 1];
    const y1 = cmndf[chosenTau];
    const y2 = cmndf[chosenTau + 1];
    const denom = 2 * (2 * y1 - y2 - y0);
    if (Math.abs(denom) > 1e-9) {
      refinedTau = chosenTau + (y0 - y2) / denom;
    }
  }

  const hz = sampleRate / Math.max(1, refinedTau);
  return hz >= 78 && hz <= 305 ? hz : null;
}

function median(values: number[]): number {
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2
    ? sorted[mid]
    : (sorted[mid - 1] + sorted[mid]) / 2;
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
  sharedAudioCtx?: AudioContext,
): void {
  if (!video || failedVideos.has(video)) return;
  stopGenderSwitcher();

  try {
    let pipeline = createdPipelines.get(video);
    if (!pipeline || pipeline.ctx.state === "closed") {
      const ctx = getOrCreateSharedContext(sharedAudioCtx);
      if (!ctx) return;

      const source = ctx.createMediaElementSource(video);
      // Keep main video audio untouched at full bandwidth
      source.connect(ctx.destination);

      // Side-chain hardware bandpass (85..900 Hz) into a single reusable AnalyserNode
      const hpFilter = ctx.createBiquadFilter();
      hpFilter.type = "highpass";
      hpFilter.frequency.value = 85;

      const lpFilter = ctx.createBiquadFilter();
      lpFilter.type = "lowpass";
      lpFilter.frequency.value = 900;

      const analyser = ctx.createAnalyser();
      analyser.fftSize = 2048;

      source.connect(hpFilter);
      hpFilter.connect(lpFilter);
      lpFilter.connect(analyser);

      pipeline = { ctx, source, hpFilter, lpFilter, analyser };
      createdPipelines.set(video, pipeline);
    }

    if (pipeline.ctx.state === "suspended") {
      pipeline.ctx.resume().catch(() => {});
    }

    const state: SwitcherState = {
      video,
      pipeline,
      timer: null,
      samples: [],
      currentVoice: "ostap",
      lastSwitchAt: 0,
      confirmCount: 0,
      pendingVoice: null,
      onVoiceChange,
    };

    const buf = new Float32Array(pipeline.analyser.fftSize);
    state.timer = setInterval(() => {
      if (!activeState || state.video.paused || state.video.ended) return;
      if (state.video.muted || state.video.volume < 0.02) return;

      state.pipeline.analyser.getFloatTimeDomainData(buf);
      const gainComp = Math.min(10, 1 / Math.max(0.08, state.video.volume));
      const hz = detectPitchYinHz(
        buf,
        state.pipeline.ctx.sampleRate,
        gainComp,
      );
      if (!hz) return;

      state.samples.push(hz);
      if (state.samples.length > 12) state.samples.shift();
      if (state.samples.length < 5) return;

      const med = median(state.samples);
      let candidate: DetectedVoice | null = null;
      if (med < 154) candidate = "ostap";
      else if (med > 172) candidate = "polina";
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
      if (state.confirmCount >= 5 && now - state.lastSwitchAt > 5000) {
        state.currentVoice = candidate;
        state.lastSwitchAt = now;
        state.confirmCount = 0;
        state.pendingVoice = null;
        console.log(
          `[VOT-UK] Auto voice switch -> ${candidate} (${Math.round(med)} Hz)`,
        );
        state.onVoiceChange(candidate);
      }
    }, 300);

    activeState = state;
    console.log("[VOT-UK] Auto YIN gender switcher started");
  } catch (err) {
    failedVideos.add(video);
    console.warn("[VOT-UK] Auto gender switcher unavailable:", err);
  }
}
