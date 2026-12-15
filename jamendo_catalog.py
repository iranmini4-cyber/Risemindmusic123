"""Jamendo API adapter with conservative Creative Commons checks."""
import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

API_BASE = "https://api.jamendo.com/v3.0"
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
_ALLOWED_LICENSES = (
    "creativecommons.org/licenses/by/3.0/",
    "creativecommons.org/licenses/by/4.0/",
    "creativecommons.org/licenses/by-sa/3.0/",
    "creativecommons.org/licenses/by-sa/4.0/",
    "creativecommons.org/publicdomain/zero/1.0/",
)


class JamendoError(RuntimeError):
    pass


def _client_id():
    value = os.getenv("JAMENDO_CLIENT_ID", "").strip()
    if not value:
        raise JamendoError("JAMENDO_CLIENT_ID is not configured.")
    return value


def license_allows_playback(license_url):
    value = (license_url or "").strip().lower().replace("http://", "https://")
    return any(value.startswith("https://" + prefix) for prefix in _ALLOWED_LICENSES)


def file_delivery_is_enabled():
    return os.getenv("JAMENDO_FILE_DELIVERY_APPROVED", "").strip().lower() in {"1", "true", "yes", "on"}


def _normalise_track(item):
    license_url = (item.get("license_ccurl") or "").strip()
    try:
        duration = int(item.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    return {
        "id": str(item.get("id") or "").strip(),
        "title": (item.get("name") or "").strip()[:160],
        "artist": (item.get("artist_name") or "").strip()[:160],
        "duration": duration,
        "audio": (item.get("audio") or "").strip(),
        "audiodownload": (item.get("audiodownload") or "").strip(),
        "audiodownload_allowed": item.get("audiodownload_allowed") is True,
        "license_url": license_url,
        "shareurl": (item.get("shareurl") or item.get("shorturl") or "").strip(),
        "playback_allowed": license_allows_playback(license_url) and bool((item.get("audio") or "").strip()),
    }


def can_download_track(track):
    return bool(track) and track.get("playback_allowed") is True and track.get("audiodownload_allowed") is True and file_delivery_is_enabled()


def license_label(track):
    url = (track or {}).get("license_url", "").lower()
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
    headers = payload.get("headers") or {}
    if headers.get("status") != "success":
        raise JamendoError(headers.get("error_message") or "Jamendo API request failed.")
    return payload.get("results") or []


def search_tracks(query, limit=5):
    query = " ".join((query or "").split())[:100]
    if not query:
        return []
    results = _api_get("tracks", {
        "search": query,
        "limit": str(max(1, min(int(limit), 10))),
        "type": "single albumtrack",
        "include": "licenses",
        "audioformat": "mp32",
        "audiodlformat": "mp32",
    })
    tracks = [_normalise_track(item) for item in results]
    return [item for item in tracks if item["id"].isdigit() and item["title"] and item["playback_allowed"]]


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
    if not track["playback_allowed"]:
        raise JamendoError("This track does not have an accepted streaming licence.")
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
    except (OSError, URLError, TimeoutError):
        target.unlink(missing_ok=True)
        raise JamendoError("Could not download the authorised audio file.") from None
    if total <= 0:
        target.unlink(missing_ok=True)
        raise JamendoError("Jamendo returned an empty audio file.")
    return track, target
