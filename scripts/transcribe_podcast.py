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
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path


def _item_title_and_date(item):
    title_el = item.find("title")
    pubdate_el = item.find("pubDate")
    pub_date = None
    if pubdate_el is not None and pubdate_el.text:
        try:
            pub_date = parsedate_to_datetime(pubdate_el.text).strftime("%Y-%m-%d")
        except ValueError:
            pub_date = None
    return (title_el.text if title_el is not None else None), pub_date


def resolve_apple_podcasts_url(url: str):
    """Apple Podcasts pages aren't playable media links, so resolve them to
    the actual episode audio file via the iTunes lookup API + the show's
    RSS feed. Returns (audio_url, metadata_dict_or_None)."""
    show_match = re.search(r"/id(\d+)", url)
    if not show_match:
        return url, None
    show_id = show_match.group(1)

    episode_match = re.search(r"[?&]i=(\d+)", url)
    episode_title_hint = None
    episode_pub_date_hint = None

    if episode_match:
        episode_id = episode_match.group(1)
        lookup_url = f"https://itunes.apple.com/lookup?id={episode_id}&entity=podcastEpisode"
        with urllib.request.urlopen(lookup_url, timeout=15) as resp:
            data = json.load(resp)
        for result in data.get("results", []):
            if result.get("wrapperType") != "podcastEpisode":
                continue
            if result.get("episodeUrl"):
                meta = {
                    "title": result.get("trackName"),
                    "show": result.get("collectionName"),
                    "pub_date": (result.get("releaseDate") or "")[:10] or None,
                }
                return result["episodeUrl"], meta
            # Apple didn't give us a direct audio URL for this episode (common
            # for non-Apple-hosted shows) - remember its title/date so we can
            # find the matching item in the RSS feed below, instead of
            # silently falling through to "grab the latest episode."
            episode_title_hint = result.get("trackName")
            episode_pub_date_hint = (result.get("releaseDate") or "")[:10] or None
            break

    lookup_url = f"https://itunes.apple.com/lookup?id={show_id}&entity=podcast"
    with urllib.request.urlopen(lookup_url, timeout=15) as resp:
        data = json.load(resp)

    show_result = next(
        (r for r in data.get("results", []) if r.get("feedUrl")), None
    )
    if not show_result:
        return url, None

    with urllib.request.urlopen(show_result["feedUrl"], timeout=15) as resp:
        feed_xml = resp.read()
    root = ET.fromstring(feed_xml)
    items = root.findall("./channel/item")

    target_item = None
    if episode_title_hint:
        for item in items:
            title, _ = _item_title_and_date(item)
            if title and title.strip().lower() == episode_title_hint.strip().lower():
                target_item = item
                break
        if target_item is None and episode_pub_date_hint:
            for item in items:
                _, pub_date = _item_title_and_date(item)
                if pub_date == episode_pub_date_hint:
                    target_item = item
                    break
        if target_item is None:
            # A specific episode was requested but we can't confirm which
            # feed item it is - return unresolved rather than silently
            # transcribing the wrong (latest) episode.
            return url, None
    elif not episode_match:
        # No episode specified at all - use the latest episode.
        target_item = items[0] if items else None

    if target_item is None:
        return url, None

    enclosure = target_item.find("enclosure")
    if enclosure is not None and enclosure.get("url"):
        title, pub_date = _item_title_and_date(target_item)
        meta = {
            "title": title or episode_title_hint,
            "show": show_result.get("collectionName"),
            "pub_date": pub_date or episode_pub_date_hint,
        }
        return enclosure.get("url"), meta

    return url, None


def _format_upload_date(upload_date):
    if not upload_date or len(upload_date) != 8:
        return None
    return f"{upload_date[0:4]}-{upload_date[4:6]}-{upload_date[6:8]}"


def download_audio(url: str, workdir: Path):
    import yt_dlp
    from yt_dlp.utils import DownloadError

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

    def run_ydl(target_url):
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target_url, download=True)
            return info, ydl.prepare_filename(info)

    is_apple_podcasts = "podcasts.apple.com" in url or "itunes.apple.com" in url
    apple_meta = None
    resolved_url = url

    if is_apple_podcasts:
        # yt-dlp has native Apple Podcasts support and correctly scopes to
        # the exact episode id in the URL, so prefer it - it's more likely
        # to stay correct as Apple's site changes than our own scraping.
        try:
            info, filename = run_ydl(url)
        except DownloadError as e:
            print(f"yt-dlp's native Apple Podcasts handling failed ({e}); "
                  f"falling back to iTunes lookup + RSS resolver...")
            resolved_url, apple_meta = resolve_apple_podcasts_url(url)
            if resolved_url == url:
                raise
            print(f"Resolved Apple Podcasts link to audio file: {resolved_url}")
            info, filename = run_ydl(resolved_url)
    else:
        info, filename = run_ydl(url)

    # after FFmpegExtractAudio, the extension changes to mp3
    audio_path = Path(filename).with_suffix(".mp3")
    if not audio_path.exists():
        # fall back to searching workdir for the newest file
        candidates = sorted(workdir.glob("*.mp3"), key=lambda p: p.stat().st_mtime)
        if not candidates:
            raise FileNotFoundError("Could not locate downloaded audio file.")
        audio_path = candidates[-1]

    meta = {
        "title": (apple_meta or {}).get("title") or info.get("title") or audio_path.stem,
        "show": (apple_meta or {}).get("show") or info.get("uploader"),
        "pub_date": (apple_meta or {}).get("pub_date") or _format_upload_date(info.get("upload_date")),
        "source_url": resolved_url,
    }
    return audio_path, meta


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


def slugify(text: str, max_len: int = 80) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return text[:max_len].strip("-") or "episode"


def build_paragraphs(segments, max_gap: float = 2.0, sentences_per_para: int = 6):
    """Group whisper's per-utterance segments into readable paragraphs
    instead of one choppy line per segment."""
    paragraphs = []
    current = []
    prev_end = None
    for seg in segments:
        text = seg.text.strip()
        if not text:
            continue
        if prev_end is not None and (seg.start - prev_end) > max_gap and current:
            paragraphs.append(" ".join(current))
            current = []
        current.append(text)
        if len(current) >= sentences_per_para:
            paragraphs.append(" ".join(current))
            current = []
        prev_end = seg.end
    if current:
        paragraphs.append(" ".join(current))
    return paragraphs


def write_markdown(segments, out_path: Path, meta: dict):
    header_lines = [f"# {meta['title']}"]
    if meta.get("show"):
        header_lines.append(f"**Show:** {meta['show']}")
    if meta.get("pub_date"):
        header_lines.append(f"**Published:** {meta['pub_date']}")
    header_lines.append(f"**Source:** {meta['source_url']}")
    header = "\n".join(header_lines)

    body = "\n\n".join(build_paragraphs(segments))

    out_path.write_text(header + "\n\n---\n\n" + body + "\n", encoding="utf-8")


def write_srt(segments, out_path: Path):
    with out_path.open("w", encoding="utf-8") as f:
        for i, seg in enumerate(segments, start=1):
            f.write(f"{i}\n")
            f.write(
                f"{format_timestamp(seg.start)} --> {format_timestamp(seg.end)}\n"
            )
            f.write(seg.text.strip() + "\n\n")


def update_index(outdir: Path, meta: dict, base_name: str):
    index_path = outdir / "README.md"
    existing_entries = []
    if index_path.exists():
        for line in index_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("- "):
                existing_entries.append(line)

    pub_date = meta.get("pub_date")
    entry = f"- **{pub_date or 'unknown date'}** — [{meta['title']}]({base_name}.md) ([srt]({base_name}.srt))"
    if meta.get("show"):
        entry += f" — *{meta['show']}*"

    existing_entries.append(entry)
    # sort newest-first by the bolded date at the start of each line;
    # entries with an unknown date sort last.
    date_re = re.compile(r"^- \*\*(\d{4}-\d{2}-\d{2}|unknown date)\*\*")

    def sort_key(line):
        m = date_re.match(line)
        date_str = m.group(1) if m else ""
        return date_str if date_str != "unknown date" else ""

    existing_entries.sort(key=sort_key, reverse=True)

    lines = ["# Podcast Transcripts", "", "Auto-generated index, newest first.", ""]
    lines.extend(existing_entries)

    index_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def unique_base_name(outdir: Path, base_name: str) -> str:
    if not (outdir / f"{base_name}.md").exists():
        return base_name
    i = 2
    while (outdir / f"{base_name}-{i}.md").exists():
        i += 1
    return f"{base_name}-{i}"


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
        audio_path, meta = download_audio(args.url, outdir)
    except Exception as e:
        print(f"Failed to download audio: {e}", file=sys.stderr)
        sys.exit(1)

    try:
        segments = transcribe(audio_path, args.model, args.language)
    except Exception as e:
        print(f"Failed to transcribe audio: {e}", file=sys.stderr)
        sys.exit(1)

    date_prefix = meta["pub_date"] or datetime.now().strftime("%Y-%m-%d")
    slug = slugify(meta["title"] or audio_path.stem)
    base_name = unique_base_name(outdir, f"{date_prefix}-{slug}")

    md_path = outdir / f"{base_name}.md"
    srt_path = outdir / f"{base_name}.srt"
    write_markdown(segments, md_path, meta)
    write_srt(segments, srt_path)
    update_index(outdir, meta, base_name)

    if not args.keep_audio:
        audio_path.unlink(missing_ok=True)

    print("\nDone!")
    print(f"  Transcript (markdown, for LLMs): {md_path}")
    print(f"  Transcript (SRT subtitles): {srt_path}")
    print(f"  Index: {outdir / 'README.md'}")


if __name__ == "__main__":
    main()
