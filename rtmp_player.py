"""Optional, one-way Telegram group-call music broadcaster using RTMP/FFmpeg.

The Telegram call and RTMP credentials are created by a group admin in the
Telegram client. This module only publishes an approved HTTPS audio source.
It never uses a Telegram user session or API_ID/API_HASH.
"""
import asyncio
import re
import subprocess
from collections import deque
from urllib.parse import urlsplit

import imageio_ffmpeg

MAX_QUEUE_PER_CHAT = 25
_KEY_RE = re.compile(r"^[A-Za-z0-9._~:+-]{8,512}$")


class RtmpConfigurationError(ValueError):
    """Raised when Telegram's RTMP publishing credentials are invalid."""


class RtmpPlaybackError(RuntimeError):
    """Raised when an audio stream cannot be started."""


def build_rtmp_publish_url(server_url, stream_key):
    """Validate Telegram's RTMP endpoint and safely join its secret stream key."""
    value = str(server_url or "").strip()
    key = str(stream_key or "").strip()
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower().rstrip(".")
        valid_host = host == "rtmp.t.me" or host.endswith(".rtmp.t.me")
        valid_url = (
            parts.scheme.lower() in {"rtmp", "rtmps"}
            and valid_host
            and bool(parts.path)
            and parts.path.startswith("/")
            and not parts.username
            and not parts.password
            and not parts.query
            and not parts.fragment
            and len(value) <= 1024
        )
    except ValueError:
        valid_url = False

    if not valid_url or not _KEY_RE.fullmatch(key):
        raise RtmpConfigurationError(
            "Use the RTMP server URL and stream key shown by Telegram."
        )
    return value.rstrip("/") + "/" + key


def build_ffmpeg_command(ffmpeg_path, input_url, publish_url):
    """Build an argv list; do not invoke a shell or interpolate user input."""
    source = str(input_url or "").strip()
    try:
        parts = urlsplit(source)
        valid_source = (
            parts.scheme.lower() == "https"
            and bool(parts.hostname)
            and not parts.username
            and not parts.password
            and not parts.fragment
        )
    except ValueError:
        valid_source = False
    if not valid_source:
        raise RtmpPlaybackError("The catalogue did not provide a valid HTTPS audio stream.")

    return [
        str(ffmpeg_path),
        "-hide_banner",
        "-nostats",
        "-loglevel", "error",
        "-nostdin",
        "-re",
        "-rw_timeout", "15000000",
        "-i", source,
        "-vn",
        "-c:a", "aac",
        "-b:a", "128k",
        "-ar", "48000",
        "-ac", "2",
        "-f", "flv",
        str(publish_url),
    ]


def verify_ffmpeg_rtmp_support(ffmpeg_path, publish_url):
    """Fail closed unless the bundled FFmpeg can publish with the URL's protocol."""
    scheme = urlsplit(str(publish_url)).scheme.lower()
    if scheme not in {"rtmp", "rtmps"}:
        raise RtmpConfigurationError("The Telegram publishing URL must use RTMP or RTMPS.")
    try:
        result = subprocess.run(
            [str(ffmpeg_path), "-hide_banner", "-protocols"],
            capture_output=True,
            text=True,
            timeout=12,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RtmpConfigurationError(
            "The bundled FFmpeg binary could not be checked."
        ) from None
    output = (result.stdout or "") + "\\n" + (result.stderr or "")
    output_sections = output.split("Output:", 1)
    if len(output_sections) != 2 or not re.search(
        rf"(?m)^\\s*{re.escape(scheme)}\\s*$", output_sections[1], re.IGNORECASE
    ):
        raise RtmpConfigurationError(
            f"The bundled FFmpeg does not support {scheme.upper()} output."
        )


class RtmpPlayer:
    """One configured Telegram group, one active RTMP publisher, bounded queue."""

    def __init__(self, server_url, stream_key, chat_id, ffmpeg_path=None, verify_ffmpeg=True):
        try:
            self.chat_id = int(chat_id)
        except (TypeError, ValueError):
            raise RtmpConfigurationError("TELEGRAM_RTMP_CHAT_ID must be a numeric group ID.") from None
        if self.chat_id >= 0:
            raise RtmpConfigurationError("TELEGRAM_RTMP_CHAT_ID must be a negative group ID.")

        self._publish_url = build_rtmp_publish_url(server_url, stream_key)
        self._ffmpeg_path = str(ffmpeg_path or imageio_ffmpeg.get_ffmpeg_exe())
        if verify_ffmpeg:
            verify_ffmpeg_rtmp_support(self._ffmpeg_path, self._publish_url)
        self._queue = deque()
        self._process = None
        self._current = None
        self._watch_task = None
        self._lock = asyncio.Lock()
        self._last_error = None

    def is_configured_for(self, chat_id):
        try:
            return int(chat_id) == self.chat_id
        except (TypeError, ValueError):
            return False

    def status(self, chat_id):
        if not self.is_configured_for(chat_id):
            return {"configured": False, "active": False, "current": None, "queued": []}
        process = self._process
        return {
            "configured": True,
            "active": process is not None and process.returncode is None,
            "current": (self._current or {}).get("title") if process is not None else None,
            "queued": [item.get("title", "آهنگ") for item in self._queue],
            "last_error": self._last_error,
        }

    async def enqueue(self, chat_id, item):
        if not self.is_configured_for(chat_id):
            raise RtmpPlaybackError("RTMP streaming is not configured for this group.")
        title = str((item or {}).get("title") or "آهنگ")[:160]
        url = str((item or {}).get("url") or "").strip()
        build_ffmpeg_command(self._ffmpeg_path, url, self._publish_url)

        async with self._lock:
            active_count = 1 if self._process is not None else 0
            if len(self._queue) + active_count >= MAX_QUEUE_PER_CHAT:
                raise OverflowError("The RTMP queue is full.")
            self._queue.append({"title": title, "url": url})
            if self._process is None:
                await self._start_next_locked()
            return self.status(chat_id)

    async def _start_next_locked(self):
        if self._process is not None or not self._queue:
            return self._process is not None

        item = self._queue.popleft()
        command = build_ffmpeg_command(self._ffmpeg_path, item["url"], self._publish_url)
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                # FFmpeg diagnostics can contain the publishing URL/key: never
                # write stderr to host logs.
                stderr=asyncio.subprocess.DEVNULL,
            )
        except (OSError, RuntimeError) as exc:
            self._queue.appendleft(item)
            self._last_error = type(exc).__name__
            raise RtmpPlaybackError(
                "FFmpeg could not start. Check the host and bundled FFmpeg binary."
            ) from None

        self._process = process
        self._current = item
        self._last_error = None
        self._watch_task = asyncio.create_task(self._watch(process))
        return True

    async def _watch(self, process):
        return_code = await process.wait()
        async with self._lock:
            if self._process is not process:
                return
            self._process = None
            self._current = None
            self._watch_task = None
            if return_code:
                self._last_error = f"FFmpeg exit code {return_code}"
            if self._queue:
                try:
                    await self._start_next_locked()
                except RtmpPlaybackError:
                    pass

    async def _terminate_locked(self):
        process = self._process
        self._process = None
        self._current = None
        self._watch_task = None
        if process is None or process.returncode is not None:
            return
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()

    async def skip(self, chat_id):
        if not self.is_configured_for(chat_id):
            return False
        async with self._lock:
            await self._terminate_locked()
            return await self._start_next_locked()

    async def stop(self, chat_id):
        if not self.is_configured_for(chat_id):
            return False
        async with self._lock:
            self._queue.clear()
            had_process = self._process is not None
            await self._terminate_locked()
            self._last_error = None
            return had_process
