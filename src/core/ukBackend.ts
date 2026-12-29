import {
  type VideoTranslationResponse,
  VideoTranslationStatus,
} from "@vot.js/core/types/providers/yandex";
import type { VideoData } from "../types/videoHandler";
import { GM_fetch } from "../utils/gm";

const UK_BACKEND_URL = "https://vot-uk.maksde.tech";
const blobUrlCache = new Map<string, string>();
const activePollTimers = new Map<string, ReturnType<typeof setInterval>>();

export function isYoutubeVideo(videoData: VideoData): boolean {
  const url = videoData.url || "";
  return (
    /(?:youtube\.com|youtu\.be|youtube-nocookie\.com)/i.test(url) ||
    /^[A-Za-z0-9_-]{11}$/.test(videoData.videoId || "")
  );
}

async function fetchAudioBlobUrl(url: string): Promise<string> {
  console.log("[VOT-UK] downloading audio via GM_fetch:", url);
  const audioRes = await GM_fetch(url, { method: "GET", timeout: 120000 });
  const audioBytes = await audioRes.arrayBuffer();
  const audioBlob = new Blob([audioBytes], { type: "audio/mpeg" });
  const blobUrl = URL.createObjectURL(audioBlob);
  console.log("[VOT-UK] audio ready:", blobUrl, `${audioBlob.size} bytes`);
  return blobUrl;
}

export type UkVoiceMode = "auto" | "ostap" | "polina";

function pollFullAudioInBackground(
  videoId: string,
  voice: UkVoiceMode,
  onFullReady?: (fullBlobUrl: string) => void,
): void {
  const key = `${videoId}:${voice}`;
  if (activePollTimers.has(key)) return;

  const statusUrl =
    `${UK_BACKEND_URL}/status` +
    `?videoId=${encodeURIComponent(videoId)}` +
    `&voice=${encodeURIComponent(voice)}`;

  let attempts = 0;
  const maxAttempts = 60; // up to ~8 minutes
  const timer = setInterval(async () => {
    attempts += 1;
    if (attempts > maxAttempts) {
      clearInterval(timer);
      activePollTimers.delete(key);
      return;
    }

    try {
      const res = await GM_fetch(statusUrl, { method: "GET", timeout: 15000 });
      const data = (await res.json()) as { ready?: boolean; url?: string };
      if (data?.ready && data.url) {
        clearInterval(timer);
        activePollTimers.delete(key);
        const fullBlobUrl = await fetchAudioBlobUrl(data.url);
        blobUrlCache.set(`${key}:full`, fullBlobUrl);
        console.log("[VOT-UK] full audio ready, swapping seamlessly:", key);
        onFullReady?.(fullBlobUrl);
      }
    } catch (err) {
      console.warn("[VOT-UK] status poll error:", err);
    }
  }, 8000);

  activePollTimers.set(key, timer);
}

export async function requestUkTranslation(
  videoData: VideoData,
  voice: UkVoiceMode = "auto",
  fromLang?: string,
  onFullReady?: (fullBlobUrl: string) => void,
): Promise<VideoTranslationResponse> {
  const target = videoData.videoId || videoData.url;
  const baseKey = `${target}:${voice}`;
  const fullCached = blobUrlCache.get(`${baseKey}:full`);
  if (fullCached) {
    console.log("[VOT-UK] reusing cached FULL blob URL", baseKey);
    return {
      status: VideoTranslationStatus.FINISHED,
      translated: true,
      url: fullCached,
      translationId: `uk-${target}-full`,
    };
  }

  const normalizedFrom =
    fromLang && fromLang !== "auto" ? `&fromLang=${encodeURIComponent(fromLang)}` : "";
  const endpoint =
    `${UK_BACKEND_URL}/translate` +
    `?videoId=${encodeURIComponent(target)}` +
    `&voice=${encodeURIComponent(voice)}` +
    normalizedFrom +
    `&preview=120`;

  console.log("[VOT-UK] requesting translation (fast preview):", endpoint);
  const res = await GM_fetch(endpoint, { method: "GET", timeout: 120000 });
  const data = (await res.json()) as {
    translated?: boolean;
    url?: string;
    translationId?: string;
    fullReady?: boolean;
    message?: string;
  };

  if (!data?.translated || !data.url) {
    console.warn("[VOT-UK] backend returned failure:", data);
    return {
      status: VideoTranslationStatus.FAILED,
      translated: false,
      message: data?.message || "Ukrainian backend failed",
    };
  }

  const blobUrl = await fetchAudioBlobUrl(data.url);
  if (data.fullReady) {
    blobUrlCache.set(`${baseKey}:full`, blobUrl);
  } else {
    pollFullAudioInBackground(target, voice, onFullReady);
  }

  return {
    status: VideoTranslationStatus.FINISHED,
    translated: true,
    url: blobUrl,
    translationId: data.translationId || `uk-${target}`,
  };
}
