"""Audio lookup, duration-aware match selection, FFmpeg MP3 conversion, and ID3 tagging."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import re
import shutil
import tempfile
import threading
from typing import Any, Callable

from .spotify_meta import (
    SpotifyLinkError,
    TrackMetadata,
    fetch_thumbnail_bytes,
    fetch_track_metadata,
)

_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_MULTISPACE_RE = re.compile(r"\s+")
_WORD_RE = re.compile(r"[a-z0-9]+")
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *{f"COM{i}" for i in range(1, 10)},
    *{f"LPT{i}" for i in range(1, 10)},
}
_UNDESIRED_KEYWORDS = (
    "tutorial",
    "how to",
    "reaction",
    "karaoke",
    "instrumental",
    "cover",
    "slowed",
    "reverb",
    "sped up",
    "nightcore",
    "8d",
    "1 hour",
    "10 hours",
    "loop",
    "remix",
    "live",
    "acoustic",
    "mashup",
    "piano",
    "guitar",
    "clean version",
)


class ConversionStage(str, Enum):
    """Lifecycle stages reported to the CLI."""

    RESOLVING = "resolving"
    SEARCHING = "searching"
    DOWNLOADING = "downloading"
    CONVERTING = "converting"
    TAGGING = "tagging"
    DONE = "done"
    CANCELLED = "cancelled"
    ERROR = "error"


@dataclass(frozen=True)
class ProgressEvent:
    """Thread-safe progress payload emitted from the converter worker."""

    stage: ConversionStage
    percent: float | None
    message: str
    detail: str = ""
    track: TrackMetadata | None = None
    thumbnail_bytes: bytes | None = None
    output_path: Path | None = None


class ConversionCancelled(Exception):
    """Raised internally when the user cancels an active conversion."""


def sanitize_filename(name: str, max_len: int = 120) -> str:
    """Convert a track display name into a safe Windows filename stem."""
    cleaned = _INVALID_FILENAME_RE.sub(" ", name or "")
    cleaned = _MULTISPACE_RE.sub(" ", cleaned).strip(" .")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    if not cleaned:
        return "Spotify Track"
    if cleaned.upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"{cleaned}_track"
    return cleaned


def resolve_unique_mp3_path(output_dir: Path, stem: str, max_attempts: int = 999) -> Path:
    """Return a non-colliding .mp3 path inside output_dir."""
    safe_stem = sanitize_filename(stem)
    candidate = output_dir / f"{safe_stem}.mp3"
    if not candidate.exists():
        return candidate
    for index in range(2, max_attempts + 2):
        candidate = output_dir / f"{safe_stem} ({index}).mp3"
        if not candidate.exists():
            return candidate
    raise OSError("Could not allocate a unique filename in the destination folder.")


def format_bytes(num_bytes: float | None) -> str:
    """Format byte counts into a compact human-readable string."""
    if num_bytes is None or num_bytes < 0:
        return ""
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} GB"


def resolve_ffmpeg_path() -> str:
    """Locate ffmpeg from PATH or the bundled imageio-ffmpeg package."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg

    try:
        import imageio_ffmpeg  # type: ignore[import-untyped]

        bundled = imageio_ffmpeg.get_ffmpeg_exe()
        if bundled and Path(bundled).is_file():
            return bundled
    except Exception as exc:
        raise RuntimeError(
            "FFmpeg was not found on PATH and imageio-ffmpeg could not provide a binary."
        ) from exc

    raise RuntimeError(
        "FFmpeg is required to convert audio to MP3. Install imageio-ffmpeg or add ffmpeg to PATH."
    )


def _tokenize(text: str) -> set[str]:
    return set(_WORD_RE.findall((text or "").lower()))


def score_audio_candidate(entry: dict[str, Any], track: TrackMetadata) -> float:
    """Rank a YouTube search entry by how closely it matches the Spotify track."""
    if not isinstance(entry, dict):
        return -1e9
    if entry.get("is_live") or entry.get("live_status") == "is_live":
        return -1e9

    cand_title = str(entry.get("title") or "").lower()
    cand_channel = str(entry.get("channel") or entry.get("uploader") or "").lower()
    cand_text = f"{cand_title} {cand_channel}"
    cand_tokens = _tokenize(cand_text)

    track_title_lower = track.title.lower()
    track_artist_lower = track.artist.lower()
    track_title_tokens = _tokenize(track.title)
    # Primary artist is first in comma-separated list
    primary_artist = track.artist.split(",")[0].strip() if track.artist else ""
    artist_tokens = _tokenize(primary_artist or track.artist)

    score = 0.0

    # Title overlap
    if track_title_lower and track_title_lower in cand_title:
        score += 45.0
    elif track_title_tokens:
        overlap = len(track_title_tokens & cand_tokens) / len(track_title_tokens)
        score += overlap * 35.0

    # Artist overlap in title or channel
    if primary_artist and primary_artist.lower() in cand_text:
        score += 30.0
    elif artist_tokens:
        overlap = len(artist_tokens & cand_tokens) / len(artist_tokens)
        score += overlap * 22.0

    # Official YouTube Music auto-generated Topic channels and official audio uploads
    if cand_channel.endswith(" - topic"):
        score += 22.0
    elif "official audio" in cand_title:
        score += 16.0
    elif "vevo" in cand_channel or "official" in cand_title:
        score += 8.0

    # Duration matching (strong signal against tutorials, teasers, or extended loops)
    cand_dur = entry.get("duration")
    if isinstance(cand_dur, (int, float)) and cand_dur > 0:
        if track.duration_sec and track.duration_sec > 0:
            diff = abs(float(cand_dur) - float(track.duration_sec))
            if diff <= 3:
                score += 40.0
            elif diff <= 8:
                score += 30.0
            elif diff <= 20:
                score += 15.0
            elif diff <= 45:
                score -= 10.0
            else:
                score -= min(120.0, 25.0 + diff * 0.4)
        elif cand_dur > 900:
            score -= 40.0

    # Penalize undesired variants unless the Spotify track title itself asks for them
    spotify_context = f"{track_title_lower} {track_artist_lower}"
    for kw in _UNDESIRED_KEYWORDS:
        if kw in cand_title and kw not in spotify_context:
            score -= 30.0

    return score


def pick_best_audio_candidate(
    entries: list[dict[str, Any]],
    track: TrackMetadata,
) -> dict[str, Any] | None:
    """Choose the highest-scoring non-empty search candidate."""
    valid = [e for e in entries if isinstance(e, dict) and (e.get("webpage_url") or e.get("url") or e.get("id"))]
    if not valid:
        return None
    return max(valid, key=lambda e: score_audio_candidate(e, track))


def _candidate_url(entry: dict[str, Any]) -> str:
    url = entry.get("webpage_url") or entry.get("url")
    if isinstance(url, str) and url.startswith(("http://", "https://")):
        return url
    vid = entry.get("id")
    if isinstance(vid, str) and vid:
        return f"https://www.youtube.com/watch?v={vid}"
    return ""


def _detect_image_mime(image_bytes: bytes) -> str:
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def tag_mp3_file(
    mp3_path: Path,
    track: TrackMetadata,
    cover_bytes: bytes | None = None,
) -> None:
    """Embed title, artist, album, source URL, and cover art as ID3 tags."""
    from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TALB, TIT2, TPE1, WOAS

    try:
        tags = ID3(str(mp3_path))
    except ID3NoHeaderError:
        tags = ID3()

    tags.setall("TIT2", [TIT2(encoding=3, text=track.title)])
    if track.artist:
        tags.setall("TPE1", [TPE1(encoding=3, text=track.artist)])
    if track.album:
        tags.setall("TALB", [TALB(encoding=3, text=track.album)])
    tags.setall("WOAS", [WOAS(url=track.canonical_url)])

    if cover_bytes:
        tags.setall(
            "APIC",
            [
                APIC(
                    encoding=3,
                    mime=_detect_image_mime(cover_bytes),
                    type=3,
                    desc="Cover",
                    data=cover_bytes,
                )
            ],
        )

    tags.save(str(mp3_path), v2_version=3)


class _SilentLogger:
    """Suppresses noisy console output from yt-dlp while capturing errors."""

    def __init__(self) -> None:
        self.last_error: str = ""

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        pass

    def error(self, msg: str) -> None:
        self.last_error = str(msg)


def _check_cancel(cancel_event: threading.Event) -> None:
    if cancel_event.is_set():
        raise ConversionCancelled("Conversion cancelled by user.")


def convert_spotify_to_mp3(
    raw_link: str,
    output_dir: Path,
    on_progress: Callable[[ProgressEvent], None],
    cancel_event: threading.Event,
    bitrate_kbps: int = 192,
) -> Path:
    """Resolve a Spotify track link, select best matching audio, and export a tagged MP3."""
    import yt_dlp  # type: ignore[import-untyped]

    _check_cancel(cancel_event)
    on_progress(
        ProgressEvent(
            stage=ConversionStage.RESOLVING,
            percent=None,
            message="Reading Spotify track info...",
            detail="Validating link and fetching song metadata",
        )
    )

    track = fetch_track_metadata(raw_link)
    _check_cancel(cancel_event)

    cover_bytes = fetch_thumbnail_bytes(track.thumbnail_url)
    _check_cancel(cancel_event)

    on_progress(
        ProgressEvent(
            stage=ConversionStage.SEARCHING,
            percent=10.0,
            message="Finding best audio match...",
            detail=f"Searching for {track.display_name}",
            track=track,
            thumbnail_bytes=cover_bytes,
        )
    )

    ffmpeg_exe = resolve_ffmpeg_path()
    output_dir.mkdir(parents=True, exist_ok=True)

    logger = _SilentLogger()

    # Stage 2: Search top 5 candidates and pick the closest match by title, artist, and duration
    search_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "noplaylist": True,
        "logger": logger,
    }
    try:
        with yt_dlp.YoutubeDL(search_opts) as ydl:
            search_info = ydl.extract_info(f"ytsearch5:{track.search_query}", download=False)
    except Exception as exc:
        if cancel_event.is_set():
            raise ConversionCancelled("Conversion cancelled by user.") from exc
        raise RuntimeError(f"Audio search failed: {logger.last_error or exc}") from exc

    _check_cancel(cancel_event)

    entries = search_info.get("entries") if isinstance(search_info, dict) else None
    best = pick_best_audio_candidate(entries or [], track)
    target_url = _candidate_url(best) if best else ""
    if not target_url:
        raise SpotifyLinkError(
            f"No matching audio source was found for '{track.display_name}'."
        )

    def progress_hook(status_dict: dict[str, Any]) -> None:
        _check_cancel(cancel_event)
        status = status_dict.get("status")
        if status == "downloading":
            downloaded = status_dict.get("downloaded_bytes") or 0
            total = status_dict.get("total_bytes") or status_dict.get("total_bytes_estimate")
            speed = status_dict.get("speed")

            pct: float | None = None
            if total and total > 0:
                ratio = max(0.0, min(1.0, float(downloaded) / float(total)))
                pct = 15.0 + ratio * 67.0

            detail_parts: list[str] = []
            if total and total > 0:
                detail_parts.append(f"{format_bytes(downloaded)} / {format_bytes(total)}")
            elif downloaded > 0:
                detail_parts.append(format_bytes(downloaded))
            if speed and speed > 0:
                detail_parts.append(f"{format_bytes(speed)}/s")

            on_progress(
                ProgressEvent(
                    stage=ConversionStage.DOWNLOADING,
                    percent=pct,
                    message="Downloading audio stream...",
                    detail="  •  ".join(detail_parts) or "Receiving audio data",
                    track=track,
                )
            )
        elif status == "finished":
            on_progress(
                ProgressEvent(
                    stage=ConversionStage.CONVERTING,
                    percent=85.0,
                    message="Converting audio to MP3...",
                    detail=f"Encoding {bitrate_kbps} kbps MP3 with FFmpeg",
                    track=track,
                )
            )

    def postprocessor_hook(status_dict: dict[str, Any]) -> None:
        _check_cancel(cancel_event)
        if status_dict.get("status") == "started":
            on_progress(
                ProgressEvent(
                    stage=ConversionStage.CONVERTING,
                    percent=88.0,
                    message="Converting audio to MP3...",
                    detail=f"Encoding {bitrate_kbps} kbps MP3 with FFmpeg",
                    track=track,
                )
            )

    with tempfile.TemporaryDirectory(prefix="spotifree_") as tmp_name:
        tmp_dir = Path(tmp_name)
        ydl_opts: dict[str, Any] = {
            "format": "bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "logger": logger,
            "ffmpeg_location": ffmpeg_exe,
            "outtmpl": str(tmp_dir / "audio.%(ext)s"),
            "progress_hooks": [progress_hook],
            "postprocessor_hooks": [postprocessor_hook],
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": str(bitrate_kbps),
                }
            ],
        }

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([target_url])
        except ConversionCancelled:
            raise
        except Exception as exc:
            if cancel_event.is_set():
                raise ConversionCancelled("Conversion cancelled by user.") from exc
            err_msg = logger.last_error or str(exc)
            raise RuntimeError(f"Audio download or conversion failed: {err_msg}") from exc

        _check_cancel(cancel_event)

        mp3_candidates = sorted(tmp_dir.glob("*.mp3"))
        if not mp3_candidates:
            raise RuntimeError("Conversion finished without producing an MP3 file.")
        temp_mp3 = mp3_candidates[0]
        if temp_mp3.stat().st_size <= 0:
            raise RuntimeError("Produced MP3 file was empty.")

        on_progress(
            ProgressEvent(
                stage=ConversionStage.TAGGING,
                percent=95.0,
                message="Writing song tags & cover art...",
                detail=track.display_name,
                track=track,
            )
        )

        try:
            tag_mp3_file(temp_mp3, track, cover_bytes)
        except Exception:
            pass

        _check_cancel(cancel_event)

        final_path = resolve_unique_mp3_path(output_dir, track.display_name)
        shutil.move(str(temp_mp3), str(final_path))

    on_progress(
        ProgressEvent(
            stage=ConversionStage.DONE,
            percent=100.0,
            message="MP3 ready!",
            detail=final_path.name,
            track=track,
            output_path=final_path,
        )
    )
    return final_path
