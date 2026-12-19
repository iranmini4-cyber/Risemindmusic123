"""Radio Javan catalogue adapter.

This adapter uses the community-maintained radiojavanapi wrapper. It is not
an official Radio Javan SDK. Only HTTPS catalogue/share links and HLS stream
URLs on Radio Javan media domains are accepted. Audio is streamed directly;
this module does not download or cache song files.
"""
import re
from urllib.parse import quote, urlsplit


class RadioJavanError(RuntimeError):
    """Raised when Radio Javan search or track resolution fails."""


def _text(value, maximum=300):
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return ""
    return str(value).strip()[:maximum]


def _field(item, *names):
    for name in names:
        if isinstance(item, dict):
            value = item.get(name)
        else:
            value = getattr(item, name, None)
        if value is not None and value != "":
            return value
    return None


def _url_text(value):
    """Convert strings and Pydantic v2 URL objects to plain text safely."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()[:2048]
    try:
        rendered = str(value).strip()
    except Exception:
        return ""
    # Structured values are not URLs; they will also fail host validation,
    # but avoid turning dict/list metadata into accidental display strings.
    if not rendered or rendered.startswith(("{", "[", "<")):
        return ""
    return rendered[:2048]


def _safe_https_url(value, allowed_domains):
    value = _url_text(value)
    if not value:
        return ""
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower().rstrip(".")
        if (
            parts.scheme.lower() != "https"
            or not host
            or parts.username
            or parts.password
            or parts.port is not None
            or parts.fragment
            or not any(host == domain or host.endswith("." + domain)
                       for domain in allowed_domains)
        ):
            return ""
        return value
    except ValueError:
        return ""


_SHARE_DOMAINS = ("radiojavan.com",)
_STREAM_DOMAINS = ("mediacon-rj.app", "radiojavan.com", "rjapp.cc")
_IMAGE_DOMAINS = ("radiojavan.com", "mediacon-rj.app", "rjapp.cc")


def _normalise_song(song):
    raw_id = _field(song, "id")
    track_id = _text(raw_id, 40)
    if not track_id.isdigit():
        return None

    title = _text(_field(song, "name", "title"), 160)
    artist = _text(_field(song, "artist", "artist_name"), 160)
    try:
        duration = max(0, int(float(_field(song, "duration") or 0)))
    except (TypeError, ValueError, OverflowError):
        duration = 0

    share_url = _safe_https_url(_field(song, "share_link", "shareurl", "url"), _SHARE_DOMAINS)
    if not share_url:
        permlink = _text(_field(song, "permlink"), 180)
        if permlink and re.fullmatch(r"[A-Za-z0-9._()%-]+", permlink):
            share_url = "https://play.radiojavan.com/song/" + quote(permlink, safe="._()-%")

    stream_url = ""
    for field in ("hls_link", "hq_hls", "lq_hls"):
        stream_url = _safe_https_url(_field(song, field), _STREAM_DOMAINS)
        if stream_url:
            break

    # Radio Javan models expose a direct HQ/LQ audio URL as well as (sometimes)
    # an HLS playlist. A direct, trusted audio URL is also usable by FFmpeg/PyTgCalls.
    download_url = _safe_https_url(
        _field(song, "hq_link", "lq_link", "link", "mp3_link", "download_link"),
        _STREAM_DOMAINS,
    )
    if not stream_url:
        stream_url = download_url

    thumbnail = _safe_https_url(
        _field(song, "thumbnail", "photo_player", "photo"),
        _IMAGE_DOMAINS,
    )
    if not title or not artist or not share_url:
        return None

    return {
        "id": track_id,
        "title": title,
        "artist": artist,
        "duration": duration,
        "shareurl": share_url,
        "stream_url": stream_url,
        "download_url": download_url,
        "thumbnail": thumbnail,
        "playback_available": bool(stream_url),
        "download_available": bool(download_url),
    }


def _new_client():
    try:
        from radiojavanapi import Client
    except ImportError as exc:
        raise RadioJavanError(
            "The radiojavanapi dependency is not installed."
        ) from exc
    try:
        return Client()
    except Exception as exc:
        raise RadioJavanError("Could not initialise the Radio Javan client.") from exc


def _items(value):
    """Return a safe list from a list-like model field."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    try:
        return list(value)
    except TypeError:
        return []


def _candidate_id(candidate):
    value = _text(_field(candidate, "id"), 40)
    return value if value.isdigit() else ""


def search_tracks(query, limit=5):
    """Search tracks and, when needed, expand matched artist names to songs.

    Radio Javan's SearchResults separates matching songs from matching
    artist_names. Searching an artist can return the artist name without
    including that artist's songs in SearchResults.songs.
    """
    query = " ".join(_text(query, 100).split())
    if not query:
        return []
    limit = max(1, min(int(limit), 10))
    client = _new_client()
    try:
        result = client.search(query)
        candidates = _items(_field(result, "songs"))

        # Some artist-name searches produce no song rows, only artist_names.
        # Resolve the exact Radio Javan artist model and merge its song IDs.
        artist_names = _items(_field(result, "artist_names"))
        if len(candidates) < limit and artist_names:
            seen_artists = set()
            for artist_name in artist_names[:5]:
                name = _text(artist_name, 160)
                if not name or name.casefold() in seen_artists:
                    continue
                seen_artists.add(name.casefold())
                try:
                    artist = client.get_artist_by_name(name)
                except Exception:
                    # One unavailable artist must not discard other matches.
                    continue
                candidates.extend(_items(_field(artist, "songs")))

        tracks = []
        seen_tracks = set()
        for candidate in candidates:
            track_id = _candidate_id(candidate)
            if not track_id or track_id in seen_tracks:
                continue
            seen_tracks.add(track_id)
            try:
                song = client.get_song_by_id(int(track_id))
                item = _normalise_song(song)
            except Exception:
                # A stale search hit must not abort the other results.
                continue
            if item:
                tracks.append(item)
            if len(tracks) >= limit:
                break
        return tracks
    except RadioJavanError:
        raise
    except Exception as exc:
        raise RadioJavanError("Radio Javan search request failed.") from exc


def fetch_track(track_id):
    """Resolve a song again immediately before streaming it."""
    track_id = _text(track_id, 40)
    if not track_id.isdigit():
        raise RadioJavanError("Invalid Radio Javan track ID.")
    client = _new_client()
    try:
        song = client.get_song_by_id(int(track_id))
    except Exception as exc:
        raise RadioJavanError("Radio Javan could not resolve this track.") from exc
    item = _normalise_song(song)
    if not item or item["id"] != track_id:
        raise RadioJavanError("Radio Javan returned invalid track metadata.")
    if not item["stream_url"]:
        raise RadioJavanError("This Radio Javan track has no supported audio stream URL.")
    return item


def fetch_download_track(track_id):
    """Resolve a song only when a trusted direct audio file URL is available."""
    track_id = _text(track_id, 40)
    if not track_id.isdigit():
        raise RadioJavanError("Invalid Radio Javan track ID.")
    client = _new_client()
    try:
        song = client.get_song_by_id(int(track_id))
    except Exception as exc:
        raise RadioJavanError("Radio Javan could not resolve this track.") from exc
    item = _normalise_song(song)
    if not item or item["id"] != track_id:
        raise RadioJavanError("Radio Javan returned invalid track metadata.")
    if not item["download_url"]:
        raise RadioJavanError("This Radio Javan track has no trusted direct audio file URL.")
    return item
