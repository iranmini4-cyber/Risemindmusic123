"""Jamendo API adapter with conservative Creative Commons checks."""
import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
import unicodedata
from urllib.request import Request, urlopen

API_BASE = "https://api.jamendo.com/v3.0"
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
_ALLOWED_LICENSE_PATHS = {
    "/licenses/by/2.0/",
    "/licenses/by/2.5/",
    "/licenses/by/3.0/",
    "/licenses/by/4.0/",
    "/licenses/by-sa/2.0/",
    "/licenses/by-sa/2.5/",
    "/licenses/by-sa/3.0/",
    "/licenses/by-sa/4.0/",
    "/publicdomain/zero/1.0/",
}


class JamendoError(RuntimeError):
    pass


def _client_id():
    value = os.getenv("JAMENDO_CLIENT_ID", "").strip()
    if not value:
        raise JamendoError("JAMENDO_CLIENT_ID is not configured.")
    return value


def _clean_text(value, max_length=None):
    """Return bounded text only; never call string methods on arbitrary API values."""
    if not isinstance(value, str):
        return ""
    cleaned = value.strip()
    return cleaned[:max_length] if max_length is not None else cleaned


def _search_key(value):
    """Normalise names for strict, language-tolerant title/artist matching."""
    if not isinstance(value, str):
        return ""
    value = unicodedata.normalize("NFKC", value).casefold()
    value = value.translate(str.maketrans({
        "ي": "ی", "ى": "ی", "ك": "ک", "ۀ": "ه", "ة": "ه",
    }))
    chars = []
    for char in value:
        if unicodedata.category(char) in {"Mn", "Me", "Cf"}:
            continue
        chars.append(char if char.isalnum() or char == "_" else " ")
    return " ".join("".join(chars).split())


def _matches_search_query(query, title, artist):
    """Reject broad Jamendo tag/similar-artist hits unless the name really matches."""
    wanted = _search_key(query)
    if not wanted:
        return False

    title_key = _search_key(title)
    artist_key = _search_key(artist)
    wanted_tokens = set(wanted.split())
    title_tokens = set(title_key.split())
    artist_tokens = set(artist_key.split())

    # A one-word lookup must match a complete word in the title or artist,
    # not merely a genre tag or a similar artist returned by Jamendo.
    if len(wanted_tokens) == 1:
        token = next(iter(wanted_tokens))
        return token in title_tokens or token in artist_tokens

    # Multi-word queries can appear as a phrase in either field, or as all
    # their words across the combined title and artist metadata.
    return (
        wanted in title_key
        or wanted in artist_key
        or wanted_tokens.issubset(title_tokens | artist_tokens)
    )


def _https_url(value):
    """Accept stream URLs only from Jamendo's official storage host family."""
    try:
        parts = urlsplit(_clean_text(value))
        host = (parts.hostname or "").lower()
        official_storage = (
            host == "storage.jamendo.com"
            or host.endswith(".storage.jamendo.com")
        )
        return (
            parts.scheme.lower() == "https"
            and official_storage
            and not parts.username
            and not parts.password
            and parts.port is None
        )
    except ValueError:
        return False


def _track_page_url(value, track_id):
    """Keep only a direct Jamendo page for this track; otherwise use its canonical URL."""
    if not str(track_id).isdigit():
        return ""
    canonical = f"https://www.jamendo.com/track/{track_id}"
    try:
        parts = urlsplit(_clean_text(value))
        host = (parts.hostname or "").lower()
        path = parts.path.rstrip("/")
        expected_path = f"/track/{track_id}"
        if (
            parts.scheme.lower() == "https"
            and host in {"jamendo.com", "www.jamendo.com"}
            and not parts.username
            and not parts.password
            and parts.port is None
            and not parts.query
            and not parts.fragment
            and (path == expected_path or path.startswith(expected_path + "/"))
        ):
            return value.strip()
    except ValueError:
        pass
    return canonical


def license_allows_playback(license_url):
    """Accept only exact CC BY, CC BY-SA or CC0 licence URLs on the CC domain."""
    try:
        value = _clean_text(license_url)
        parts = urlsplit(value)
        if parts.scheme.lower() == "http":
            parts = parts._replace(scheme="https")
        return (
            parts.scheme.lower() == "https"
            and parts.hostname == "creativecommons.org"
            and not parts.username
            and not parts.password
            and parts.port is None
            and not parts.query
            and not parts.fragment
            and (parts.path.rstrip("/") + "/") in _ALLOWED_LICENSE_PATHS
        )
    except ValueError:
        return False


def file_delivery_is_enabled():
    return os.getenv("JAMENDO_FILE_DELIVERY_APPROVED", "").strip().lower() in {"1", "true", "yes", "on"}


def _normalise_track(item):
    if not isinstance(item, dict):
        item = {}
    raw_track_id = item.get("id")
    track_id = (
        str(raw_track_id).strip()
        if isinstance(raw_track_id, (str, int)) and not isinstance(raw_track_id, bool)
        else ""
    )
    license_url = _clean_text(item.get("license_ccurl"))
    audio = _clean_text(item.get("audio"))
    artist = _clean_text(item.get("artist_name"), 160)
    title = _clean_text(item.get("name"), 160)
    download_url = _clean_text(item.get("audiodownload"))
    try:
        duration = int(item.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    return {
        "id": track_id,
        "title": title,
        "artist": artist,
        "duration": max(0, duration),
        "audio": audio if _https_url(audio) else "",
        "audiodownload": download_url,
        "audiodownload_allowed": item.get("audiodownload_allowed") is True,
        "license_url": license_url,
        "shareurl": _track_page_url(item.get("shareurl") or item.get("shorturl"), track_id),
        "playback_allowed": license_allows_playback(license_url) and _https_url(audio),
    }


def can_download_track(track):
    return (
        isinstance(track, dict)
        and track.get("playback_allowed") is True
        and track.get("audiodownload_allowed") is True
        and file_delivery_is_enabled()
    )


def license_label(track):
    url = _clean_text((track or {}).get("license_url")).lower()
    if "publicdomain/zero" in url:
        return "CC0"
    if "by-sa" in url:
        return "CC BY-SA"
    if "licenses/by/" in url:
        return "CC BY"
    return "مجوز نامشخص"


def _api_get(endpoint, params):
    query = dict(params)
    query.update({"client_id": _client_id(), "format": "json"})
    request = Request(
        f"{API_BASE}/{endpoint}/?{urlencode(query)}",
        headers={"User-Agent": "NavaMusic/1.0 (Telegram music bot)"},
    )
    try:
        with urlopen(request, timeout=12) as response:
            payload = json.loads(response.read(2_000_000).decode("utf-8"))
    except HTTPError as exc:
        raise JamendoError(f"Jamendo API returned HTTP {exc.code}.") from None
    except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
        raise JamendoError("Jamendo API could not be reached or parsed.") from None
    if not isinstance(payload, dict):
        raise JamendoError("Jamendo API returned an invalid response.")
    headers = payload.get("headers")
    if not isinstance(headers, dict) or headers.get("status") != "success":
        message = headers.get("error_message") if isinstance(headers, dict) else None
        raise JamendoError(message or "Jamendo API request failed.")
    results = payload.get("results") or []
    if not isinstance(results, list):
        raise JamendoError("Jamendo API returned an invalid track list.")
    return [item for item in results if isinstance(item, dict)]


def search_tracks_page(query, limit=5, offset=0):
    """Return one page of playable tracks and the raw Jamendo offset to continue from.

    We scan more raw API results than we display because many tracks may use
    NC/ND licences that this app intentionally does not accept.
    """
    query = " ".join((query or "").split())[:100]
    if not query:
        return [], max(0, int(offset or 0)), False

    display_limit = max(1, min(int(limit), 10))
    raw_limit = 200
    start = max(0, min(int(offset), 50000))
    results = _api_get("tracks", {
        # Jamendo's free-text search also matches tags and similar artists.
        # Keep its relevance order, then enforce title/artist name matching below.
        "search": query,
        "order": "relevance",
        "limit": str(raw_limit),
        "offset": str(start),
        "type": "single albumtrack",
        "include": "licenses",
        "audioformat": "mp32",
        "audiodlformat": "mp32",
    })

    tracks = []
    consumed = 0
    for index, raw_item in enumerate(results, start=1):
        consumed = index
        item = _normalise_track(raw_item)
        if (
            item["id"].isdigit()
            and item["title"]
            and item["artist"]
            and item["shareurl"]
            and item["playback_allowed"]
            and _matches_search_query(query, item["title"], item["artist"])
        ):
            tracks.append(item)
            if len(tracks) >= display_limit:
                break

    next_offset = start + consumed
    has_more = consumed < len(results) or len(results) == raw_limit
    return tracks, next_offset, has_more


def search_tracks(query, limit=5, offset=0):
    """Backward-compatible list-only search helper."""
    tracks, _next_offset, _has_more = search_tracks_page(query, limit, offset)
    return tracks


def fetch_track(track_id):
    track_id = str(track_id or "").strip()
    if not track_id.isdigit():
        raise JamendoError("Invalid Jamendo track ID.")
    results = _api_get("tracks", {
        "id": track_id,
        "limit": "1",
        "include": "licenses",
        "audioformat": "mp32",
        "audiodlformat": "mp32",
    })
    if not results:
        raise JamendoError("Jamendo track was not found or is no longer available.")
    track = _normalise_track(results[0])
    if track["id"] != track_id:
        raise JamendoError("Jamendo returned a different track than requested.")
    if not track["playback_allowed"]:
        raise JamendoError("This track does not have an accepted streaming licence.")
    if not track["artist"] or not track["shareurl"]:
        raise JamendoError("Jamendo did not provide the required artist attribution or track backlink.")
    return track


def download_track_file(track_id, destination):
    track = fetch_track(track_id)
    if not can_download_track(track):
        raise JamendoError("File delivery is disabled or this artist has not enabled downloads.")
    params = urlencode({
        "client_id": _client_id(),
        "id": str(track_id),
        "action": "download",
        "audioformat": "mp32",
    })
    request = Request(
        f"{API_BASE}/tracks/file/?{params}",
        headers={"User-Agent": "NavaMusic/1.0 (Telegram music bot)"},
    )
    target = Path(destination)
    total = 0
    try:
        with urlopen(request, timeout=25) as response, target.open("wb") as output:
            length = response.headers.get("Content-Length")
            if length and int(length) > MAX_DOWNLOAD_BYTES:
                raise JamendoError("Track is larger than the bot's 50 MB file limit.")
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise JamendoError("Track exceeded the bot's 50 MB file limit.")
                output.write(chunk)
    except JamendoError:
        target.unlink(missing_ok=True)
        raise
    except HTTPError as exc:
        target.unlink(missing_ok=True)
        raise JamendoError(f"Jamendo refused the file request (HTTP {exc.code}).") from None
    except (OSError, URLError, TimeoutError, ValueError):
        target.unlink(missing_ok=True)
        raise JamendoError("Could not download the authorised audio file.") from None
    if total <= 0:
        target.unlink(missing_ok=True)
        raise JamendoError("Jamendo returned an empty audio file.")
    return track, target
