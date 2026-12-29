#!/usr/bin/env python3
"""Minimal prototype: YouTube subtitles -> Ukrainian translation -> Edge TTS MP3.

Usage examples:
  # Quick voice sample (no YouTube needed)
  uv run dub_uk.py --demo

  # Dub first 60 seconds of a YouTube video
  uv run dub_uk.py --url "https://www.youtube.com/watch?v=dQw4w9WgXcQ" --voice ostap --max-duration 60 --out out.mp3
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import edge_tts

VOICES = {
    "ostap": "uk-UA-OstapNeural",
    "polina": "uk-UA-PolinaNeural",
}


@dataclass
class Segment:
    start: float
    end: float
    text: str
    uk_text: str = ""

    @property
    def duration(self) -> float:
        return max(0.05, self.end - self.start)


def extract_video_id(url_or_id: str) -> str:
    value = url_or_id.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
        return value
    patterns = [
        r"(?:v=|/v/|/embed/|youtu\.be/|/shorts/)([A-Za-z0-9_-]{11})",
    ]
    for pattern in patterns:
        match = re.search(pattern, value)
        if match:
            return match.group(1)
    raise ValueError(f"Could not extract YouTube video ID from: {url_or_id}")


def resolve_voice(voice: str) -> str:
    return VOICES.get(voice.lower(), voice)


def fetch_transcript(video_id: str, max_duration: float | None = None) -> list[Segment]:
    from youtube_transcript_api import YouTubeTranscriptApi

    api = YouTubeTranscriptApi()
    try:
        transcript = api.fetch(video_id, languages=["en", "uk", "ru", "de", "fr", "es", "pl"])
        raw_items = list(transcript)
    except Exception:
        transcript_list = api.list(video_id)
        first = next(iter(transcript_list))
        raw_items = list(first.fetch())

    segments: list[Segment] = []
    for item in raw_items:
        start = float(item.start if hasattr(item, "start") else item["start"])
        dur = float(item.duration if hasattr(item, "duration") else item["duration"])
        text = str(item.text if hasattr(item, "text") else item["text"])
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            continue
        if max_duration is not None and start >= max_duration:
            break
        end = start + max(0.2, dur)
        if max_duration is not None:
            end = min(end, max_duration)
        segments.append(Segment(start=start, end=end, text=text))

    return merge_short_segments(segments)


def merge_short_segments(
    segments: list[Segment],
    max_gap: float = 0.8,
    max_merged_duration: float = 8.0,
) -> list[Segment]:
    """Merge tiny subtitle lines into smoother sentences for natural TTS."""
    if not segments:
        return []

    merged: list[Segment] = [segments[0]]
    for seg in segments[1:]:
        prev = merged[-1]
        gap = seg.start - prev.end
        combined_dur = seg.end - prev.start
        ends_sentence = prev.text.endswith((".", "!", "?"))

        if not ends_sentence and gap <= max_gap and combined_dur <= max_merged_duration:
            prev.text = f"{prev.text} {seg.text}".strip()
            prev.end = max(prev.end, seg.end)
        else:
            merged.append(seg)

    return merged


def translate_segments(segments: list[Segment], target_lang: str = "uk") -> list[Segment]:
    from deep_translator import GoogleTranslator, MyMemoryTranslator

    google = GoogleTranslator(source="auto", target=target_lang)
    mymemory = MyMemoryTranslator(
        source="en-US",
        target="uk-UA" if target_lang == "uk" else target_lang,
    )

    texts = [seg.text for seg in segments]
    use_mymemory = False

    # Try Google in one batch first (fast when not rate-limited).
    try:
        translated_all = google.translate_batch(texts)
        if translated_all and len(translated_all) == len(texts):
            for seg, tr in zip(segments, translated_all):
                seg.uk_text = (tr or seg.text).strip()
            return segments
    except Exception as exc:
        print(f"[info] Google Translate unavailable ({str(exc).splitlines()[0][:80]}), switching to MyMemory...")
        use_mymemory = True

    if use_mymemory:
        for seg in segments:
            try:
                tr = mymemory.translate(seg.text)
                seg.uk_text = (tr or seg.text).strip()
            except Exception as exc:
                print(f"[warn] MyMemory failed for '{seg.text[:40]}...': {exc}")
                seg.uk_text = seg.text
    return segments


async def synthesize_text(text: str, voice: str, out_path: Path, rate: str = "+0%") -> None:
    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    await communicate.save(str(out_path))


def probe_duration(media_path: Path) -> float:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(result.stdout.strip())


def build_atempo_chain(speed: float) -> str:
    """FFmpeg atempo accepts values in [0.5, 2.0]; chain if needed."""
    parts: list[str] = []
    remaining = speed
    while remaining > 2.0:
        parts.append("atempo=2.0")
        remaining /= 2.0
    while remaining < 0.5:
        parts.append("atempo=0.5")
        remaining /= 0.5
    parts.append(f"atempo={remaining:.4f}")
    return ",".join(parts)


def align_and_mix(
    segments: list[Segment],
    clip_paths: list[Path],
    out_path: Path,
    max_speed: float = 1.35,
) -> None:
    """Place each synthesized clip at its subtitle start timestamp and export MP3."""
    if not segments:
        raise ValueError("No segments to mix.")

    with tempfile.TemporaryDirectory(prefix="vot_uk_mix_") as tmp:
        tmp_dir = Path(tmp)
        adjusted_clips: list[tuple[Segment, Path]] = []

        for idx, (seg, clip) in enumerate(zip(segments, clip_paths)):
            clip_dur = probe_duration(clip)
            if idx + 1 < len(segments):
                slot_dur = max(0.3, segments[idx + 1].start - seg.start - 0.05)
            else:
                slot_dur = max(seg.duration, clip_dur)

            if clip_dur > slot_dur:
                speed = min(max_speed, clip_dur / slot_dur)
                adjusted = tmp_dir / f"adj_{idx:04d}.wav"
                subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-i",
                        str(clip),
                        "-filter:a",
                        build_atempo_chain(speed),
                        "-ar",
                        "24000",
                        "-ac",
                        "1",
                        str(adjusted),
                    ],
                    capture_output=True,
                    check=True,
                )
                adjusted_clips.append((seg, adjusted))
            else:
                adjusted = tmp_dir / f"adj_{idx:04d}.wav"
                subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-i",
                        str(clip),
                        "-ar",
                        "24000",
                        "-ac",
                        "1",
                        str(adjusted),
                    ],
                    capture_output=True,
                    check=True,
                )
                adjusted_clips.append((seg, adjusted))

        inputs: list[str] = []
        filter_parts: list[str] = []
        mix_labels: list[str] = []

        for idx, (seg, clip) in enumerate(adjusted_clips):
            inputs.extend(["-i", str(clip)])
            delay_ms = max(0, int(round(seg.start * 1000)))
            label = f"a{idx}"
            filter_parts.append(f"[{idx}:a]adelay={delay_ms}|{delay_ms}[{label}]")
            mix_labels.append(f"[{label}]")

        filter_complex = (
            ";".join(filter_parts)
            + f";{''.join(mix_labels)}amix=inputs={len(mix_labels)}:normalize=0:dropout_transition=0[out]"
        )

        out_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                *inputs,
                "-filter_complex",
                filter_complex,
                "-map",
                "[out]",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "128k",
                str(out_path),
            ],
            capture_output=True,
            check=True,
        )


async def run_demo(out_dir: Path) -> None:
    sample_text = (
        "Привіт! Це тестова озвучка українською мовою за допомогою Edge TTS. "
        "Ми перевіряємо, наскільки природно звучить голос для закадрового перекладу відео."
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    for alias, voice in VOICES.items():
        target = out_dir / f"demo_{alias}.mp3"
        print(f"Synthesizing {voice} -> {target}")
        await synthesize_text(sample_text, voice, target)
        dur = probe_duration(target)
        print(f"  done ({dur:.2f}s, {target.stat().st_size} bytes)")


async def run_youtube_dub(
    url: str,
    voice: str,
    out_path: Path,
    max_duration: float | None,
    max_speed: float,
    save_json: Path | None,
) -> None:
    video_id = extract_video_id(url)
    voice_name = resolve_voice(voice)
    print(f"[1/4] Fetching subtitles for {video_id}...")
    segments = fetch_transcript(video_id, max_duration=max_duration)
    if not segments:
        raise RuntimeError("No subtitles found for this video.")
    print(f"      Got {len(segments)} merged segments.")

    print("[2/4] Translating segments to Ukrainian (uk)...")
    translate_segments(segments, target_lang="uk")

    if save_json:
        save_json.parent.mkdir(parents=True, exist_ok=True)
        save_json.write_text(
            json.dumps(
                [
                    {
                        "start": round(s.start, 2),
                        "end": round(s.end, 2),
                        "text": s.text,
                        "uk_text": s.uk_text,
                    }
                    for s in segments
                ],
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    print(f"[3/4] Synthesizing {len(segments)} segments with {voice_name}...")
    with tempfile.TemporaryDirectory(prefix="vot_uk_tts_") as tmp:
        tmp_dir = Path(tmp)
        clip_paths: list[Path] = []
        for idx, seg in enumerate(segments):
            clip = tmp_dir / f"seg_{idx:04d}.mp3"
            print(f"      [{idx + 1}/{len(segments)}] {seg.start:5.1f}s: {seg.uk_text[:65]}")
            await synthesize_text(seg.uk_text, voice_name, clip)
            clip_paths.append(clip)

        print(f"[4/4] Aligning and mixing audio -> {out_path}...")
        align_and_mix(segments, clip_paths, out_path, max_speed=max_speed)

    dur = probe_duration(out_path)
    print(f"Done! Saved {out_path} ({dur:.2f}s, {out_path.stat().st_size} bytes)")


def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="YouTube subtitles -> Ukrainian translation -> Edge TTS MP3 prototype"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--url", help="YouTube video URL or 11-char video ID")
    group.add_argument("--text", help="Direct Ukrainian text to synthesize")
    group.add_argument("--demo", action="store_true", help="Generate sample MP3s for Ostap and Polina")

    parser.add_argument(
        "--voice",
        default="ostap",
        help="Voice alias ('ostap', 'polina') or full Edge TTS voice name (default: ostap)",
    )
    parser.add_argument(
        "--max-duration",
        type=float,
        default=60.0,
        help="Only dub the first N seconds of the video (default: 60; set 0 for full video)",
    )
    parser.add_argument(
        "--max-speed",
        type=float,
        default=1.35,
        help="Max FFmpeg atempo speedup when Ukrainian phrase exceeds slot (default: 1.35)",
    )
    parser.add_argument(
        "--out",
        default="output_uk.mp3",
        help="Output MP3 file path (or directory for --demo)",
    )
    parser.add_argument(
        "--save-json",
        default="",
        help="Optional path to save translated segments as JSON",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main() -> None:
    args = parse_args()
    out_path = Path(args.out)

    if args.demo:
        demo_dir = out_path if out_path.suffix == "" else out_path.parent / "demo_samples"
        asyncio.run(run_demo(demo_dir))
        return

    if args.text:
        voice_name = resolve_voice(args.voice)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        asyncio.run(synthesize_text(args.text, voice_name, out_path))
        print(f"Done! Saved {out_path} ({probe_duration(out_path):.2f}s)")
        return

    max_dur = None if args.max_duration <= 0 else args.max_duration
    save_json = Path(args.save_json) if args.save_json else None
    asyncio.run(
        run_youtube_dub(
            url=args.url,
            voice=args.voice,
            out_path=out_path,
            max_duration=max_dur,
            max_speed=args.max_speed,
            save_json=save_json,
        )
    )


if __name__ == "__main__":
    main()
