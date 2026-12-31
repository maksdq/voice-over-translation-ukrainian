import type { ServiceConf } from "@vot.js/ext/types/service";
import { getService } from "@vot.js/ext/utils/videoData";
import { YANDEX_AUTH_ORIGIN } from "#modules/auth/consts.ts";
import { captureException } from "#modules/telemetry/client.ts";
import logger from "#utils/logger.ts";
import { getOrCreateBootState } from "./bootstrap/bootState";
import { initIframeInteractor } from "./bootstrap/iframeInteractor";
import { ensureRuntimeActivated } from "./bootstrap/runtimeActivation";
import { bindObserverListeners } from "./bootstrap/videoObserverBinding";
import { resolveBootstrapMode } from "./core/bootstrapPolicy";
import { findConnectedContainerBySelector } from "./core/containerResolution";
import debug from "./utils/debug";
import { isIframe } from "./utils/iframeConnector";
import { createIntervalIdleChecker } from "./utils/intervalIdleChecker";
import { VideoObserver } from "./utils/VideoObserver";
import { VideoHandler } from "./VideoHandler";

const videoObserverChecker = createIntervalIdleChecker();
const videoObserver = new VideoObserver(videoObserverChecker);
const videosWrappers = new WeakMap<HTMLVideoElement, VideoHandler>();
let servicesCache: ServiceConf[] | null = null;
const bootState = getOrCreateBootState();

function getFrameContext() {
  return {
    frame: isIframe() ? "iframe" : "top",
    host: globalThis.location.hostname || "unknown",
    path: globalThis.location.pathname || "/",
  };
}

function logBootstrap(
  message: string,
  details?: Record<string, unknown>,
): void {
  const ctx = getFrameContext();
  const payload: Record<string, unknown> = {
    host: ctx.host,
    path: ctx.path,
    ...details,
  };

  debug.log(`[bootstrap][${ctx.frame}] ${message}`, payload);
}

function getServicesCached(): ServiceConf[] {
  if (!servicesCache) {
    const base = getService();
    const host = window.location.hostname;
    const isMetaOrReddit = /(^|\.)(instagram\.com|threads\.net|threads\.com|reddit\.com)$/i.test(host);
    if (isMetaOrReddit) {
      // selector must be empty so overlay mounts inside video.parentElement (not inside <video>!)
      // rawResult prevents getVideoData from doubling service.url + href
      servicesCache = [
        ...base,
        {
          host: "custom" as ServiceConf["host"],
          url: `${window.location.origin}/`,
          match: /^https?:\/\/(?:[\w-]+\.)?(?:instagram\.com|threads\.net|threads\.com|reddit\.com)\//i,
          selector: "",
          rawResult: true,
        } as ServiceConf,
      ];
    } else {
      servicesCache = base;
    }
  }
  return servicesCache;
}

/**
 * Recursively finds the closest parent element matching a selector.
 * @param {SiteData} site The site data.
 * @param {HTMLElement} video The video element.
 * @returns {HTMLElement|null} The matching parent element.
 */
function findContainer(
  site: ServiceConf,
  video: HTMLVideoElement,
): HTMLElement | null {
  debug.log("findContainer", site, site.selector, video);
  if (!site.selector) {
    debug.log("findContainer without selector, using parentElement");
    let parent = video.parentElement;
    // on Instagram/Threads, walk up to the outermost single-video Reel container so the panel sits ABOVE Instagram's click-to-pause overlay
    if (
      parent &&
      /(^|\.)(instagram\.com|threads\.net|threads\.com)$/i.test(
        window.location.hostname,
      )
    ) {
      const vRect = video.getBoundingClientRect();
      let candidate: HTMLElement | null = parent;
      for (let i = 0; i < 6 && candidate?.parentElement; i++) {
        const next: HTMLElement = candidate.parentElement;
        if (next === document.body || next.querySelectorAll("video").length > 1) {
          break;
        }
        const r = next.getBoundingClientRect();
        if (vRect.height > 80 && r.height > vRect.height + 140) {
          break;
        }
        candidate = next;
      }
      parent = candidate;
    }
    if (parent) {
      try {
        if (getComputedStyle(parent).position === "static") {
          parent.style.position = "relative";
        }
      } catch {
        // ignore style access issues
      }
    }
    return parent;
  }

  const matched = findConnectedContainerBySelector(video, site.selector);

  // ensure Reddit/Instagram/Threads containers establish a positioning context so the pill sits over the video
  if (
    matched &&
    /(^|\.)(instagram\.com|threads\.net|threads\.com|reddit\.com)$/i.test(
      window.location.hostname,
    )
  ) {
    try {
      if (getComputedStyle(matched).position === "static") {
        matched.style.position = "relative";
      }
    } catch {
      // ignore style access issues
    }
  }

  if (site.shadowRoot) {
    debug.log("findContainer with site.shadowRoot", matched);
  } else {
    debug.log("findContainer without shadowRoot", matched);
  }

  return matched;
}

/**
 * Main function to start the extension.
 */
async function main(): Promise<void> {
  const bootstrapMode = resolveBootstrapMode({
    isIframe: isIframe(),
    href: String(globalThis.location.href || ""),
    origin: globalThis.location.origin,
    authOrigin: YANDEX_AUTH_ORIGIN,
  });

  // FIX: Keep Meta/Reddit overlay above click-to-pause layers and stop clicks from pausing the Reel/video
  if (/(^|\.)(instagram\.com|threads\.net|threads\.com|reddit\.com)$/i.test(globalThis.location.hostname)) {
    GM_addStyle(`
        shreddit-player,
        div[slot="post-media-container"] {
            position: relative !important;
        }
        vot-shadow-host {
            z-index: 2147483640 !important;
            pointer-events: auto !important;
        }
    `);
    for (const evtName of ["pointerdown", "pointerup", "mousedown", "mouseup", "click", "touchstart", "touchend"]) {
      document.addEventListener(
        evtName,
        (e) => {
          const path = typeof e.composedPath === "function" ? e.composedPath() : [];
          if (
            path.some(
              (el) =>
                el instanceof Element &&
                el.tagName.toLowerCase() === "vot-shadow-host",
            )
          ) {
            e.stopPropagation();
          }
        },
        false,
      );
    }
  }

  // FIX: Drive video player UI from blocking pointer events
  if (globalThis.location.hostname === "drive.google.com") {
    GM_addStyle(`
        section[data-fullscreen-control-supported="true"] {
            pointer-events: none !important;
        }
        section[data-fullscreen-control-supported="true"] > div[data-volume-slider-control-supported="true"],
        section[data-fullscreen-control-supported="true"] > div[data-playback-rate-setting-supported="true"] {
            pointer-events: auto !important;
        }
    `);
  }

  if (bootstrapMode === "skip") {
    logBootstrap("Skipping bootstrap for non-runnable iframe");
    return;
  }

  // Some hosts exchange iframe video identifiers via postMessage before a
  // playable <video> is observed, so keep this bridge available eagerly.
  initIframeInteractor();

  logBootstrap("Loading extension", { mode: bootstrapMode });
  if (bootstrapMode === "auth-eager") {
    await ensureRuntimeActivated("auth-page", logBootstrap);
  } else {
    logBootstrap("Lazy bootstrap enabled; waiting for video detection");
  }

  bindObserverListeners({
    videoObserver,
    videosWrappers,
    ensureRuntimeActivated: (reason: string) =>
      ensureRuntimeActivated(reason, logBootstrap),
    getServicesCached,
    findContainer,
    createVideoHandler: (video, container, site) =>
      new VideoHandler(video, container, site),
  });
  videoObserver.enable();
}

export async function bootstrapContentScript(): Promise<void> {
  if (bootState.status === "booting" || bootState.status === "booted") {
    logBootstrap("bootstrap already initialized, skipping duplicate run", {
      status: bootState.status,
    });
    return;
  }

  bootState.status = "booting";
  try {
    await main();
    bootState.status = "booted";
  } catch (e) {
    bootState.status = "failed";
    bootState.error = e;
    logger.error(e);
    captureException(e, {
      source: "bootstrap",
      operation: "bootstrapContentScript",
    });
  }
}

// Auto-init: always bootstrap directly.
// In WXT builds (Chrome and Firefox) the prelude runs synchronously as a
// MAIN-world manifest content script at document_start, so GM polyfills are
// guaranteed to exist by the time this MAIN-world content script evaluates
// at document_end.  In non-WXT extension builds the bridge injects
// prelude.module.js before content.module.js.  No polling or readiness check needed.
void bootstrapContentScript();
