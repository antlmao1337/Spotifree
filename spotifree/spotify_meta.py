"""Spotify track link validation and public metadata resolution."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_TRACK_ID_RE = re.compile(r"^[A-Za-z0-9]{15,32}$")
_UNSUPPORTED_KINDS = {"album", "playlist", "artist", "episode", "show", "user", "collection"}
_NEXT_DATA_RE = re.compile(
    r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_GENERIC_SHELL_TITLES = {
    "spotify",
    "spotify - web player",
    "spotify – web player",
    "spotify - web player: music for everyone",
    "spotify – web player: music for everyone",
    "web player",
}


class SpotifyLinkError(ValueError):
    """Raised when a Spotify URL is invalid, unsupported, or cannot be resolved."""


@dataclass(frozen=True)
class TrackMetadata:
    """Resolved public metadata for a Spotify track."""

    track_id: str
    canonical_url: str
    title: str
    artist: str = ""
    album: str = ""
    thumbnail_url: str | None = None
    duration_sec: int | None = None

    @property
    def display_name(self) -> str:
        if self.artist:
            return f"{self.artist} - {self.title}"
        return self.title

    @property
    def search_query(self) -> str:
        if self.artist:
            return f"{self.artist} - {self.title} audio"
        return f"{self.title} audio"


def _is_generic_shell_title(title: str) -> bool:
    normalized = re.sub(r"\s+", " ", (title or "").strip().lower())
    if not normalized:
        return True
    if normalized in _GENERIC_SHELL_TITLES:
        return True
    if normalized.startswith("spotify") and "web player" in normalized:
        return True
    return False


def parse_spotify_track_url(raw_input: str) -> tuple[str, str]:
    """Validate a Spotify track URL or URI and return (track_id, canonical_url)."""
    text = (raw_input or "").strip().strip('"').strip("'")
    if not text:
        raise SpotifyLinkError("Please paste a Spotify song link first.")

    if text.lower().startswith("spotify:"):
        parts = text.split(":")
        if len(parts) >= 3:
            kind = parts[1].lower()
            ident = parts[2].strip()
            if kind != "track":
                raise SpotifyLinkError(
                    f"Only single Spotify song links are supported (got a Spotify {kind} URI)."
                )
            if not _TRACK_ID_RE.match(ident):
                raise SpotifyLinkError("That Spotify track URI does not contain a valid track ID.")
            return ident, f"https://open.spotify.com/track/{ident}"
        raise SpotifyLinkError("That does not look like a valid Spotify URI.")

    if text.startswith("open.spotify.com/") or text.startswith("play.spotify.com/"):
        text = "https://" + text

    parsed = urlparse(text)
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]

    if host not in {"open.spotify.com", "play.spotify.com"}:
        raise SpotifyLinkError(
            "Please enter a valid Spotify track link (open.spotify.com/track/...)."
        )

    segments = [seg for seg in parsed.path.split("/") if seg]
    while segments and (segments[0].lower().startswith("intl-") or segments[0].lower() == "embed"):
        segments.pop(0)

    if len(segments) < 2:
        raise SpotifyLinkError("Could not find a track ID in that Spotify URL.")

    kind = segments[0].lower()
    ident = segments[1].strip()

    if kind in _UNSUPPORTED_KINDS:
        raise SpotifyLinkError(
            f"Only single Spotify song links are supported (received a {kind} link)."
        )
    if kind != "track":
        raise SpotifyLinkError("Please paste a Spotify song link (open.spotify.com/track/...).")
    if not _TRACK_ID_RE.match(ident):
        raise SpotifyLinkError("The track ID in that Spotify link looks invalid.")

    return ident, f"https://open.spotify.com/track/{ident}"


def parse_oembed_payload(payload: dict[str, Any]) -> tuple[str, str | None]:
    """Extract (title, thumbnail_url) from a Spotify oEmbed JSON object."""
    title = str(payload.get("title") or "").strip()
    if _is_generic_shell_title(title):
        title = ""
    thumb = payload.get("thumbnail_url")
    thumb_str = str(thumb).strip() if isinstance(thumb, str) and thumb.strip() else None
    return title, thumb_str


def parse_spotify_embed_html(html_text: str) -> dict[str, Any]:
    """Extract track title, artists, duration, and best cover art from Spotify embed HTML."""
    match = _NEXT_DATA_RE.search(html_text or "")
    if not match:
        return {}

    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return {}

    if not isinstance(data, dict):
        return {}

    entity = (
        data.get("props", {})
        .get("pageProps", {})
        .get("state", {})
        .get("data", {})
        .get("entity", {})
    )
    if not isinstance(entity, dict) or not entity:
        return {}

    raw_title = str(entity.get("name") or entity.get("title") or "").strip()
    title = "" if _is_generic_shell_title(raw_title) else raw_title

    artist_names: list[str] = []
    artists = entity.get("artists")
    if isinstance(artists, list):
        for item in artists:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                if name and name not in artist_names:
                    artist_names.append(name)
    artist = ", ".join(artist_names)

    duration_sec: int | None = None
    raw_duration_ms = entity.get("duration")
    if isinstance(raw_duration_ms, (int, float)) and raw_duration_ms > 0:
        duration_sec = int(round(raw_duration_ms / 1000.0))

    thumbnail_url: str | None = None
    visual_identity = entity.get("visualIdentity")
    if isinstance(visual_identity, dict):
        images = visual_identity.get("image")
        if isinstance(images, list):
            valid_images = [
                img for img in images if isinstance(img, dict) and isinstance(img.get("url"), str)
            ]
            if valid_images:
                valid_images.sort(
                    key=lambda img: int(img.get("maxWidth") or img.get("width") or 0),
                    reverse=True,
                )
                thumbnail_url = valid_images[0]["url"].strip() or None

    return {
        "title": title,
        "artist": artist,
        "album": "",
        "thumbnail_url": thumbnail_url,
        "duration_sec": duration_sec,
    }


def _http_get_bytes(url: str, timeout: float, max_bytes: int) -> bytes:
    req = Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            return data[:max_bytes]
        return data


def fetch_track_metadata(raw_input: str, timeout: float = 12.0) -> TrackMetadata:
    """Resolve Spotify track metadata from Spotify's public embed page and oEmbed API."""
    track_id, canonical_url = parse_spotify_track_url(raw_input)

    embed_info: dict[str, Any] = {}
    oembed_title = ""
    oembed_thumb: str | None = None
    errors: list[str] = []

    embed_url = f"https://open.spotify.com/embed/track/{track_id}"
    try:
        raw_embed = _http_get_bytes(embed_url, timeout=timeout, max_bytes=1024 * 1024)
        embed_info = parse_spotify_embed_html(raw_embed.decode("utf-8", errors="replace"))
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        errors.append(f"embed: {exc}")

    # Always use oEmbed as backup when embed didn't provide title or thumbnail
    if not embed_info.get("title") or not embed_info.get("thumbnail_url"):
        oembed_url = f"https://open.spotify.com/oembed?url={quote(canonical_url, safe='')}"
        try:
            raw_oembed = _http_get_bytes(oembed_url, timeout=timeout, max_bytes=256 * 1024)
            payload = json.loads(raw_oembed.decode("utf-8", errors="replace"))
            if isinstance(payload, dict):
                oembed_title, oembed_thumb = parse_oembed_payload(payload)
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            errors.append(f"oEmbed: {exc}")

    title = (embed_info.get("title") or oembed_title or "").strip()
    artist = (embed_info.get("artist") or "").strip()
    album = (embed_info.get("album") or "").strip()
    thumbnail_url = embed_info.get("thumbnail_url") or oembed_thumb
    duration_sec = embed_info.get("duration_sec")

    if _is_generic_shell_title(title):
        detail = "; ".join(errors) if errors else "Spotify returned no track title."
        raise SpotifyLinkError(
            f"Could not read track details from Spotify. Check the link and your connection ({detail})."
        )

    return TrackMetadata(
        track_id=track_id,
        canonical_url=canonical_url,
        title=title,
        artist=artist,
        album=album,
        thumbnail_url=thumbnail_url,
        duration_sec=duration_sec,
    )


def fetch_thumbnail_bytes(
    thumbnail_url: str | None,
    timeout: float = 8.0,
    max_bytes: int = 5 * 1024 * 1024,
) -> bytes | None:
    """Download album cover art bytes safely; returns None if unavailable."""
    if not thumbnail_url:
        return None
    parsed = urlparse(thumbnail_url)
    if parsed.scheme not in {"http", "https"}:
        return None
    try:
        data = _http_get_bytes(thumbnail_url, timeout=timeout, max_bytes=max_bytes)
        return data if data else None
    except (HTTPError, URLError, TimeoutError, OSError):
        return None
