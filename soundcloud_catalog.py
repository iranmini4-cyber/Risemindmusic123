"""Official SoundCloud API adapter for public, playable tracks.

Streams are never extracted from the website. Search and playback use
SoundCloud's registered-app API and only tracks with access=playable.
"""
import base64
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

API_BASE = "https://api.soundcloud.com"
OAUTH_URL = "https://secure.soundcloud.com/oauth/token"
_TOKEN = None
_TOKEN_EXPIRES_AT = 0.0
_SEARCH_CACHE = {}
_CACHE_TTL = 300


class SoundCloudError(RuntimeError):
    pass


def configured():
    return bool(
        os.getenv("SOUNDCLOUD_CLIENT_ID", "").strip()
        and os.getenv("SOUNDCLOUD_CLIENT_SECRET", "").strip()
    )


def _get_token():
    global _TOKEN, _TOKEN_EXPIRES_AT
    now = time.monotonic()
    if _TOKEN and now < _TOKEN_EXPIRES_AT - 90:
        return _TOKEN
    client_id = os.getenv("SOUNDCLOUD_CLIENT_ID", "").strip()
    client_secret = os.getenv("SOUNDCLOUD_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise SoundCloudError("SoundCloud API credentials are not configured.")

    basic = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    body = urlencode({"grant_type": "client_credentials"}).encode("ascii")
    request = Request(
        OAUTH_URL,
        data=body,
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
    )
    try:
        with urlopen(request, timeout=10) as response:
            payload = json.loads(response.read(256_000).decode("utf-8"))
    except HTTPError as exc:
        raise SoundCloudError(f"SoundCloud OAuth returned HTTP {exc.code}.") from None
    except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
        raise SoundCloudError("SoundCloud OAuth request failed.") from None
    token = payload.get("access_token")
    if not token:
        raise SoundCloudError("SoundCloud did not return an access token.")
    _TOKEN = token
    _TOKEN_EXPIRES_AT = now + int(payload.get("expires_in", 3600))
    return _TOKEN


def _api_get(url, token=None):
    request = Request(
        url,
        headers={
            "Authorization": f"OAuth {token or _get_token()}",
            "Accept": "application/json; charset=utf-8",
            "User-Agent": "NavaMusic/1.0",
        },
    )
    try:
        with urlopen(request, timeout=12) as response:
            return json.loads(response.read(2_000_000).decode("utf-8"))
    except HTTPError as exc:
        raise SoundCloudError(f"SoundCloud API returned HTTP {exc.code}.") from None
    except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
        raise SoundCloudError("SoundCloud API request failed.") from None


def _track_id(item):
    return str(item.get("urn") or item.get("id") or "").strip()


def _normalise(item):
    user = item.get("user") or {}
    access = (item.get("access") or "").strip().lower()
    return {
        "id": _track_id(item),
        "title": (item.get("title") or "").strip()[:160],
        "artist": (user.get("username") or item.get("publisher_metadata", {}).get("artist") or "").strip()[:160],
        "permalink_url": (item.get("permalink_url") or "").strip(),
        "access": access,
        "duration": int(item.get("duration") or 0),
        "streamable": access == "playable",
    }


def search_tracks(query, limit=5):
    query = " ".join((query or "").split())[:100]
    if not query:
        return []
    cache_key = query.casefold()
    now = time.monotonic()
    cached = _SEARCH_CACHE.get(cache_key)
    if cached and now - cached[0] < _CACHE_TTL:
        return cached[1]

    params = urlencode({
        "q": query,
        "access": "playable",
        "limit": str(max(1, min(int(limit), 10))),
        "linked_partitioning": "true",
    })
    payload = _api_get(f"{API_BASE}/tracks?{params}")
    items = payload.get("collection", []) if isinstance(payload, dict) else payload
    results = []
    for raw in items:
        item = _normalise(raw)
        if item["id"] and item["title"] and item["streamable"] and item["permalink_url"]:
            results.append(item)
    results = results[:limit]
    _SEARCH_CACHE[cache_key] = (time.monotonic(), results)
    return results


def _resolve_id_path(track_id):
    track_id = str(track_id or "").strip()
    if not track_id or len(track_id) > 160:
        raise SoundCloudError("Invalid SoundCloud track identifier.")
    # SoundCloud's newer API uses URNs; older responses may use numeric IDs.
    return quote(track_id, safe="")


def resolve_track(track_id):
    path_id = _resolve_id_path(track_id)
    item = _api_get(f"{API_BASE}/tracks/{path_id}")
    normalized = _normalise(item)
    if not normalized["streamable"]:
        raise SoundCloudError("This SoundCloud track is not marked playable.")
    if not normalized["title"] or not normalized["permalink_url"]:
        raise SoundCloudError("SoundCloud track metadata is incomplete.")

    token = _get_token()
    stream_endpoint = f"{API_BASE}/tracks/{path_id}/stream"
    request = Request(
        stream_endpoint,
        headers={
            "Authorization": f"OAuth {token}",
            "Accept": "*/*",
            "User-Agent": "NavaMusic/1.0",
        },
    )
    try:
        # urllib follows the API redirect to the signed CDN stream URL. Do not
        # read the media body; PyTgCalls/FFmpeg consumes this final URL.
        with urlopen(request, timeout=12) as response:
            resolved_url = response.geturl()
            content_type = (response.headers.get("Content-Type") or "").lower()
            if "json" in content_type:
                payload = json.loads(response.read(256_000).decode("utf-8"))
                resolved_url = payload.get("url") or payload.get("stream_url") or ""
    except HTTPError as exc:
        raise SoundCloudError(f"SoundCloud stream returned HTTP {exc.code}.") from None
    except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
        raise SoundCloudError("SoundCloud stream could not be resolved.") from None
    if not resolved_url.startswith("https://"):
        raise SoundCloudError("SoundCloud did not return a secure stream URL.")
    normalized["audio"] = resolved_url
    return normalized
