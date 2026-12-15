"""Online music catalog links and optional approved Spotify Business API search.

Spotify's Personal API tier is intentionally not used for a public multi-user bot.
Set SPOTIFY_API_TIER=business only after Spotify approves the integration for Business access.
"""
import asyncio
import base64
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


_TOKEN = None
_TOKEN_EXPIRES_AT = 0.0
_SEARCH_CACHE = {}
_CACHE_TTL_SECONDS = 300


class SpotifyAPIError(Exception):
    def __init__(self, status, message="", retry_after=None):
        super().__init__(message or "Spotify API request failed")
        self.status = status
        self.retry_after = retry_after


def spotify_api_enabled():
    """Only enable server API calls for an approved Business-tier integration."""
    return (
        os.getenv("SPOTIFY_API_TIER", "").strip().lower() == "business"
        and bool(os.getenv("SPOTIFY_CLIENT_ID", "").strip())
        and bool(os.getenv("SPOTIFY_CLIENT_SECRET", "").strip())
    )


def spotify_search_url(query):
    return "https://open.spotify.com/search/" + quote((query or "").strip(), safe="")


def beeptunes_search_url(query):
    # Beeptunes has no verified public search API; link to a site-scoped web search.
    phrase = (query or "").strip().replace('"', " ")
    search = f'site:beeptunes.ca OR site:beeptunes.com "{phrase}"'
    return "https://www.google.com/search?" + urlencode({"q": search})


def parse_spotify_tracks(payload):
    """Convert Spotify's response into the small, safe subset shown in Telegram."""
    items = payload.get("tracks", {}).get("items", [])
    results = []
    for item in items:
        external_urls = item.get("external_urls") or {}
        link = external_urls.get("spotify")
        title = (item.get("name") or "").strip()
        artists = [
            (artist.get("name") or "").strip()
            for artist in item.get("artists", [])
            if (artist.get("name") or "").strip()
        ]
        album = ((item.get("album") or {}).get("name") or "").strip()
        if not title or not link:
            continue
        results.append({
            "title": title[:100],
            "artists": ", ".join(artists)[:120],
            "album": album[:100],
            "url": link,
        })
    return results[:5]


def _request_json(url, data=None, headers=None):
    request = Request(url, data=data, headers=headers or {})
    try:
        with urlopen(request, timeout=8) as response:
            return json.loads(response.read(1_000_000).decode("utf-8"))
    except HTTPError as exc:
        body = exc.read(4096).decode("utf-8", errors="replace")
        retry_after = exc.headers.get("Retry-After")
        raise SpotifyAPIError(
            exc.code,
            "Spotify returned an HTTP error",
            retry_after=retry_after,
        ) from None
    except URLError as exc:
        raise SpotifyAPIError(0, "Spotify network connection failed") from None
    except (TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
        raise SpotifyAPIError(0, "Spotify response could not be read") from None


def _get_access_token():
    global _TOKEN, _TOKEN_EXPIRES_AT

    now = time.monotonic()
    if _TOKEN and now < _TOKEN_EXPIRES_AT - 60:
        return _TOKEN

    client_id = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
    client_secret = os.getenv("SPOTIFY_CLIENT_SECRET", "").strip()
    credentials = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode("ascii")
    body = urlencode({"grant_type": "client_credentials"}).encode("ascii")
    payload = _request_json(
        "https://accounts.spotify.com/api/token",
        data=body,
        headers={
            "Authorization": f"Basic {credentials}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    token = payload.get("access_token")
    if not token:
        raise SpotifyAPIError(0, "Spotify did not return an access token")
    _TOKEN = token
    _TOKEN_EXPIRES_AT = now + int(payload.get("expires_in", 3600))
    return _TOKEN


def _search_spotify_sync(query):
    global _TOKEN, _TOKEN_EXPIRES_AT

    market = os.getenv("SPOTIFY_MARKET", "US").strip().upper() or "US"
    cache_key = (query.casefold(), market)
    cached = _SEARCH_CACHE.get(cache_key)
    now = time.monotonic()
    if cached and now - cached[0] < _CACHE_TTL_SECONDS:
        return cached[1]

    params = urlencode({
        "q": query,
        "type": "track",
        "limit": "5",
        "market": market,
    })
    for attempt in range(2):
        token = _get_access_token()
        try:
            payload = _request_json(
                "https://api.spotify.com/v1/search?" + params,
                headers={"Authorization": f"Bearer {token}"},
            )
            results = parse_spotify_tracks(payload)
            _SEARCH_CACHE[cache_key] = (time.monotonic(), results)
            return results
        except SpotifyAPIError as exc:
            if exc.status == 401 and attempt == 0:
                _TOKEN = None
                _TOKEN_EXPIRES_AT = 0.0
                continue
            raise
    return []


async def search_spotify_tracks(query):
    """Return (items, status); statuses: ok, disabled, rate_limited, error."""
    if not spotify_api_enabled():
        return [], "disabled"
    normalized = " ".join((query or "").split())[:100]
    if not normalized:
        return [], "ok"
    try:
        return await asyncio.to_thread(_search_spotify_sync, normalized), "ok"
    except SpotifyAPIError as exc:
        if exc.status == 429:
            return [], "rate_limited"
        return [], "error"
    except Exception:
        return [], "error"
