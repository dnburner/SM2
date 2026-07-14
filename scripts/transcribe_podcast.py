#!/usr/bin/env python3
"""
Transcribe a podcast (or any audio/video) from a URL.

Downloads audio with yt-dlp (works with YouTube, podcast episode pages,
direct .mp3/.wav/.m4a links, etc.) and transcribes it locally with
faster-whisper. No API key required.

Usage:
    python transcribe_podcast.py "https://example.com/episode123"
    python transcribe_podcast.py "https://youtu.be/xyz" --model small --language en
    python transcribe_podcast.py "https://example.com/ep.mp3" --outdir out --keep-audio

Install dependencies:
    pip install faster-whisper yt-dlp
    # yt-dlp also needs ffmpeg installed on your system (e.g. `brew install ffmpeg`
    # or `apt install ffmpeg`).
"""

import argparse
import json
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path


def resolve_apple_podcasts_url(url: str) -> str:
    """Apple Podcasts pages aren't playable media links, so resolve them to
    the actual episode audio file via the iTunes lookup API + the show's
    RSS feed."""
    show_match = re.search(r"/id(\d+)", url)
    if not show_match:
        return url

    episode_match = re.search(r"[?&]i=(\d+)", url)
    if episode_match:
        episode_id = episode_match.group(1)
        lookup_url = f"https://itunes.apple.com/lookup?id={episode_id}&entity=podcastEpisode"
        with urllib.request.urlopen(lookup_url, timeout=15) as resp:
            data = json.load(resp)
        for result in data.get("results", []):
            if result.get("episodeUrl"):
                return result["episodeUrl"]

    # No episode id (or lookup failed) - fall back to the latest episode
    # in the show's RSS feed.
    show_id = show_match.group(1)
    lookup_url = f"https://itunes.apple.com/lookup?id={show_id}&entity=podcast"
    with urllib.request.urlopen(lookup_url, timeout=15) as resp:
        data = json.load(resp)

    feed_url = next(
        (r["feedUrl"] for r in data.get("results", []) if r.get("feedUrl")), None
    )
    if not feed_url:
        return url

    with urllib.request.urlopen(feed_url, timeout=15) as resp:
        feed_xml = resp.read()
    root = ET.fromstring(feed_xml)
    item = root.find("./channel/item")
    if item is not None:
        enclosure = item.find("enclosure")
        if enclosure is not None and enclosure.get("url"):
            return enclosure.get("url")

    return url


def download_audio(url: str, workdir: Path) -> Path:
    import yt_dlp

    if "podcasts.apple.com" in url or "itunes.apple.com" in url:
        resolved = resolve_apple_podcasts_url(url)
        if resolved != url:
            print(f"Resolved Apple Podcasts link to audio file: {resolved}")
            url = resolved

    outtmpl = str(workdir / "%(title).200s.%(ext)s")
    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": outtmpl,
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ],
        "noplaylist": True,
        "quiet": False,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        filename = ydl.prepare_filename(info)

    # after FFmpegExtractAudio, the extension changes to mp3
    audio_path = Path(filename).with_suffix(".mp3")
    if not audio_path.exists():
        # fall back to searching workdir for the newest file
        candidates = sorted(workdir.glob("*.mp3"), key=lambda p: p.stat().st_mtime)
        if not candidates:
            raise FileNotFoundError("Could not locate downloaded audio file.")
        audio_path = candidates[-1]

    return audio_path


def transcribe(audio_path: Path, model_size: str, language: str | None):
    from faster_whisper import WhisperModel

    print(f"Loading Whisper model '{model_size}'...")
    model = WhisperModel(model_size, device="auto", compute_type="auto")

    print(f"Transcribing {audio_path.name} ...")
    segments, info = model.transcribe(
        str(audio_path),
        language=language,
        vad_filter=True,
    )

    print(
        f"Detected language: {info.language} "
        f"(probability {info.language_probability:.2f})"
    )

    return list(segments)


def format_timestamp(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    hh, ms = divmod(ms, 3600_000)
    mm, ms = divmod(ms, 60_000)
    ss, ms = divmod(ms, 1000)
    return f"{hh:02d}:{mm:02d}:{ss:02d},{ms:03d}"


def write_txt(segments, out_path: Path):
    with out_path.open("w", encoding="utf-8") as f:
        for seg in segments:
            f.write(seg.text.strip() + "\n")


def write_srt(segments, out_path: Path):
    with out_path.open("w", encoding="utf-8") as f:
        for i, seg in enumerate(segments, start=1):
            f.write(f"{i}\n")
            f.write(
                f"{format_timestamp(seg.start)} --> {format_timestamp(seg.end)}\n"
            )
            f.write(seg.text.strip() + "\n\n")


def main():
    parser = argparse.ArgumentParser(description="Transcribe a podcast from a URL.")
    parser.add_argument("url", help="Link to the podcast episode / audio / video")
    parser.add_argument(
        "--model",
        default="base",
        choices=["tiny", "base", "small", "medium", "large-v3"],
        help="Whisper model size (default: base). Larger = more accurate, slower.",
    )
    parser.add_argument(
        "--language",
        default=None,
        help="Force a language code (e.g. 'en'). Default: auto-detect.",
    )
    parser.add_argument(
        "--outdir",
        default="transcripts",
        help="Directory to write output files to (default: ./transcripts)",
    )
    parser.add_argument(
        "--keep-audio",
        action="store_true",
        help="Keep the downloaded audio file instead of deleting it.",
    )
    args = parser.parse_args()

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    try:
        audio_path = download_audio(args.url, outdir)
    except Exception as e:
        print(f"Failed to download audio: {e}", file=sys.stderr)
        sys.exit(1)

    try:
        segments = transcribe(audio_path, args.model, args.language)
    except Exception as e:
        print(f"Failed to transcribe audio: {e}", file=sys.stderr)
        sys.exit(1)

    stem = audio_path.stem
    txt_path = outdir / f"{stem}.txt"
    srt_path = outdir / f"{stem}.srt"
    write_txt(segments, txt_path)
    write_srt(segments, srt_path)

    if not args.keep_audio:
        audio_path.unlink(missing_ok=True)

    print("\nDone!")
    print(f"  Transcript (text): {txt_path}")
    print(f"  Transcript (SRT subtitles): {srt_path}")


if __name__ == "__main__":
    main()
