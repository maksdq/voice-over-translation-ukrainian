import {
  type VideoTranslationResponse,
  VideoTranslationStatus,
} from "@vot.js/core/types/providers/yandex";
import type { VideoData } from "../types/videoHandler";
import { GM_fetch } from "../utils/gm";

const UK_BACKEND_URL = "https://vot-uk.maksde.tech";
const blobUrlCache = new Map<string, string>();
const activePollTimers = new Map<string, ReturnType<typeof setInterval>>();

export type UkVoiceMode = "auto" | "ostap" | "polina";
export type UkTranslationResponse = VideoTranslationResponse & {
  hasServerVoices?: boolean;
};
const serverVoicesCache = new Set<string>();

type RawSegment = {
  start: number;
  end: number;
  text: string;
};

type CaptionTrack = {
  baseUrl?: string;
  languageCode?: string;
  kind?: string;
};

export function isYoutubeVideo(videoData: VideoData): boolean {
  const url = videoData.url || "";
  return (
    /(?:youtube\.com|youtu\.be|youtube-nocookie\.com)/i.test(url) ||
    /^[A-Za-z0-9_-]{11}$/.test(videoData.videoId || "")
  );
}

function extractJsonObjectAfter(text: string, marker: string): Record<string, unknown> | null {
  const idx = text.indexOf(marker);
  if (idx === -1) return null;
  const start = text.indexOf("{", idx);
  if (start === -1) return null;
  let depth = 0;
  let inStr = false;
  let esc = false;
  for (let i = start; i < text.length; i++) {
    const ch = text[i];
    if (inStr) {
      if (esc) esc = false;
      else if (ch === "\\") esc = true;
      else if (ch === '"') inStr = false;
    } else {
      if (ch === '"') inStr = true;
      else if (ch === "{") depth++;
      else if (ch === "}") {
        depth--;
        if (depth === 0) {
          try {
            return JSON.parse(text.slice(start, i + 1)) as Record<string, unknown>;
          } catch {
            return null;
          }
        }
      }
    }
  }
  return null;
}

function pickCaptionTrack(tracks: CaptionTrack[], preferredLang?: string): CaptionTrack | null {
  if (!tracks.length) return null;
  const nonAsr = tracks.filter((t) => t.kind !== "asr");
  const findBy = (list: CaptionTrack[], lang: string) =>
    list.find((t) => (t.languageCode || "").toLowerCase().startsWith(lang));

  if (preferredLang && preferredLang !== "auto") {
    const pref = preferredLang.toLowerCase().split("-")[0];
    const match = findBy(nonAsr, pref) || findBy(tracks, pref);
    if (match) return match;
  }

  return (
    findBy(nonAsr, "en") ||
    findBy(tracks, "en") ||
    findBy(nonAsr, "ru") ||
    findBy(tracks, "ru") ||
    findBy(nonAsr, "uk") ||
    findBy(tracks, "uk") ||
    nonAsr[0] ||
    tracks[0]
  );
}

function clampSegments(out: RawSegment[]): RawSegment[] {
  if (out.length <= 1) return out;
  out.sort((a, b) => a.start - b.start || a.end - b.end);
  for (let i = 0; i < out.length - 1; i++) {
    if (out[i].end > out[i + 1].start) {
      out[i].end = Math.max(out[i].start + 0.12, out[i + 1].start);
    }
  }
  return out;
}

function parseJson3(body: string): RawSegment[] {
  const data = JSON.parse(body) as {
    events?: Array<{ tStartMs?: number; dDurationMs?: number; aAppend?: number; segs?: Array<{ utf8?: string }> }>;
  };
  const out: RawSegment[] = [];
  for (const ev of data.events || []) {
    if (!ev.segs || typeof ev.tStartMs !== "number") continue;
    const text = ev.segs
      .map((s) => s.utf8 || "")
      .join("")
      .replace(/\s+/g, " ")
      .trim();
    if (!text) continue;
    const start = ev.tStartMs / 1000;
    const dur = Math.max(0.25, (ev.dDurationMs || 2000) / 1000);
    out.push({ start, end: start + dur, text });
  }
  return clampSegments(out);
}

function parseXmlCaptions(body: string): RawSegment[] {
  const doc = new DOMParser().parseFromString(body, "text/xml");
  const nodes = Array.from(doc.querySelectorAll("text"));
  const out: RawSegment[] = [];
  for (const node of nodes) {
    const text = (node.textContent || "")
      .replace(/&#39;/g, "'")
      .replace(/&quot;/g, '"')
      .replace(/&amp;/g, "&")
      .replace(/\s+/g, " ")
      .trim();
    if (!text) continue;
    const start = Number.parseFloat(node.getAttribute("start") || "0");
    const dur = Math.max(0.25, Number.parseFloat(node.getAttribute("dur") || "2"));
    out.push({ start, end: start + dur, text });
  }
  return clampSegments(out);
}

async function tryFetchCaptionUrl(url: string): Promise<RawSegment[] | null> {
  // Strip YouTube's &tlang=... parameter if user had YouTube CC auto-translate enabled so DeepL gets clean original text!
  const cleanUrl = url.includes("/api/timedtext")
    ? url.replace(/([?&])tlang=[^&]*&?/g, "$1").replace(/[?&]$/, "")
    : url;
  const candidates = cleanUrl.includes("fmt=")
    ? [cleanUrl]
    : [`${cleanUrl}${cleanUrl.includes("?") ? "&" : "?"}fmt=json3`, cleanUrl];
  for (const candidate of candidates) {
    try {
      const res = await fetch(candidate, { credentials: "include" });
      if (!res.ok) continue;
      const body = (await res.text()).trim();
      if (!body) continue;
      const segments = body.startsWith("{") ? parseJson3(body) : parseXmlCaptions(body);
      if (segments.length > 0) return segments;
    } catch {
      // try next candidate
    }
  }
  return null;
}

async function fetchYoutubeCaptionsInBrowser(
  videoData: VideoData,
  videoId: string,
  preferredLang?: string,
): Promise<{ segments: RawSegment[]; lang: string } | null> {
  try {
    // 1. try live timedtext URLs captured from YouTube player (they already contain &pot=)
    const getLiveTimedTextUrls = () => {
      const perfEntries = (performance.getEntriesByType?.("resource") || []) as Array<{ name?: string }>;
      return perfEntries
        .map((e) => e.name || "")
        .filter((u) => u.includes("/api/timedtext") && u.includes(`v=${videoId}`))
        .reverse();
    };

    let liveTimedText = getLiveTimedTextUrls();
    // if CC wasn't opened yet, briefly toggle YouTube's CC button so the player fetches a live &pot= URL
    if (liveTimedText.length === 0) {
      const ccBtn = document.querySelector<HTMLButtonElement>(".ytp-subtitles-button");
      const wasOff = ccBtn && ccBtn.getAttribute("aria-pressed") === "false";
      if (wasOff) {
        ccBtn.click();
        for (let i = 0; i < 12; i++) {
          await new Promise((r) => setTimeout(r, 250));
          liveTimedText = getLiveTimedTextUrls();
          if (liveTimedText.length > 0) break;
        }
        // restore CC button back to its original state
        if (ccBtn.getAttribute("aria-pressed") === "true") {
          ccBtn.click();
        }
      }
    }

    for (const url of liveTimedText.slice(0, 4)) {
      const segments = await tryFetchCaptionUrl(url);
      if (segments?.length) {
        const langMatch = url.match(/[?&]lang=([^&]+)/);
        const lang = (langMatch?.[1] || preferredLang || "en").split("-")[0];
        console.log("[VOT-UK] fetched captions from live timedtext:", segments.length, lang);
        return { segments, lang };
      }
    }

    // 2. try subtitles already extracted by @vot.js/ext YoutubeHelper
    const existingSubs = (videoData.subtitles || []) as Array<{
      url?: string;
      language?: string;
      isAutoGenerated?: boolean;
      translatedFromLanguage?: string;
    }>;
    const directSubs = existingSubs.filter((s) => s.url && !s.translatedFromLanguage);
    if (directSubs.length > 0) {
      const nonAsr = directSubs.filter((s) => !s.isAutoGenerated);
      const findBy = (list: typeof directSubs, lang: string) =>
        list.find((s) => (s.language || "").toLowerCase().startsWith(lang));
      const pref = preferredLang && preferredLang !== "auto" ? preferredLang.toLowerCase().split("-")[0] : "";
      const chosen =
        (pref && (findBy(nonAsr, pref) || findBy(directSubs, pref))) ||
        findBy(nonAsr, "en") ||
        findBy(directSubs, "en") ||
        findBy(nonAsr, "ru") ||
        findBy(directSubs, "ru") ||
        nonAsr[0] ||
        directSubs[0];
      if (chosen?.url) {
        const segments = await tryFetchCaptionUrl(chosen.url);
        if (segments?.length) {
          const lang = (chosen.language || "en").split("-")[0];
          console.log("[VOT-UK] fetched captions from videoData.subtitles:", segments.length, lang);
          return { segments, lang };
        }
      }
    }

    // 3. fallback: parse ytInitialPlayerResponse from watch page HTML
    const pageRes = await fetch(`https://www.youtube.com/watch?v=${encodeURIComponent(videoId)}`, {
      credentials: "include",
    });
    if (!pageRes.ok) return null;
    const html = await pageRes.text();
    const pr =
      extractJsonObjectAfter(html, "ytInitialPlayerResponse =") ||
      extractJsonObjectAfter(html, '"ytInitialPlayerResponse":');
    const captions = pr?.captions as
      | { playerCaptionsTracklistRenderer?: { captionTracks?: CaptionTrack[] } }
      | undefined;
    const tracks = captions?.playerCaptionsTracklistRenderer?.captionTracks;
    if (!Array.isArray(tracks) || tracks.length === 0) return null;

    const track = pickCaptionTrack(tracks, preferredLang);
    if (!track?.baseUrl) return null;
    const lang = (track.languageCode || "en").split("-")[0];
    const segments = await tryFetchCaptionUrl(track.baseUrl);
    if (segments?.length) {
      console.log("[VOT-UK] fetched captions from HTML playerResponse:", segments.length, lang);
      return { segments, lang };
    }
    return null;
  } catch (err) {
    console.warn("[VOT-UK] browser caption fetch failed:", err);
    return null;
  }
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

function pollFullAudioInBackground(
  videoId: string,
  voice: UkVoiceMode,
  onTracksReady?: (tracks: { ostapUrl?: string; polinaUrl?: string }) => void,
): void {
  const key = `${videoId}:${voice}`;
  if (activePollTimers.has(key)) return;

  const statusUrl =
    `${UK_BACKEND_URL}/status` +
    `?videoId=${encodeURIComponent(videoId)}` +
    `&voice=${encodeURIComponent(voice)}`;

  let attempts = 0;
  let gotOstap = false;
  let gotPolina = false;
  const maxAttempts = 90;
  const timer = setInterval(async () => {
    attempts += 1;
    if (attempts > maxAttempts) {
      clearInterval(timer);
      activePollTimers.delete(key);
      return;
    }

    try {
      const res = await GM_fetch(statusUrl, { method: "GET", timeout: 15000 });
      const data = (await res.json()) as {
        ready?: boolean;
        url?: string;
        polinaReady?: boolean;
        polinaUrl?: string;
        hasServerVoices?: boolean;
        running?: boolean;
      };

      if (data?.hasServerVoices) {
        serverVoicesCache.add(key);
      }

      const updates: { ostapUrl?: string; polinaUrl?: string } = {};
      if (!gotOstap && data?.ready && data.url) {
        gotOstap = true;
        const fullBlobUrl = await fetchAudioBlobUrl(data.url);
        blobUrlCache.set(`${key}:full`, fullBlobUrl);
        updates.ostapUrl = fullBlobUrl;
        console.log("[VOT-UK] full Ostap/auto audio ready:", key);
      }
      if (!gotPolina && !data?.hasServerVoices && data?.polinaReady && data.polinaUrl) {
        gotPolina = true;
        const polinaBlobUrl = await fetchAudioBlobUrl(data.polinaUrl);
        blobUrlCache.set(`${videoId}:polina:full`, polinaBlobUrl);
        updates.polinaUrl = polinaBlobUrl;
        console.log("[VOT-UK] full Polina audio ready for auto-gender switching:", videoId);
      }

      if (updates.ostapUrl || updates.polinaUrl) {
        onTracksReady?.(updates);
      }

      if (
        gotOstap &&
        (voice !== "auto" || gotPolina || Boolean(data?.hasServerVoices) || !data?.running)
      ) {
        clearInterval(timer);
        activePollTimers.delete(key);
      }
    } catch (err) {
      console.warn("[VOT-UK] status poll error:", err);
    }
  }, 8000);

  activePollTimers.set(key, timer);
}

async function fetchHtml5CaptionsInBrowser(
  videoEl: HTMLVideoElement | undefined,
  videoData: VideoData,
  preferredLang?: string,
): Promise<{ segments: RawSegment[]; lang: string } | null> {
  // 1. try subtitles already extracted by @vot.js/ext helpers (Vimeo, Coursera, Bilibili, etc.)
  const existingSubs = (videoData.subtitles || []) as Array<{
    url?: string;
    language?: string;
    isAutoGenerated?: boolean;
    translatedFromLanguage?: string;
  }>;
  const directSubs = existingSubs.filter((s) => s.url && !s.translatedFromLanguage);
  if (directSubs.length > 0) {
    const pref = preferredLang && preferredLang !== "auto" ? preferredLang.toLowerCase().split("-")[0] : "";
    const chosen =
      (pref && directSubs.find((s) => (s.language || "").toLowerCase().startsWith(pref))) ||
      directSubs.find((s) => (s.language || "").toLowerCase().startsWith("en")) ||
      directSubs.find((s) => (s.language || "").toLowerCase().startsWith("ru")) ||
      directSubs[0];
    if (chosen?.url) {
      const segs = await tryFetchCaptionUrl(chosen.url);
      if (segs?.length) {
        return { segments: segs, lang: (chosen.language || "en").split("-")[0] };
      }
    }
  }

  // 2. try active HTML5 textTracks on the <video> element
  if (videoEl?.textTracks?.length) {
    for (let i = 0; i < videoEl.textTracks.length; i++) {
      const track = videoEl.textTracks[i];
      if (!track || (track.kind !== "captions" && track.kind !== "subtitles")) continue;
      if (!track.cues || track.cues.length === 0) continue;
      const segs: RawSegment[] = [];
      for (let j = 0; j < track.cues.length; j++) {
        const cue = track.cues[j] as VTTCue;
        const text = (cue.text || "").replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();
        if (!text) continue;
        segs.push({ start: cue.startTime, end: Math.max(cue.startTime + 0.25, cue.endTime), text });
      }
      if (segs.length > 0) {
        return { segments: segs, lang: (track.language || preferredLang || "en").split("-")[0] };
      }
    }
  }

  return null;
}

const RESERVED_INSTA_SLUGS = new Set([
  "audio",
  "videos",
  "saved",
  "original",
  "explore",
  "direct",
  "stories",
  "accounts",
  "about",
  "reels",
  "reel",
]);

const claimedPostUrlToVideo = new Map<
  string,
  { ref: WeakRef<HTMLVideoElement>; src: string }
>();

export function isFeedViewportGatedHost(): boolean {
  return /(^|\.)(instagram\.com|threads\.net|threads\.com)$/i.test(
    globalThis.location?.hostname || "",
  );
}

export function isMetaOrRedditHost(): boolean {
  return /(^|\.)(instagram\.com|threads\.net|threads\.com|reddit\.com)$/i.test(
    globalThis.location?.hostname || "",
  );
}

export function isVideoVisibleInViewport(
  videoEl: HTMLVideoElement | undefined,
): boolean {
  if (!videoEl || !videoEl.isConnected) return false;
  const rect = videoEl.getBoundingClientRect();
  if (rect.width < 120 || rect.height < 120) return false;
  const vw = globalThis.innerWidth || document.documentElement.clientWidth;
  const vh = globalThis.innerHeight || document.documentElement.clientHeight;
  const centerX = rect.left + rect.width / 2;
  const centerY = rect.top + rect.height / 2;
  return centerX > 0 && centerX < vw && centerY > 0 && centerY < vh;
}

function isPostUrlClaimedByAnotherActiveVideo(
  postUrl: string,
  videoEl: HTMLVideoElement,
): boolean {
  const existing = claimedPostUrlToVideo.get(postUrl);
  if (!existing) return false;
  const owner = existing.ref.deref();
  if (!owner || !owner.isConnected) {
    claimedPostUrlToVideo.delete(postUrl);
    return false;
  }
  const curSrc = videoEl.currentSrc || videoEl.src || "";
  if (owner !== videoEl) {
    return true;
  }
  // Same <video> DOM node recycled by Instagram with a brand-new blob/media src
  if (existing.src && curSrc && existing.src !== curSrc) {
    return true;
  }
  return false;
}

function claimPostUrlForVideo(postUrl: string, videoEl: HTMLVideoElement): void {
  claimedPostUrlToVideo.set(postUrl, {
    ref: new WeakRef(videoEl),
    src: videoEl.currentSrc || videoEl.src || "",
  });
}

function extractCanonicalPostUrl(
  rawHref: string,
  isInsta: boolean,
  isThreads: boolean,
  isReddit: boolean,
): string | null {
  try {
    const u = new URL(rawHref, window.location.origin);
    if (isInsta) {
      const m = u.pathname.match(/\/(reels?|p)\/([A-Za-z0-9_-]{5,})(?:\/|$)/i);
      if (!m) return null;
      const kind = m[1].toLowerCase().startsWith("reel") ? "reel" : "p";
      const code = m[2];
      if (RESERVED_INSTA_SLUGS.has(code.toLowerCase())) return null;
      return `${u.origin}/${kind}/${code}/`;
    }
    if (isThreads) {
      const m = u.pathname.match(/\/post\/([A-Za-z0-9_-]{5,})(?:\/|$)/i);
      if (!m) return null;
      return `${u.origin}/post/${m[1]}/`;
    }
    if (isReddit) {
      const m = u.pathname.match(/(\/r\/[^/]+\/comments\/[A-Za-z0-9_]+(?:\/[^/]*)?)/i);
      if (!m) return null;
      return `${u.origin}${m[1].replace(/\/+$/, "")}/`;
    }
  } catch {
    // ignore malformed URL
  }
  return null;
}

export function resolveUniquePostUrl(
  videoEl: HTMLVideoElement | undefined,
  fallbackUrl: string,
  allowClaimCheck = true,
): string {
  const host = window.location.hostname;
  const isInsta = /(^|\.)instagram\.com$/i.test(host);
  const isThreads = /(^|\.)(threads\.net|threads\.com)$/i.test(host);
  const isReddit = /(^|\.)reddit\.com$/i.test(host);
  if (!videoEl || (!isInsta && !isThreads && !isReddit)) {
    return fallbackUrl;
  }

  // 0. Reddit shreddit-post permalink attribute
  if (isReddit) {
    const postEl = videoEl.closest("shreddit-post");
    const permalink = postEl?.getAttribute("permalink");
    if (permalink) {
      const canonical = extractCanonicalPostUrl(permalink, false, false, true);
      if (canonical) {
        claimPostUrlForVideo(canonical, videoEl);
        return canonical;
      }
    }
  }

  // 1. Walk up DOM ONLY while the container holds at most THIS single <video>
  // Group links by canonical post URL so multiple links to the SAME reel (e.g. comments + timestamp) succeed!
  const linkSelector = isInsta
    ? 'a[href*="/reel/"], a[href*="/reels/"], a[href*="/p/"]'
    : isThreads
      ? 'a[href*="/post/"]'
      : 'a[href*="/comments/"]';
  let node: HTMLElement | null = videoEl.parentElement;
  for (let depth = 0; depth < 14 && node; depth++) {
    if (node.querySelectorAll("video").length > 1) {
      break;
    }
    const links = node.querySelectorAll<HTMLAnchorElement>(linkSelector);
    if (links.length > 0) {
      const uniqueUrls = new Set<string>();
      for (let i = 0; i < links.length; i++) {
        const canonical = extractCanonicalPostUrl(
          links[i].href,
          isInsta,
          isThreads,
          isReddit,
        );
        if (canonical) uniqueUrls.add(canonical);
      }
      if (uniqueUrls.size > 1) {
        break;
      }
      if (uniqueUrls.size === 1) {
        const resolved = Array.from(uniqueUrls)[0];
        claimPostUrlForVideo(resolved, videoEl);
        return resolved;
      }
    }
    node = node.parentElement;
  }

  // 2. Trust the browser URL bar ONLY when THIS <video> is actively visible in the viewport
  // AND that shortcode isn't already owned by the previous <video> during a Reel swipe!
  if (isVideoVisibleInViewport(videoEl)) {
    const fromLocation = extractCanonicalPostUrl(
      window.location.href,
      isInsta,
      isThreads,
      isReddit,
    );
    if (fromLocation) {
      if (
        !allowClaimCheck ||
        !isPostUrlClaimedByAnotherActiveVideo(fromLocation, videoEl)
      ) {
        claimPostUrlForVideo(fromLocation, videoEl);
        return fromLocation;
      }
      return fallbackUrl;
    }
  }

  return fallbackUrl;
}

export async function waitForUniquePostUrl(
  videoEl: HTMLVideoElement | undefined,
  fallbackUrl: string,
  maxWaitMs = 1400,
): Promise<string> {
  if (!videoEl || !isMetaOrRedditHost()) {
    return fallbackUrl;
  }
  const immediate = resolveUniquePostUrl(videoEl, "", true);
  if (immediate) return immediate;

  const started = Date.now();
  while (Date.now() - started < maxWaitMs) {
    if (!isVideoVisibleInViewport(videoEl)) {
      break;
    }
    await new Promise((r) => setTimeout(r, 100));
    const next = resolveUniquePostUrl(videoEl, "", true);
    if (next) return next;
  }

  // Last resort if visible and URL bar has a shortcode (e.g. recycled <video> on the same post)
  const relaxed = resolveUniquePostUrl(videoEl, "", false);
  return relaxed || fallbackUrl;
}

export async function requestUkTranslation(
  videoData: VideoData,
  voice: UkVoiceMode = "auto",
  fromLang?: string,
  onTracksReady?: (tracks: { ostapUrl?: string; polinaUrl?: string }) => void,
  videoEl?: HTMLVideoElement,
  skipIfUk = false,
): Promise<UkTranslationResponse> {
  const isYt = isYoutubeVideo(videoData) && /^[A-Za-z0-9_-]{11}$/.test(videoData.videoId || "");
  const isMetaReddit = isMetaOrRedditHost();
  const rawVideoUrl = isMetaReddit
    ? window.location.href
    : videoData.url || window.location.href;
  const videoUrl = isYt
    ? rawVideoUrl
    : await waitForUniquePostUrl(videoEl, rawVideoUrl);
  // Only use videoData.videoId as mediaId on non-Meta/Reddit hosts (e.g. X/Twitter multi-video tweets)
  // so a stale videoData.videoId from a previous Reel can never poison the next Reel!
  const mediaId =
    !isMetaReddit && videoData.videoId && videoData.videoId !== rawVideoUrl
      ? videoData.videoId
      : "";
  // On multi-video posts (e.g. X/Twitter threads/tweets) and Reels feeds, distinguish each video uniquely
  const target = isYt
    ? videoData.videoId
    : mediaId
      ? `${videoUrl}#${mediaId}`
      : videoEl?.currentSrc && !videoEl.currentSrc.startsWith("blob:")
        ? videoEl.currentSrc
        : videoUrl;
  const isGenericFeedUrl =
    !isYt &&
    /(?:instagram\.com\/reels?\/?$|instagram\.com\/?$|threads\.(?:net|com)\/(?:search|@[^/]+\/?)?$)/i.test(
      videoUrl.split("?")[0],
    );
  const localSrcHint = !isYt && videoEl?.currentSrc ? `#${videoEl.currentSrc}` : "";
  const baseKey = `${target}${localSrcHint}:${voice}`;
  const fullCached = !isGenericFeedUrl ? blobUrlCache.get(`${baseKey}:full`) : undefined;
  if (fullCached) {
    console.log("[VOT-UK] reusing cached FULL blob URL", baseKey);
    return {
      status: VideoTranslationStatus.FINISHED,
      translated: true,
      url: fullCached,
      translationId: `uk-${target}-full`,
      hasServerVoices: serverVoicesCache.has(`${target}:${voice}`),
    };
  }

  // If user disabled translating Ukrainian videos and language is already known to be uk, skip immediately
  if (skipIfUk && (fromLang || "").toLowerCase().split("-")[0] === "uk") {
    console.log("[VOT-UK] Skipping Ukrainian video (dontTranslateLanguages includes uk)");
    return {
      status: VideoTranslationStatus.FAILED,
      translated: false,
      message: "Переклад вимкнено для українських відео",
    };
  }

  // check server cache first (skip for generic feed URLs where multiple videos share the same page URL)
  const normalizedFrom =
    fromLang && fromLang !== "auto" ? `&fromLang=${encodeURIComponent(fromLang)}` : "";
  const skipParam = skipIfUk ? "&skipIfUk=1" : "";
  if (!isGenericFeedUrl) {
    try {
      const checkRes = await GM_fetch(
        `${UK_BACKEND_URL}/translate?videoId=${encodeURIComponent(target)}&voice=${encodeURIComponent(voice)}${normalizedFrom}${skipParam}&checkCache=1`,
        { method: "GET", timeout: 15000 },
      );
      const checkData = (await checkRes.json()) as {
        translated?: boolean;
        url?: string;
        translationId?: string;
        hasServerVoices?: boolean;
      };
      if (checkData?.translated && checkData.url) {
        if (checkData.hasServerVoices) {
          serverVoicesCache.add(`${target}:${voice}`);
        }
        const blobUrl = await fetchAudioBlobUrl(checkData.url);
        blobUrlCache.set(`${baseKey}:full`, blobUrl);
        if (voice === "auto" && !checkData.hasServerVoices) {
          pollFullAudioInBackground(target, voice, onTracksReady);
        }
        return {
          status: VideoTranslationStatus.FINISHED,
          translated: true,
          url: blobUrl,
          translationId: checkData.translationId || `uk-${target}-full`,
          hasServerVoices: Boolean(checkData.hasServerVoices),
        };
      }
    } catch {
      // proceed to full translate request
    }
  }

  // fetch captions from user's home IP so YouTube never blocks the Oracle server
  const browserCaptions = isYt
    ? await fetchYoutubeCaptionsInBrowser(videoData, target, fromLang)
    : await fetchHtml5CaptionsInBrowser(videoEl, videoData, fromLang);

  const resolvedFromLang = browserCaptions?.lang || fromLang || "auto";
  if (skipIfUk && resolvedFromLang.toLowerCase().split("-")[0] === "uk") {
    console.log("[VOT-UK] Skipping Ukrainian video based on captions language");
    return {
      status: VideoTranslationStatus.FAILED,
      translated: false,
      message: "Переклад вимкнено для українських відео",
    };
  }

  const directVideoSrc =
    !isYt && videoEl?.currentSrc && /^https?:\/\//i.test(videoEl.currentSrc)
      ? videoEl.currentSrc
      : undefined;
  const payload = {
    videoId: target,
    videoUrl: directVideoSrc || videoUrl,
    voice,
    fromLang: resolvedFromLang,
    skipIfUk,
    // 3-minute preview gives enough playback buffer for the background full build to finish before reaching the end
    preview: 180,
    ...(browserCaptions?.segments?.length ? { segments: browserCaptions.segments } : {}),
  };

  console.log("[VOT-UK] POST /translate", {
    videoId: target,
    voice,
    fromLang: payload.fromLang,
    clientSegments: browserCaptions?.segments?.length ?? 0,
  });

  const res = await GM_fetch(`${UK_BACKEND_URL}/translate`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    timeout: 120000,
  });
  const rawText = (await res.text()).trim();
  let data: {
    translated?: boolean;
    url?: string;
    translationId?: string;
    fullReady?: boolean;
    hasServerVoices?: boolean;
    message?: string;
  } = {};
  if (rawText) {
    try {
      data = JSON.parse(rawText);
    } catch {
      data = { translated: false, message: "Не вдалося обробити відповідь сервера" };
    }
  } else {
    data = { translated: false, message: "У відео не знайдено мовлення" };
  }

  if (!data?.translated || !data.url) {
    console.warn("[VOT-UK] backend returned failure:", data);
    return {
      status: VideoTranslationStatus.FAILED,
      translated: false,
      message: data?.message || "У відео не знайдено мовлення",
    };
  }

  if (data.hasServerVoices) {
    serverVoicesCache.add(`${target}:${voice}`);
  }
  const blobUrl = await fetchAudioBlobUrl(data.url);
  if (data.fullReady) {
    blobUrlCache.set(`${baseKey}:full`, blobUrl);
    onTracksReady?.({ ostapUrl: blobUrl });
  }
  // poll full audio (or Polina track on YouTube where server doesn't have audio)
  if (!data.fullReady || (voice === "auto" && !data.hasServerVoices)) {
    pollFullAudioInBackground(target, voice, onTracksReady);
  }

  return {
    status: VideoTranslationStatus.FINISHED,
    translated: true,
    url: blobUrl,
    translationId: data.translationId || `uk-${target}`,
    hasServerVoices: Boolean(data.hasServerVoices),
  };
}
