#!/usr/bin/env python3
"""Local VOT-compatible backend powered by edge-tts (Ukrainian voices: Ostap & Polina).

Endpoints:
  GET /health
  GET /tts?voice=ostap|polina&text=...&rate=+0%           -> audio/mpeg
  GET /translate?videoId=<id>&voice=ostap|polina&max=0    -> VOT VideoTranslationResponse JSON
  GET /audio/<filename>                                   -> audio/mpeg (supports HTTP Range)
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import edge_tts
from aiohttp import web

BASE_DIR = Path(__file__).resolve().parent
CACHE_DIR = BASE_DIR / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

LOW_RAM = os.environ.get("LOW_RAM", "0").strip().lower() in {"1", "true", "yes"}
DISABLE_SERVER_YTDLP = os.environ.get("DISABLE_SERVER_YTDLP", "0").strip().lower() in {"1", "true", "yes"}
FFMPEG_WORKERS = int(os.environ.get("FFMPEG_WORKERS", "2" if LOW_RAM else "6"))
TTS_CONCURRENCY = int(os.environ.get("TTS_CONCURRENCY", "8"))
MAX_CONCURRENT_JOBS = int(os.environ.get("MAX_CONCURRENT_JOBS", "1" if LOW_RAM else "3"))
# previews are lightweight and I/O-bound: allow 3 concurrent previews so users never block each other
PREVIEW_SEMAPHORE = asyncio.Semaphore(int(os.environ.get("MAX_CONCURRENT_PREVIEWS", "3")))
BUILD_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_JOBS)


def _load_dotenv() -> None:
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#") or "=" not in raw:
            continue
        k, v = raw.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


_load_dotenv()

VOICES = {
    "ostap": "uk-UA-OstapNeural",
    "polina": "uk-UA-PolinaNeural",
}
VALID_VOICE_MODES = {"ostap", "polina", "auto"}

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "*",
}


@dataclass
class Segment:
    start: float
    end: float
    text: str
    uk_text: str = ""
    voice: str = "ostap"
    voice_detected: bool = False

    @property
    def duration(self) -> float:
        return max(0.05, self.end - self.start)


def extract_video_id(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        raise ValueError("Empty videoId or URL")
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", raw):
        return raw
    match = re.search(r"(?:v=|/v/|/embed/|youtu\.be/|/shorts/)([A-Za-z0-9_-]{11})", raw)
    if match:
        return match.group(1)
    # support any non-YouTube site URL with a deterministic safe cache key
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
    return f"site_{digest}"


_GROQ_KEY_INDEX = 0


def get_groq_keys() -> list[str]:
    keys: list[str] = []
    multi = os.environ.get("GROQ_API_KEYS", "")
    for item in multi.split(","):
        k = item.strip()
        if k and k not in keys:
            keys.append(k)
    single = os.environ.get("GROQ_API_KEY", "").strip()
    if single and single not in keys:
        keys.insert(0, single)
    return keys


def transcribe_with_groq_sync(
    video_url: str,
    max_dur: float | None = None,
    preferred_lang: str | None = None,
) -> tuple[list[Segment], str]:
    """Download audio via yt-dlp/ffmpeg and transcribe using Groq Whisper (rotates keys on 429)."""
    global _GROQ_KEY_INDEX
    import requests

    keys = get_groq_keys()
    if not keys:
        raise RuntimeError("GROQ_API_KEY is not configured")

    with tempfile.TemporaryDirectory(prefix="vot_uk_groq_") as tmp:
        raw_pattern = str(Path(tmp) / "audio.%(ext)s")
        ytdlp_bin = str(BASE_DIR / ".venv" / "bin" / "yt-dlp")
        base_cmd = [
            ytdlp_bin,
            "--no-playlist",
            "-f",
            "worstaudio/bestaudio/best",
            "-o",
            raw_pattern,
        ]
        # try --download-sections first for speed, then fall back to full download (some muxed/http formats reject slicing)
        attempts = []
        if max_dur:
            attempts.append([*base_cmd, "--download-sections", f"*0-{int(max_dur) + 5}", video_url])
        attempts.append([*base_cmd, video_url])

        last_dl_err = ""
        for cmd in attempts:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
            if proc.returncode == 0:
                break
            last_dl_err = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or [""]
            last_dl_err = last_dl_err[0]
        else:
            # last resort for direct mp4/webm/m3u8 URLs: pass straight to ffmpeg
            direct_mp3 = Path(tmp) / "groq_in.mp3"
            ff_direct = ["ffmpeg", "-y", "-i", video_url]
            if max_dur:
                ff_direct += ["-t", str(int(max_dur) + 5)]
            ff_direct += ["-ar", "16000", "-ac", "1", "-b:a", "32k", str(direct_mp3)]
            ff_proc = subprocess.run(ff_direct, capture_output=True, text=True, timeout=60)
            if ff_proc.returncode != 0 or not direct_mp3.exists() or direct_mp3.stat().st_size < 1000:
                print(f"[groq] yt-dlp failed for {video_url}: {last_dl_err}")
                raise RuntimeError(f"yt-dlp failed: {last_dl_err}")

        downloaded = [p for p in Path(tmp).iterdir() if p.is_file() and p.stat().st_size > 1000]
        if not downloaded:
            raise RuntimeError("yt-dlp did not download any audio")

        # compress to lightweight 16kHz mono 32kbps mp3 for Groq + 16kHz mono WAV for local YIN gender detection
        mp3_path = Path(tmp) / "groq_in.mp3"
        wav_path = Path(tmp) / "groq_in.wav"
        if downloaded[0] != mp3_path:
            ff_cmd = ["ffmpeg", "-y", "-i", str(downloaded[0])]
            if max_dur:
                ff_cmd += ["-t", str(int(max_dur) + 5)]
            ff_cmd += ["-ar", "16000", "-ac", "1", "-b:a", "32k", str(mp3_path)]
            subprocess.run(ff_cmd, capture_output=True, timeout=60, check=True)

        ff_wav = ["ffmpeg", "-y", "-i", str(downloaded[0])]
        if max_dur:
            ff_wav += ["-t", str(int(max_dur) + 5)]
        ff_wav += ["-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav_path)]
        subprocess.run(ff_wav, capture_output=True, timeout=60, check=False)

        audio_bytes = mp3_path.read_bytes()
        data: list[tuple[str, str]] = [
            ("model", "whisper-large-v3-turbo"),
            ("response_format", "verbose_json"),
            ("timestamp_granularities[]", "word"),
            ("timestamp_granularities[]", "segment"),
        ]
        if preferred_lang and preferred_lang.lower() not in {"auto", ""}:
            data.append(("language", preferred_lang.lower().split("-")[0]))

        last_err = ""
        for offset in range(len(keys)):
            idx = (_GROQ_KEY_INDEX + offset) % len(keys)
            api_key = keys[idx]
            try:
                r = requests.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    files={"file": ("audio.mp3", audio_bytes, "audio/mpeg")},
                    data=data,
                    timeout=90,
                )
                if r.status_code in {401, 429}:
                    last_err = f"Groq HTTP {r.status_code}"
                    continue
                if r.status_code != 200:
                    last_err = f"Groq HTTP {r.status_code}: {r.text[:160]}"
                    continue

                _GROQ_KEY_INDEX = (idx + 1) % len(keys)
                payload = r.json()
                detected_lang = str(payload.get("language") or preferred_lang or "en").lower()[:2]
                raw_segs = payload.get("segments") or []
                raw_words = payload.get("words") or []
                hallucination_re = re.compile(
                    r"^(?:"
                    r"thanks?(?:\s+you)?\s+for\s+watching[.!]*|"
                    r"please\s+(?:like\s+and\s+)?subscribe[.!]*|"
                    r"subtitles?\s+by\b.*|"
                    r"transcribed\s+by\b.*|"
                    r"дякую\s+за\s+перегляд[.!]*|"
                    r"підписуйтесь\s+на\s+канал[.!]*|"
                    r"субтитр[иы]\s+(?:сделал|підготував|створив|by)\b.*|"
                    r"продолжение\s+следует[.!]*|"
                    r"редактор\s+субтитров\b.*|"
                    r"спасибо\s+за\s+просмотр[.!]*"
                    r")$",
                    re.IGNORECASE,
                )
                segs: list[Segment] = []
                prev_norm = ""
                for item in raw_segs:
                    no_speech = float(item.get("no_speech_prob") or 0.0)
                    avg_logprob = float(item.get("avg_logprob") or 0.0)
                    if no_speech > 0.55 or avg_logprob < -1.0:
                        continue
                    text = clean_caption_text(str(item.get("text") or ""))
                    if not text or len(text) < 2:
                        continue
                    if hallucination_re.match(text):
                        continue
                    norm = re.sub(r"\W+", "", text.lower())
                    if norm and norm == prev_norm:
                        continue
                    prev_norm = norm
                    seg_start = float(item.get("start") or 0.0)
                    seg_end = float(item.get("end") or (seg_start + 2.0))
                    # Snap segment start/end to actual word timestamps so Whisper doesn't start speaking early at 0.0s over intro music/breaths
                    if raw_words:
                        seg_words = [
                            w
                            for w in raw_words
                            if isinstance(w, dict)
                            and "start" in w
                            and "end" in w
                            and (seg_start - 0.15) <= ((float(w["start"]) + float(w["end"])) * 0.5) <= (seg_end + 0.15)
                        ]
                        if seg_words:
                            seg_start = max(seg_start, float(seg_words[0]["start"]))
                            seg_end = max(seg_start + 0.2, float(seg_words[-1]["end"]))
                    start = seg_start
                    end = seg_end
                    if max_dur and start >= max_dur:
                        break
                    if max_dur:
                        end = min(end, max_dur)
                    segs.append(Segment(start=start, end=max(start + 0.2, end), text=text))

                merged = merge_into_sentences(segs)
                if merged and wav_path.exists() and wav_path.stat().st_size > 4000:
                    _assign_voices_from_wav(wav_path, merged, label=video_url[:48])
                print(f"[groq] Transcribed {len(merged)} segments (lang={detected_lang})")
                return merged, detected_lang
            except Exception as exc:
                last_err = str(exc)

        raise RuntimeError(f"All Groq keys failed: {last_err}")


STAGE_DIRECTION_RE = re.compile(
    r"\[[^\]]*\]"  # [Music], [Applause], [Laughter], [ __ ], etc.
    r"|\(\s*(?:music|applause|laughter|laughing|laughs|cheering|singing|sighs?|groans?|screaming|crying|coughing|snorts?|chuckles?|giggles?|silence|inaudible|музика|сміх|оплески|тиша)\s*\)",
    re.IGNORECASE,
)


FILLER_WORDS_RE = re.compile(
    r"(?<!\w)(?:"
    r"u+h+|u+m+|e+r+m*|h+m+|m+h+m+|a+h+|"  # English fillers: uh, um, erm, er, hmm, mhm, ah
    r"е+(?:-е+)?|е+м+|а-а+|х+м+|г+м+|м-м+"  # Ukrainian fillers: е, ее, е-е, ем, а-а, хм, гм, мм
    r")(?=[,.\s!?…—-]|$)",
    re.IGNORECASE,
)


def clean_caption_text(text: str) -> str:
    """Strip non-speech caption tags like [Music], [Applause], ♪, >>, and filler sounds (uh/um/hmm)."""
    cleaned = STAGE_DIRECTION_RE.sub(" ", text)
    cleaned = cleaned.replace("♪", " ").replace("♫", " ").replace("♬", " ").replace("♩", " ")
    cleaned = re.sub(r"(?:^|\s)>>+\s*", " ", cleaned)
    cleaned = FILLER_WORDS_RE.sub(" ", cleaned)
    # tidy up leftover punctuation from removed fillers
    cleaned = re.sub(r"\s+([,.!?…])", r"\1", cleaned)
    cleaned = re.sub(r"([,!?])\s*,+", r"\1", cleaned)
    cleaned = re.sub(r",\s*(\.{2,}|…)", r"\1", cleaned)
    cleaned = re.sub(r"(\.{2,}|…)\s*,", r"\1", cleaned)
    cleaned = re.sub(r"^\s*[,—-]+\s*", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def has_speakable_text(text: str) -> bool:
    """Return True only if text contains at least one letter or digit (prevents Edge TTS NoAudioReceived on '...' or emoji)."""
    return any(ch.isalpha() or ch.isdigit() for ch in (text or ""))


def fetch_transcript(
    video_id: str,
    max_duration: float | None = None,
    preferred_lang: str | None = None,
) -> tuple[list[Segment], str]:
    from youtube_transcript_api import YouTubeTranscriptApi

    api = YouTubeTranscriptApi()
    lang_code = "en"
    base_langs = ["en", "ru", "uk", "de", "fr", "es", "pl"]
    if preferred_lang and preferred_lang.lower() not in {"auto", ""}:
        pref = preferred_lang.lower().split("-")[0]
        langs = [pref, *[l for l in base_langs if l != pref]]
    else:
        langs = base_langs
    try:
        transcript = api.fetch(video_id, languages=langs)
        raw_items = list(transcript)
        lang_code = getattr(transcript, "language_code", "en") or "en"
    except Exception:
        transcript_list = api.list(video_id)
        first = next(iter(transcript_list))
        lang_code = getattr(first, "language_code", "en") or "en"
        raw_items = list(first.fetch())

    segments: list[Segment] = []
    for item in raw_items:
        start = float(item.start if hasattr(item, "start") else item["start"])
        dur = float(item.duration if hasattr(item, "duration") else item["duration"])
        raw_text = str(item.text if hasattr(item, "text") else item["text"])
        text = clean_caption_text(raw_text)
        if not text:
            continue
        if max_duration and start >= max_duration:
            break
        end = start + max(0.2, dur)
        if max_duration:
            end = min(end, max_duration)
        segments.append(Segment(start=start, end=end, text=text))

    return merge_into_sentences(segments), lang_code.split("-")[0]


def clamp_non_overlapping_segments(segments: list[Segment]) -> list[Segment]:
    """Sort segments and clamp rolling caption end-times (e.g. YouTube json3) so seg[i].end never overlaps seg[i+1].start."""
    if not segments:
        return []
    ordered = sorted(segments, key=lambda s: (s.start, s.end))
    cleaned: list[Segment] = []
    for seg in ordered:
        if cleaned and abs(seg.start - cleaned[-1].start) < 0.04 and seg.text == cleaned[-1].text:
            continue
        cleaned.append(seg)
    for i in range(len(cleaned) - 1):
        nxt_start = cleaned[i + 1].start
        if cleaned[i].end > nxt_start:
            cleaned[i].end = max(cleaned[i].start + 0.12, nxt_start)
    return cleaned


def merge_into_sentences(
    segments: list[Segment],
    max_gap: float = 0.45,
    max_duration: float = 6.5,
    max_chars: int = 145,
) -> list[Segment]:
    """Merge tiny caption fragments into tight dubbing phrases (<=6.5s) so timestamps stay locked to the speaker."""
    segments = clamp_non_overlapping_segments(segments)
    if not segments:
        return []

    merged: list[Segment] = [segments[0]]
    for seg in segments[1:]:
        prev = merged[-1]
        gap = seg.start - prev.end
        combined_dur = seg.end - prev.start
        combined_len = len(prev.text) + 1 + len(seg.text)
        ends_sentence = prev.text.endswith((".", "!", "?", "…", ";", ":"))
        ends_clause_long = prev.text.endswith(",") and (len(prev.text) >= 55 or (prev.end - prev.start) >= 2.8)

        if (
            not ends_sentence
            and not ends_clause_long
            and gap <= max_gap
            and combined_dur <= max_duration
            and combined_len <= max_chars
        ):
            prev.text = f"{prev.text} {seg.text}".strip()
            prev.end = max(prev.end, seg.end)
        else:
            merged.append(seg)

    return clamp_non_overlapping_segments(merged)


def translate_segments_deepl(segments: list[Segment], source_lang: str, api_key: str) -> list[Segment]:
    import requests

    endpoint = (
        "https://api-free.deepl.com/v2/translate"
        if api_key.endswith(":fx")
        else "https://api.deepl.com/v2/translate"
    )
    headers = {"Authorization": f"DeepL-Auth-Key {api_key}"}

    # Map common ISO codes to DeepL source_lang if needed (omit for auto-detect if unsure)
    deepl_src = source_lang.upper() if source_lang and source_lang.lower() not in {"auto", "und"} else None

    chunk_size = 40
    for i in range(0, len(segments), chunk_size):
        batch = segments[i : i + chunk_size]
        payload: dict[str, object] = {
            "text": [s.text for s in batch],
            "target_lang": "UK",
            "context": "Concise spoken video voice-over dubbing. Translate naturally and briefly without adding extra filler words.",
        }
        if deepl_src and deepl_src in {
            "AR", "BG", "CS", "DA", "DE", "EL", "EN", "ES", "ET", "FI", "FR",
            "HU", "ID", "IT", "JA", "KO", "LT", "LV", "NB", "NL", "PL", "PT",
            "RO", "RU", "SK", "SL", "SV", "TR", "UK", "ZH",
        }:
            payload["source_lang"] = deepl_src

        r = requests.post(endpoint, headers=headers, json=payload, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"DeepL HTTP {r.status_code}: {r.text[:160]}")
        translations = r.json().get("translations", [])
        if len(translations) != len(batch):
            raise RuntimeError("DeepL returned unexpected translation count")
        for seg, tr_obj in zip(batch, translations):
            seg.uk_text = clean_caption_text(tr_obj.get("text") or "")

    segments[:] = [s for s in segments if has_speakable_text(s.uk_text)]
    print(f"[translate] DeepL translated {len(segments)} segments to Ukrainian")
    return segments


def translate_segments_sync(segments: list[Segment], source_lang: str = "en") -> list[Segment]:
    if source_lang == "uk":
        for seg in segments:
            seg.uk_text = clean_caption_text(seg.text)
        segments[:] = [s for s in segments if has_speakable_text(s.uk_text)]
        return segments

    deepl_key = os.environ.get("DEEPL_API_KEY", "").strip()
    if deepl_key:
        try:
            return translate_segments_deepl(segments, source_lang, deepl_key)
        except Exception as exc:
            print(f"[translate] DeepL failed ({exc}), falling back to MyMemory")

    from concurrent.futures import ThreadPoolExecutor

    import requests

    def _has_cyrillic(text: str) -> bool:
        return any("\u0400" <= ch <= "\u04ff" for ch in text)

    def _translate_one(seg: Segment) -> str:
        # Try MyMemory directly (bypass deep-translator's misleading 429 bug)
        for attempt in range(4):
            try:
                r = requests.get(
                    "https://api.mymemory.translated.net/get",
                    params={
                        "q": seg.text[:480],
                        "langpair": f"{source_lang}|uk",
                        "de": "vot-uk-fork@example.com",
                    },
                    timeout=12,
                )
                if r.status_code == 429:
                    time.sleep(0.8 * (attempt + 1))
                    continue
                if r.status_code == 200:
                    data = r.json()
                    tr = (data.get("responseData", {}).get("translatedText") or "").strip()
                    if tr and "MYMEMORY WARNING" not in tr.upper():
                        return tr
            except Exception as exc:
                print(f"[translate] MyMemory attempt {attempt + 1} error: {exc}")
                time.sleep(0.5 * (attempt + 1))
        return seg.text

    # Gentle concurrency keeps MyMemory fast without triggering 429
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(_translate_one, segments))

    cyr_count = 0
    for seg, tr in zip(segments, results):
        cleaned = clean_caption_text(tr)
        seg.uk_text = cleaned
        if _has_cyrillic(cleaned):
            cyr_count += 1

    # drop any segment that became empty or punctuation-only after cleaning
    segments[:] = [s for s in segments if has_speakable_text(s.uk_text)]

    print(f"[translate] Translated {cyr_count}/{len(segments)} segments to Ukrainian")
    if cyr_count == 0 and segments:
        raise RuntimeError("Translation service rate-limited all segments (0 Ukrainian lines)")

    return segments


def download_analysis_audio(video_id: str, max_dur: float | None = None) -> Path | None:
    """Download lightweight 16kHz mono WAV for fast F0 pitch gender detection."""
    wav_suffix = f"{int(max_dur)}s" if max_dur else "full"
    wav_path = CACHE_DIR / f"{video_id}_src_{wav_suffix}.wav"
    full_wav_path = CACHE_DIR / f"{video_id}_src_full.wav"
    if full_wav_path.exists() and full_wav_path.stat().st_size > 4000:
        return full_wav_path
    if wav_path.exists() and wav_path.stat().st_size > 4000:
        return wav_path

    try:
        with tempfile.TemporaryDirectory(prefix="vot_uk_src_") as tmp:
            raw_pattern = str(Path(tmp) / "audio.%(ext)s")
            cmd = [
                str(BASE_DIR / ".venv" / "bin" / "yt-dlp"),
                "--no-playlist",
                "-f",
                "worstaudio/bestaudio",
                "-o",
                raw_pattern,
            ]
            if max_dur:
                cmd += ["--download-sections", f"*0-{int(max_dur) + 5}"]
            cmd.append(f"https://www.youtube.com/watch?v={video_id}")
            subprocess.run(cmd, capture_output=True, timeout=60, check=True)

            downloaded = [p for p in Path(tmp).iterdir() if p.is_file() and p.stat().st_size > 1000]
            if not downloaded:
                return None

            tmp_wav = wav_path.with_suffix(".tmp.wav")
            ff_cmd = ["ffmpeg", "-y", "-i", str(downloaded[0])]
            if max_dur:
                ff_cmd += ["-t", str(int(max_dur) + 5)]
            ff_cmd += ["-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(tmp_wav)]
            subprocess.run(ff_cmd, capture_output=True, timeout=60, check=True)
            tmp_wav.replace(wav_path)
            return wav_path
    except Exception as exc:
        print(f"[gender] Could not download audio for {video_id}: {exc}")
        return None


def _estimate_segment_f0_yin(samples: "object", sr: int) -> tuple[float | None, int]:
    """Estimate median F0 (Hz) and voiced frame count using YIN CMNDF first-minimum (immune to 2T subharmonic errors)."""
    import numpy as np

    arr = samples
    if len(arr) < sr // 10:
        return None, 0

    frame_len = int(sr * 0.045)  # 45ms frame
    w = frame_len // 2
    if w < 32:
        return None, 0
    hop = int(sr * 0.025)
    min_lag = max(2, int(sr / 310.0))      # 310 Hz ceiling
    max_lag = min(w - 2, int(sr / 75.0))   # 75 Hz floor
    if min_lag >= max_lag:
        return None, 0

    # Precompute FFT bandpass mask (85 Hz .. 900 Hz) to strip bass drums & music highs
    bp_freqs = np.fft.rfftfreq(frame_len, d=1.0 / sr)
    bp_mask = ((bp_freqs >= 85.0) & (bp_freqs <= 900.0)).astype(np.float32)
    fft_n = 1 << (2 * w).bit_length()
    taus = np.arange(1, w + 1, dtype=np.float64)

    pitches: list[float] = []
    starts = range(0, max(1, len(arr) - frame_len), hop)
    step = max(1, len(starts) // 45)
    for start in starts[::step]:
        raw_frame = arr[start : start + frame_len]
        if float(np.sqrt(np.mean(raw_frame * raw_frame))) < 0.012:
            continue
        spec_bp = np.fft.rfft(raw_frame - float(np.mean(raw_frame))) * bp_mask
        frame = np.fft.irfft(spec_bp, n=frame_len)
        if float(np.sqrt(np.mean(frame * frame))) < 0.008:
            continue

        x0 = frame[:w]
        e0 = float(np.dot(x0, x0))
        if e0 <= 1e-9:
            continue
        cs = np.concatenate(([0.0], np.cumsum(frame * frame)))
        e_tau = cs[w : 2 * w + 1] - cs[0 : w + 1]
        fx0 = np.fft.rfft(x0, n=fft_n)
        fx = np.fft.rfft(frame[: 2 * w], n=fft_n)
        cross = np.fft.irfft(np.conj(fx0) * fx, n=fft_n)[: w + 1]

        d = np.maximum(0.0, e0 + e_tau - 2.0 * cross)
        cum = np.cumsum(d[1:])
        cmndf = np.ones(w + 1, dtype=np.float64)
        cmndf[1:] = np.where(cum > 1e-12, d[1:] * taus / cum, 1.0)

        # YIN first-minimum search below strict periodicity threshold (rejects music/noise and 2T subharmonics!)
        chosen_tau = -1
        tau = min_lag
        while tau <= max_lag:
            if cmndf[tau] < 0.17:
                while tau + 1 <= max_lag and cmndf[tau + 1] <= cmndf[tau]:
                    tau += 1
                chosen_tau = tau
                break
            tau += 1

        if chosen_tau < 0:
            continue

        # Parabolic refinement
        refined = float(chosen_tau)
        if 1 < chosen_tau < w:
            y0, y1, y2 = cmndf[chosen_tau - 1], cmndf[chosen_tau], cmndf[chosen_tau + 1]
            denom = 2.0 * (2.0 * y1 - y2 - y0)
            if abs(denom) > 1e-9:
                refined = chosen_tau + (y0 - y2) / denom

        hz = sr / max(1.0, refined)
        if 75.0 <= hz <= 310.0:
            pitches.append(hz)

    if len(pitches) < 2:
        return None, len(pitches)
    return float(np.median(pitches)), len(pitches)


def _assign_voices_from_wav(wav_path: Path, segments: list[Segment], label: str = "") -> bool:
    """Assign 'ostap' (male) or 'polina' (female) per segment with YIN F0 + single-speaker dominance smoothing."""
    if not segments or not wav_path.exists():
        return False
    try:
        import wave

        import numpy as np

        with wave.open(str(wav_path), "rb") as wf:
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        if len(audio) < sr // 5:
            return False

        estimates: list[tuple[float | None, int]] = []
        ostap_frames = 0
        polina_frames = 0
        for seg in segments:
            s_idx = max(0, int(seg.start * sr))
            e_idx = min(len(audio), int(seg.end * sr))
            hz, nf = _estimate_segment_f0_yin(audio[s_idx:e_idx], sr)
            estimates.append((hz, nf))
            if hz is not None and nf >= 2:
                if hz < 156.0:
                    ostap_frames += nf
                elif hz > 168.0:
                    polina_frames += nf

        total_conf = ostap_frames + polina_frames
        if total_conf == 0:
            return False

        # If >=82% of voiced speech frames belong to one gender, lock the whole clip to that speaker (no random mid-monologue flips!)
        dominant_only: str | None = None
        if polina_frames >= 3 and ostap_frames < max(3, int(total_conf * 0.18)):
            dominant_only = "polina"
        elif ostap_frames >= 3 and polina_frames < max(3, int(total_conf * 0.18)):
            dominant_only = "ostap"

        default_voice = "polina" if polina_frames > ostap_frames else "ostap"
        if dominant_only:
            for seg in segments:
                seg.voice = dominant_only
                seg.voice_detected = True
        else:
            # Multi-speaker dialogue: assign confident segments first, then fill uncertain ones from neighbors
            raw_voices: list[str | None] = []
            for hz, nf in estimates:
                if hz is not None and nf >= 2:
                    if hz < 160.0:
                        raw_voices.append("ostap")
                    elif hz > 166.0:
                        raw_voices.append("polina")
                    else:
                        raw_voices.append(None)
                else:
                    raw_voices.append(None)

            last_known = next((v for v in raw_voices if v is not None), default_voice)
            for idx, seg in enumerate(segments):
                v = raw_voices[idx] or last_known
                seg.voice = v
                seg.voice_detected = True
                last_known = v

        ostap_cnt = sum(1 for s in segments if s.voice == "ostap")
        polina_cnt = sum(1 for s in segments if s.voice == "polina")
        print(
            f"[gender] {label or wav_path.stem}: ostap={ostap_cnt} ({ostap_frames}f), "
            f"polina={polina_cnt} ({polina_frames}f)"
        )
        return True
    except Exception as exc:
        print(f"[gender] YIN F0 analysis failed for {label or wav_path.name}: {exc}")
        return False


def detect_segment_voices_sync(
    video_id: str,
    segments: list[Segment],
    max_dur: float | None = None,
) -> None:
    """Assign 'ostap' (male) or 'polina' (female) to each segment via YIN F0 pitch median."""
    if not segments:
        return
    wav_path = download_analysis_audio(video_id, max_dur=max_dur)
    if not wav_path:
        return
    _assign_voices_from_wav(wav_path, segments, label=video_id)


def _write_silent_mp3(out_path: Path, dur_s: float = 0.25) -> None:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=24000:cl=mono",
            "-t",
            f"{dur_s:.2f}",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "128k",
            str(out_path),
        ],
        capture_output=True,
        check=True,
    )


async def synthesize_clip(
    text: str,
    voice_name: str,
    out_path: Path,
    sem: asyncio.Semaphore,
    rate: str = "+4%",
) -> None:
    clean_txt = (text or "").strip()
    if not has_speakable_text(clean_txt):
        await asyncio.to_thread(_write_silent_mp3, out_path)
        return

    async with sem:
        for attempt in range(3):
            try_text = (
                clean_txt
                if attempt == 0
                else re.sub(r"[^\w\s.,!?'-]", " ", clean_txt).strip()
            )
            if not has_speakable_text(try_text):
                break
            try_rate = rate if attempt < 2 else "+0%"
            try:
                communicate = edge_tts.Communicate(
                    text=try_text, voice=voice_name, rate=try_rate
                )
                await communicate.save(str(out_path))
                if out_path.exists() and out_path.stat().st_size > 200:
                    return
            except Exception as exc:
                if attempt == 2:
                    print(
                        f"[tts] Edge TTS failed after 3 attempts on {try_text[:40]!r} ({exc}); inserting silence fallback"
                    )
                else:
                    await asyncio.sleep(0.4 * (attempt + 1))

    # Never let a single unpronounceable segment crash an entire 20-minute full build!
    await asyncio.to_thread(_write_silent_mp3, out_path)


def probe_duration(path: Path) -> float:
    res = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(res.stdout.strip())


def build_atempo_chain(speed: float) -> str:
    parts: list[str] = []
    rem = speed
    while rem > 2.0:
        parts.append("atempo=2.0")
        rem /= 2.0
    while rem < 0.5:
        parts.append("atempo=0.5")
        rem /= 0.5
    parts.append(f"atempo={rem:.4f}")
    return ",".join(parts)


def align_and_mix_sync(
    segments: list[Segment],
    clip_paths: list[Path],
    out_path: Path,
    max_speed: float = 1.32,
    max_drift_ms: int = 320,
) -> float:
    """Align synthesized clips tightly to subtitle timestamps with natural speed and bounded drift."""
    if not segments:
        raise ValueError("No segments to mix.")

    from concurrent.futures import ThreadPoolExecutor

    # Trim ONLY leading & trailing TTS dead air (never mid-clip stop_periods, which chops soft consonants and causes rasping!)
    silence_trim = (
        "silenceremove=start_periods=1:start_silence=0.05:start_threshold=-45dB,"
        "areverse,"
        "silenceremove=start_periods=1:start_silence=0.08:start_threshold=-45dB,"
        "areverse"
    )
    master_limiter = "volume=0.90,alimiter=limit=0.95:attack=5:release=50:level=disabled"

    with tempfile.TemporaryDirectory(prefix="vot_uk_mix_") as tmp:
        tmp_dir = Path(tmp)
        gap_ms = 30

        # Trim edge-tts dead air FIRST in 32-bit float WAV so zero samples ever clip at 0 dBFS
        def _trim_and_probe(idx_and_clip: tuple[int, Path]) -> tuple[Path, float]:
            idx, clip = idx_and_clip
            trimmed = tmp_dir / f"trim_{idx:04d}.wav"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-i", str(clip),
                    "-filter:a", silence_trim,
                    "-c:a", "pcm_f32le",
                    "-ar", "24000", "-ac", "1",
                    str(trimmed),
                ],
                capture_output=True,
                check=True,
            )
            return trimmed, probe_duration(trimmed)

        with ThreadPoolExecutor(max_workers=FFMPEG_WORKERS) as pool:
            trimmed_results = list(pool.map(_trim_and_probe, enumerate(clip_paths)))

        # Compute exact non-overlapping placements & tight sync filter chains
        jobs: list[tuple[int, int, Path, Path, list[str]]] = []
        cursor_ms = 0
        for idx, (seg, (trimmed_clip, clip_dur)) in enumerate(zip(segments, trimmed_results)):
            orig_start_ms = max(0, int(round(seg.start * 1000)))
            actual_start_ms = min(max(orig_start_ms, cursor_ms), orig_start_ms + max_drift_ms)

            if idx + 1 < len(segments):
                next_orig_ms = max(actual_start_ms + 250, int(round(segments[idx + 1].start * 1000)))
                slot_dur = max(0.25, (next_orig_ms - actual_start_ms - gap_ms) / 1000.0)
            else:
                slot_dur = max(seg.duration, clip_dur)

            adj = tmp_dir / f"adj_{idx:04d}.wav"
            filters: list[str] = []
            current_drift_ms = max(0, actual_start_ms - orig_start_ms)
            remaining_drift_s = max(0.0, (max_drift_ms - current_drift_ms) / 1000.0)
            # Tight target slot keeps cumulative lag near 0ms while allowing tiny 80ms breathing room when completely in sync
            comfortable_dur = (
                slot_dur + min(0.08, remaining_drift_s * 0.25)
                if idx + 1 < len(segments)
                else max(slot_dur, clip_dur)
            )
            if clip_dur > comfortable_dur:
                speed = min(max_speed, clip_dur / max(0.20, slot_dur))
                if speed > 1.015:
                    filters.append(build_atempo_chain(speed))
                    expected_dur = clip_dur / speed
                else:
                    expected_dur = clip_dur
            else:
                expected_dur = clip_dur

            # Hard cap must NEVER exceed next_orig_ms + max_drift_ms so lag cannot accumulate across segments!
            if idx + 1 < len(segments):
                max_end_ms = int(round(segments[idx + 1].start * 1000)) + max_drift_ms - gap_ms
                hard_cap = max(0.22, (max_end_ms - actual_start_ms) / 1000.0)
                if expected_dur > hard_cap:
                    fade_start = max(0.04, hard_cap - 0.06)
                    filters.append(f"atrim=0:{hard_cap:.3f}")
                    filters.append(f"afade=t=out:st={fade_start:.3f}:d=0.06")
                    expected_dur = hard_cap

            jobs.append((idx, actual_start_ms, trimmed_clip, adj, filters))
            cursor_ms = actual_start_ms + int(round(expected_dur * 1000)) + gap_ms

        def _render_clip(job: tuple[int, int, Path, Path, list[str]]) -> tuple[int, Path]:
            _idx, start_ms, src_wav, adj, filters = job
            if not filters:
                return (start_ms, src_wav)
            cmd = [
                "ffmpeg", "-y", "-i", str(src_wav),
                "-filter:a", ",".join(filters),
                "-c:a", "pcm_f32le",
                "-ar", "24000", "-ac", "1",
                str(adj),
            ]
            subprocess.run(cmd, capture_output=True, check=True)
            return (start_ms, adj)

        with ThreadPoolExecutor(max_workers=FFMPEG_WORKERS) as pool:
            adjusted = list(pool.map(_render_clip, jobs))

        # Mix all adjusted clips in 32-bit float batches of 40 so atempo/amix never hard-clips
        chunk_size = 40
        chunk_wavs: list[Path] = []
        for c_idx in range(0, len(adjusted), chunk_size):
            batch = adjusted[c_idx : c_idx + chunk_size]
            inputs: list[str] = []
            parts: list[str] = []
            labels: list[str] = []
            for i, (delay_ms, wav) in enumerate(batch):
                inputs += ["-i", str(wav)]
                lbl = f"a{i}"
                parts.append(f"[{i}:a]adelay={delay_ms}|{delay_ms}[{lbl}]")
                labels.append(f"[{lbl}]")
            fc = ";".join(parts) + f";{''.join(labels)}amix=inputs={len(labels)}:normalize=0:dropout_transition=0[out]"
            chunk_out = tmp_dir / f"chunk_{c_idx:04d}.wav"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    *inputs,
                    "-filter_complex",
                    fc,
                    "-map",
                    "[out]",
                    "-c:a",
                    "pcm_f32le",
                    "-ar",
                    "24000",
                    "-ac",
                    "1",
                    str(chunk_out),
                ],
                capture_output=True,
                check=True,
            )
            chunk_wavs.append(chunk_out)

        tmp_mp3 = out_path.with_suffix(".tmp.mp3")
        if len(chunk_wavs) == 1:
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(chunk_wavs[0]),
                    "-filter:a",
                    master_limiter,
                    "-ar",
                    "24000",
                    "-ac",
                    "1",
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "160k",
                    str(tmp_mp3),
                ],
                capture_output=True,
                check=True,
            )
        else:
            inputs = []
            labels = []
            for i, cw in enumerate(chunk_wavs):
                inputs += ["-i", str(cw)]
                labels.append(f"[{i}:a]")
            fc = f"{''.join(labels)}amix=inputs={len(labels)}:normalize=0:dropout_transition=0,{master_limiter}[out]"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    *inputs,
                    "-filter_complex",
                    fc,
                    "-map",
                    "[out]",
                    "-ar",
                    "24000",
                    "-ac",
                    "1",
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "160k",
                    str(tmp_mp3),
                ],
                capture_output=True,
                check=True,
            )
        tmp_mp3.replace(out_path)

    return probe_duration(out_path)


# In-flight locks & background tasks so parallel requests never duplicate work
IN_FLIGHT: dict[str, asyncio.Lock] = {}
BACKGROUND_TASKS: dict[str, asyncio.Task[float]] = {}


def cache_names(video_id: str, alias: str, max_dur: float | None) -> tuple[str, Path, Path]:
    suffix = f"{int(max_dur)}s" if max_dur else "full"
    mp3_name = f"{video_id}_{alias}_{suffix}.mp3"
    return mp3_name, CACHE_DIR / mp3_name, CACHE_DIR / f"{video_id}_{suffix}.json"


async def build_translation_mp3(
    video_id: str,
    alias: str,
    max_dur: float | None,
    from_lang: str | None = None,
    video_url: str | None = None,
    skip_if_uk: bool = False,
) -> tuple[str, float, int, float, bool]:
    """Build (or reuse cached) aligned Ukrainian MP3. Returns (mp3_name, duration, segments, elapsed, was_cached)."""
    mp3_name, cache_path, transcript_cache_path = cache_names(video_id, alias, max_dur)
    lock = IN_FLIGHT.setdefault(mp3_name, asyncio.Lock())
    async with lock:
        if cache_path.exists() and cache_path.stat().st_size > 1000:
            print(f"[translate] Cache HIT {mp3_name}")
            return mp3_name, 0.0, 0, 0.0, True

        sem = PREVIEW_SEMAPHORE if max_dur else BUILD_SEMAPHORE
        async with sem:
            return await _build_translation_mp3_unlocked(
                video_id, alias, max_dur, from_lang, mp3_name, cache_path, transcript_cache_path, video_url, skip_if_uk
            )


def load_raw_client_segments(video_id: str, max_dur: float | None) -> tuple[list[Segment], str] | None:
    raw_path = CACHE_DIR / f"{video_id}_raw_full.json"
    if not raw_path.exists():
        return None
    try:
        payload = json.loads(raw_path.read_text(encoding="utf-8"))
        src_lang = str(payload.get("lang") or "en").split("-")[0]
        raw_items = payload.get("segments") or []
        segs: list[Segment] = []
        for item in raw_items:
            start = float(item["start"])
            end = float(item["end"])
            text = clean_caption_text(str(item.get("text") or ""))
            if not text:
                continue
            if max_dur and start >= max_dur:
                break
            if max_dur:
                end = min(end, max_dur)
            segs.append(Segment(start=start, end=max(start + 0.2, end), text=text))
        return merge_into_sentences(segs), src_lang
    except Exception as exc:
        print(f"[translate] Failed to load raw client segments for {video_id}: {exc}")
        return None


def _skip_cache_path(video_id: str) -> Path:
    return CACHE_DIR / f"{video_id}_skip.json"


def _load_skip_cache(video_id: str, skip_if_uk: bool) -> str | None:
    p = _skip_cache_path(video_id)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if time.time() - float(data.get("ts") or 0) > 6 * 3600:
            return None
        if data.get("only_when_skip_uk") and not skip_if_uk:
            return None
        return str(data.get("message") or "У відео не знайдено мовлення")
    except Exception:
        return None


def _save_skip_cache(video_id: str, message: str, only_when_skip_uk: bool = False) -> None:
    try:
        _skip_cache_path(video_id).write_text(
            json.dumps(
                {"message": message, "only_when_skip_uk": only_when_skip_uk, "ts": time.time()},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except Exception:
        pass


def save_raw_client_segments(video_id: str, raw_segments: list[dict], src_lang: str) -> None:
    raw_path = CACHE_DIR / f"{video_id}_raw_full.json"
    raw_path.write_text(
        json.dumps({"lang": src_lang, "segments": raw_segments}, ensure_ascii=False),
        encoding="utf-8",
    )


async def _build_translation_mp3_unlocked(
    video_id: str,
    alias: str,
    max_dur: float | None,
    from_lang: str | None,
    mp3_name: str,
    cache_path: Path,
    transcript_cache_path: Path,
    video_url: str | None = None,
    skip_if_uk: bool = False,
) -> tuple[str, float, int, float, bool]:
    if cache_path.exists() and cache_path.stat().st_size > 1000:
        print(f"[translate] Cache HIT {mp3_name}")
        return mp3_name, 0.0, 0, 0.0, True

    t0 = time.monotonic()
    suffix = f"{int(max_dur)}s" if max_dur else "full"
    print(f"[translate] Start {video_id} ({alias}, from={from_lang or 'auto'}, max={suffix})")

    segments: list[Segment] = []
    loaded_voices = False
    if transcript_cache_path.exists():
        cached_items = json.loads(transcript_cache_path.read_text(encoding="utf-8"))
        segments = [
            Segment(
                start=float(item["start"]),
                end=float(item["end"]),
                text=item["text"],
                uk_text=item["uk_text"],
                voice=item.get("voice") or "ostap",
                voice_detected=bool(item.get("voice_detected")),
            )
            for item in cached_items
            if has_speakable_text(item.get("uk_text") or "")
        ]
        loaded_voices = any(s.voice_detected for s in segments)
        print(f"[translate] Loaded {len(segments)} cached translated segments (voices_detected={loaded_voices})")

    need_save_json = False
    if not segments:
        loaded_raw = load_raw_client_segments(video_id, max_dur)
        if loaded_raw and loaded_raw[0]:
            segments, src_lang = loaded_raw
            print(f"[translate] Using {len(segments)} client-provided segments ({src_lang})")
        elif video_id.startswith("site_") and video_url and get_groq_keys():
            segments, src_lang = await asyncio.to_thread(
                transcribe_with_groq_sync, video_url, max_dur, from_lang
            )
        else:
            try:
                segments, src_lang = await asyncio.to_thread(
                    fetch_transcript, video_id, max_dur, from_lang
                )
            except Exception as yt_err:
                if get_groq_keys() and (video_url or not video_id.startswith("site_")):
                    target_url = video_url or f"https://www.youtube.com/watch?v={video_id}"
                    print(f"[translate] Transcript fetch failed, trying Groq Whisper fallback for {video_id}")
                    segments, src_lang = await asyncio.to_thread(
                        transcribe_with_groq_sync, target_url, max_dur, from_lang
                    )
                else:
                    raise yt_err
        if not segments:
            _save_skip_cache(video_id, "У відео не знайдено мовлення")
            raise FileNotFoundError("У відео не знайдено мовлення")

        if skip_if_uk and (src_lang or "").lower().split("-")[0] == "uk":
            print(f"[translate] Skipping {video_id}: source language is already uk")
            _save_skip_cache(video_id, "Переклад вимкнено для українських відео", only_when_skip_uk=True)
            raise FileNotFoundError("Переклад вимкнено для українських відео")

        await asyncio.to_thread(translate_segments_sync, segments, src_lang)
        need_save_json = True

    if alias == "auto" and not loaded_voices and not DISABLE_SERVER_YTDLP:
        await asyncio.to_thread(detect_segment_voices_sync, video_id, segments, max_dur)
        need_save_json = True

    if need_save_json:
        transcript_cache_path.write_text(
            json.dumps(
                [
                    {
                        "start": round(s.start, 3),
                        "end": round(s.end, 3),
                        "text": s.text,
                        "uk_text": s.uk_text,
                        "voice": s.voice,
                        "voice_detected": s.voice_detected,
                    }
                    for s in segments
                ],
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    segments = [s for s in segments if has_speakable_text(s.uk_text)]
    if not segments:
        _save_skip_cache(video_id, "У відео не знайдено мовлення")
        raise FileNotFoundError("У відео не знайдено мовлення")

    sem = asyncio.Semaphore(TTS_CONCURRENCY)
    with tempfile.TemporaryDirectory(prefix="vot_uk_clips_") as tmp:
        tmp_dir = Path(tmp)
        clip_paths = [tmp_dir / f"seg_{i:04d}.mp3" for i in range(len(segments))]
        await asyncio.gather(
            *(
                synthesize_clip(
                    seg.uk_text,
                    VOICES.get(seg.voice if alias == "auto" else alias, VOICES["ostap"]),
                    path,
                    sem,
                )
                for seg, path in zip(segments, clip_paths)
            )
        )
        dur = await asyncio.to_thread(align_and_mix_sync, segments, clip_paths, cache_path)

    elapsed = time.monotonic() - t0
    print(f"[translate] Done {video_id} ({suffix}): {len(segments)} segs, audio={dur:.1f}s in {elapsed:.1f}s")
    return mp3_name, dur, len(segments), elapsed, False


def _has_server_detected_voices(video_id: str) -> bool:
    for suffix in ("full", "180s"):
        p = CACHE_DIR / f"{video_id}_{suffix}.json"
        if not p.exists():
            continue
        try:
            items = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(items, list) and any(isinstance(x, dict) and x.get("voice_detected") for x in items):
                return True
        except Exception:
            pass
    return False


def schedule_full_background(
    video_id: str,
    alias: str,
    from_lang: str | None = None,
    video_url: str | None = None,
) -> None:
    full_name, full_path, _ = cache_names(video_id, alias, None)
    polina_name, polina_path, _ = cache_names(video_id, "polina", None)
    server_voices = _has_server_detected_voices(video_id)
    need_primary = not (full_path.exists() and full_path.stat().st_size > 1000)
    need_polina = (
        alias == "auto"
        and not server_voices
        and not (polina_path.exists() and polina_path.stat().st_size > 1000)
    )
    if not need_primary and not need_polina:
        return

    task_key = f"{full_name}:chain"
    existing = BACKGROUND_TASKS.get(task_key)
    if existing and not existing.done():
        return

    async def _runner() -> float:
        dur = 0.0
        try:
            if need_primary:
                _name, dur, _cnt, _el, _cached = await build_translation_mp3(
                    video_id, alias, None, from_lang, video_url
                )
            if need_polina:
                # reuses the exact same cached DeepL JSON (0 extra DeepL cost!)
                _pname, pdur, _pcnt, _pel, _pcached = await build_translation_mp3(
                    video_id, "polina", None, from_lang, video_url
                )
                dur = dur or pdur
            return dur
        except Exception as exc:
            print(f"[background] Full build failed for {task_key}: {exc}")
            return dur

    BACKGROUND_TASKS[task_key] = asyncio.create_task(_runner())


async def handle_options(_request: web.Request) -> web.Response:
    return web.Response(status=204, headers=CORS_HEADERS)


async def handle_health(_request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "voices": list(VOICES.keys())}, headers=CORS_HEADERS)


async def handle_status(request: web.Request) -> web.Response:
    raw_id = request.query.get("videoId") or request.query.get("url") or ""
    alias = (request.query.get("voice") or "auto").lower().strip()
    if alias not in VALID_VOICE_MODES:
        alias = "auto"
    try:
        video_id = extract_video_id(raw_id)
    except ValueError as exc:
        return web.json_response({"ready": False, "error": str(exc)}, status=400, headers=CORS_HEADERS)

    full_name, full_path, _ = cache_names(video_id, alias, None)
    polina_name, polina_path, _ = cache_names(video_id, "polina", None)
    base_url = f"{request.scheme}://{request.host}"

    ready = full_path.exists() and full_path.stat().st_size > 1000
    polina_ready = polina_path.exists() and polina_path.stat().st_size > 1000
    server_voices = _has_server_detected_voices(video_id)
    task = BACKGROUND_TASKS.get(f"{full_name}:chain") or BACKGROUND_TASKS.get(full_name)
    running = bool(task and not task.done())

    return web.json_response(
        {
            "ready": ready,
            "url": f"{base_url}/audio/{full_name}" if ready else None,
            "polinaReady": polina_ready,
            "polinaUrl": f"{base_url}/audio/{polina_name}" if polina_ready else None,
            "hasServerVoices": server_voices,
            "translationId": f"uk-{video_id}-{alias}-full" if ready else None,
            "running": running,
        },
        headers=CORS_HEADERS,
    )


async def handle_tts(request: web.Request) -> web.Response:
    text = (request.query.get("text") or "").strip()
    if not text:
        return web.json_response({"error": "Missing 'text' parameter"}, status=400, headers=CORS_HEADERS)

    alias = (request.query.get("voice") or "ostap").lower().strip()
    voice = VOICES.get(alias, alias)
    rate = (request.query.get("rate") or "+12%").strip()

    buf = io.BytesIO()
    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    async for chunk in communicate.stream():
        if chunk.get("type") == "audio":
            buf.write(chunk["data"])

    audio_bytes = buf.getvalue()
    if not audio_bytes:
        return web.json_response({"error": "Empty audio from edge-tts"}, status=502, headers=CORS_HEADERS)

    return web.Response(
        body=audio_bytes,
        content_type="audio/mpeg",
        headers={**CORS_HEADERS, "Cache-Control": "no-store"},
    )


async def handle_translate(request: web.Request) -> web.Response:
    body: dict = {}
    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            return web.json_response(
                {"translated": False, "status": 0, "message": "Invalid JSON body"},
                status=400,
                headers=CORS_HEADERS,
            )

    raw_id = str(body.get("videoId") or request.query.get("videoId") or request.query.get("url") or "")
    video_url_val = str(body.get("videoUrl") or request.query.get("url") or "").strip()
    video_url = video_url_val if video_url_val.startswith("http") else None
    alias = str(body.get("voice") or request.query.get("voice") or "auto").lower().strip()
    if alias not in VALID_VOICE_MODES:
        alias = "auto"
    from_lang_val = str(body.get("fromLang") or request.query.get("fromLang") or "").strip().lower()
    from_lang = from_lang_val or None
    skip_if_uk_raw = body.get("skipIfUk")
    if skip_if_uk_raw is None:
        skip_if_uk_raw = request.query.get("skipIfUk")
    skip_if_uk = str(skip_if_uk_raw).strip().lower() in {"1", "true", "yes"}
    check_cache = request.query.get("checkCache") == "1"

    if skip_if_uk and from_lang and from_lang.split("-")[0] == "uk":
        return web.json_response(
            {"translated": False, "status": 0, "message": "Переклад вимкнено для українських відео"},
            status=200,
            headers=CORS_HEADERS,
        )

    preview_raw = str(body.get("preview") or request.query.get("preview") or "0")
    max_raw = str(body.get("max") or request.query.get("max") or "0")
    try:
        preview_dur = float(preview_raw)
        preview_dur = preview_dur if preview_dur > 0 else None
    except ValueError:
        preview_dur = None
    try:
        max_dur = float(max_raw)
        max_dur = max_dur if max_dur > 0 else None
    except ValueError:
        max_dur = None

    try:
        video_id = extract_video_id(raw_id)
    except ValueError as exc:
        return web.json_response(
            {"translated": False, "status": 0, "message": str(exc)},
            status=400,
            headers=CORS_HEADERS,
        )

    # Save client-fetched YouTube subtitles so the server never hits YouTube from its datacenter IP
    client_segments = body.get("segments")
    if isinstance(client_segments, list) and client_segments:
        save_raw_client_segments(video_id, client_segments, from_lang or "en")

    base_url = f"{request.scheme}://{request.host}"
    full_name, full_path, _ = cache_names(video_id, alias, None)

    # If the full audio is already cached, serve it immediately (and ensure polina builds in background for auto)
    if full_path.exists() and full_path.stat().st_size > 1000:
        print(f"[translate] Cache HIT {full_name}")
        server_voices = _has_server_detected_voices(video_id)
        polina_name, polina_path, _ = cache_names(video_id, "polina", None)
        polina_ready = polina_path.exists() and polina_path.stat().st_size > 1000
        if alias == "auto" and not polina_ready and not server_voices:
            schedule_full_background(video_id, alias, from_lang)
        return web.json_response(
            {
                "translated": True,
                "status": 1,
                "url": f"{base_url}/audio/{full_name}",
                "polinaReady": polina_ready,
                "polinaUrl": f"{base_url}/audio/{polina_name}" if polina_ready else None,
                "hasServerVoices": server_voices,
                "translationId": f"uk-{video_id}-{alias}-full",
                "fullReady": True,
                "message": "cached",
            },
            headers=CORS_HEADERS,
        )

    if check_cache:
        skip_msg = _load_skip_cache(video_id, skip_if_uk)
        if skip_msg:
            return web.json_response({"translated": False, "cached": True, "message": skip_msg}, headers=CORS_HEADERS)
        return web.json_response({"translated": False, "cached": False}, headers=CORS_HEADERS)

    # instant negative cache hit (stops repeated yt-dlp + Groq Whisper calls on silent / already-Ukrainian reels!)
    skip_msg = _load_skip_cache(video_id, skip_if_uk)
    if skip_msg:
        return web.json_response({"translated": False, "status": 0, "message": skip_msg}, status=200, headers=CORS_HEADERS)

    try:
        target_dur = preview_dur if preview_dur else max_dur
        mp3_name, dur, seg_count, elapsed, was_cached = await build_translation_mp3(
            video_id, alias, target_dur, from_lang, video_url, skip_if_uk
        )
        full_ready = target_dur is None

        # short-video fast path: if the transcript ends well before the preview cutoff (e.g. Reels/TikToks/Shorts < 175s), promote straight to full without re-running Groq + DeepL!
        if preview_dur and not full_ready:
            is_complete_short_video = False
            raw_full = load_raw_client_segments(video_id, None)
            if raw_full and raw_full[0] and raw_full[0][-1].end <= preview_dur + 5.0:
                is_complete_short_video = True
            else:
                _, _, preview_json_path = cache_names(video_id, alias, preview_dur)
                if preview_json_path.exists() and dur > 0 and dur <= max(10.0, preview_dur - 8.0):
                    try:
                        p_items = json.loads(preview_json_path.read_text(encoding="utf-8"))
                        if p_items and float(p_items[-1].get("end") or 0) <= preview_dur - 5.0:
                            is_complete_short_video = True
                    except Exception:
                        pass
            if is_complete_short_video:
                import shutil

                src_mp3 = CACHE_DIR / mp3_name
                _, _, preview_json_path = cache_names(video_id, alias, preview_dur)
                _, _, full_json_path = cache_names(video_id, alias, None)
                if preview_json_path.exists() and not full_json_path.exists():
                    shutil.copy2(preview_json_path, full_json_path)
                if src_mp3.exists() and not full_path.exists():
                    shutil.copy2(src_mp3, full_path)
                mp3_name = full_name
                full_ready = True

        server_voices = _has_server_detected_voices(video_id)
        # Kick off full background generation while the user starts watching the preview!
        if preview_dur and not full_ready:
            schedule_full_background(video_id, alias, from_lang, video_url)
        elif alias == "auto" and full_ready and not server_voices:
            # still build polina in background for YouTube short videos without server diarization
            schedule_full_background(video_id, alias, from_lang, video_url)

        return web.json_response(
            {
                "translated": True,
                "status": 1,
                "url": f"{base_url}/audio/{mp3_name}",
                "translationId": f"uk-{video_id}-{alias}-{'preview' if preview_dur else 'full'}",
                "duration": round(dur, 2),
                "segments": seg_count,
                "elapsed": round(elapsed, 2),
                "fullReady": full_ready,
                "hasServerVoices": server_voices,
                "message": "cached" if was_cached else "",
            },
            headers=CORS_HEADERS,
        )
    except FileNotFoundError as exc:
        return web.json_response(
            {"translated": False, "status": 0, "message": str(exc) or "У відео не знайдено мовлення"},
            status=200,
            headers=CORS_HEADERS,
        )
    except Exception as exc:
        print(f"[translate] Failed {video_id}: {exc}")
        err_text = str(exc)
        if "yt-dlp" in err_text or "blocking requests from your IP" in err_text:
            err_text = (
                "Не вдалося отримати субтитри/аудіо на сервері (YouTube блокує IP Oracle). "
                "Онови скрипт до останньої версії та переконайся, що у відео є субтитри (CC)."
            )
        return web.json_response(
            {"translated": False, "status": 0, "message": err_text},
            status=500,
            headers=CORS_HEADERS,
        )


async def handle_audio(request: web.Request) -> web.StreamResponse:
    filename = request.match_info["filename"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+\.mp3", filename):
        return web.Response(status=400, headers=CORS_HEADERS)

    file_path = CACHE_DIR / filename
    if not file_path.exists():
        return web.Response(status=404, headers=CORS_HEADERS)

    resp = web.FileResponse(
        path=file_path,
        headers={
            **CORS_HEADERS,
            "Content-Type": "audio/mpeg",
            "Accept-Ranges": "bytes",
        },
    )
    return resp


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_route("OPTIONS", "/{tail:.*}", handle_options)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/status", handle_status)
    app.router.add_get("/tts", handle_tts)
    app.router.add_get("/translate", handle_translate)
    app.router.add_post("/translate", handle_translate)
    app.router.add_get("/audio/{filename}", handle_audio)
    return app


if __name__ == "__main__":
    host = os.environ.get("VOT_UK_HOST", "127.0.0.1")
    port = int(os.environ.get("VOT_UK_PORT", "8787"))
    print(f"VOT-UK backend listening on http://{host}:{port}")
    web.run_app(create_app(), host=host, port=port, print=None)
