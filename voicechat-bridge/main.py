"""MTProto assistant for Nava Music group voice playback.

The Bot API bot emits hidden commands. This user-account client resolves
licensed Jamendo tracks, queues them per group and plays them with PyTgCalls.
"""
import asyncio
import logging
import os
import re
import secrets
import sys
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from pyrogram import Client, filters
from pyrogram import errors as pyrogram_errors
from pyrogram.raw import functions

# PyTgCalls 3.0.1 expects the legacy GroupcallForbidden symbol.
# Kurigram follows Telegram's newer error naming (GroupcallForbidden403);
# expose the compatibility alias before PyTgCalls imports its Pyrogram adapter.
if not hasattr(pyrogram_errors, "GroupcallForbidden"):
    forbidden_error = getattr(pyrogram_errors, "GroupcallForbidden403", None)
    if forbidden_error is None:
        forbidden_error = getattr(pyrogram_errors, "GroupCallForbidden", None)
    if forbidden_error is None:
        raise ImportError(
            "The installed MTProto client does not expose a group-call forbidden error; "
            "install the pinned Kurigram version from voicechat-bridge/requirements.txt."
        )
    pyrogram_errors.GroupcallForbidden = forbidden_error

if not hasattr(pyrogram_errors, "GroupcallInvalid"):
    invalid_error = getattr(pyrogram_errors, "GroupCallInvalid", None)
    if invalid_error is None:
        raise ImportError(
            "The installed MTProto client does not expose GroupcallInvalid; "
            "install the pinned Kurigram version from voicechat-bridge/requirements.txt."
        )
    pyrogram_errors.GroupcallInvalid = invalid_error

from pytgcalls import PyTgCalls, filters as call_filters

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR))
from jamendo_catalog import (  # noqa: E402
    JamendoError,
    can_download_track,
    download_track_file,
    fetch_track,
)
from radiojavan_catalog import (  # noqa: E402
    RadioJavanError,
    fetch_download_track as fetch_radiojavan_download_track,
    fetch_track as fetch_radiojavan_track,
)

API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "NavaMusicOfficialBot").strip().lstrip("@").lower()
JAMENDO_CLIENT_ID = os.getenv("JAMENDO_CLIENT_ID", "").strip()
RADIOJAVAN_FILE_DELIVERY_APPROVED = os.getenv(
    "RADIOJAVAN_FILE_DELIVERY_APPROVED", "0"
).strip().lower() in {"1", "true", "yes", "on"}
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
ALLOWED_CHAT_IDS = {
    int(value.strip())
    for value in os.getenv("ALLOWED_CHAT_IDS", "").split(",")
    if value.strip().lstrip("-").isdigit()
}
MEDIA_DIR = Path(os.getenv("MEDIA_DIR", str(Path.home() / "new-bot-media")))
MEDIA_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("nava-music-voicechat")

if not API_ID or not API_HASH:
    raise SystemExit("Set API_ID and API_HASH from my.telegram.org before starting the companion.")
if not JAMENDO_CLIENT_ID:
    log.warning("JAMENDO_CLIENT_ID is missing; online tracks cannot be resolved.")

# A cloud host can keep the authorised account in memory from a secret
# StringSession. Android/local runs keep the existing file-based session.
STRING_SESSION = os.getenv("STRING_SESSION", "").strip()
if STRING_SESSION:
    client = Client(
        "new_bot_voice",
        api_id=API_ID,
        api_hash=API_HASH,
        session_string=STRING_SESSION,
    )
else:
    client = Client("new_bot_voice", api_id=API_ID, api_hash=API_HASH)
calls = PyTgCalls(client)

MAX_QUEUE_PER_CHAT = 25
playback_queues = defaultdict(deque)
current_tracks = {}
queue_locks = defaultdict(asyncio.Lock)
manual_end_suppression_until = defaultdict(float)
MANUAL_END_SUPPRESSION_SECONDS = 5.0
volume_levels = defaultdict(lambda: 100)
unmuted_volume_levels = defaultdict(lambda: 100)


def trusted_bot_message(message):
    sender = message.from_user
    if sender is None or not sender.is_bot:
        return False
    return (sender.username or "").lower() == BOT_USERNAME


def parse_private_queue_marker(caption):
    """Return (chat_id, queue_id) for a valid private library audio marker."""
    match = re.search(r"#NAVA_PLAY:(-?\d+):(\d+)", caption or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def allowed_chat(chat_id):
    # An empty list means groups are activated dynamically by the trusted Bot API bot.
    return not ALLOWED_CHAT_IDS or chat_id in ALLOWED_CHAT_IDS


def cleanup_item(item):
    if not item:
        return
    path = item.get("path")
    if path:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            log.exception("Could not remove temporary media file %s", path)




async def ensure_voice_chat_exists(chat_id):
    """Create the group call when none is active; reuse an already-running call."""
    peer = await client.resolve_peer(chat_id)
    try:
        await client.invoke(
            functions.phone.CreateGroupCall(
                peer=peer,
                random_id=secrets.randbelow(2**31),
                title="Nava Music",
            )
        )
        log.info("Created voice chat in group %s", chat_id)
        await asyncio.sleep(1)
    except Exception as exc:
        if "GROUPCALL_ALREADY_STARTED" in str(exc).upper():
            log.info("Reusing active voice chat in group %s", chat_id)
            return
        raise RuntimeError(f"Could not create or access the group voice chat: {exc}") from exc


async def start_next_track(chat_id):
    async with queue_locks[chat_id]:
        if current_tracks.get(chat_id):
            return True
        queue = playback_queues[chat_id]
        while queue:
            item = queue.popleft()
            try:
                if item.get("kind") == "jamendo":
                    # Refresh the URL and licence immediately before playback.
                    fresh = await asyncio.to_thread(fetch_track, item["track_id"])
                    item.update({
                        "title": fresh["title"],
                        "artist": fresh["artist"],
                        "duration": fresh["duration"],
                        "license_url": fresh["license_url"],
                        "shareurl": fresh["shareurl"],
                    })
                    source = fresh["audio"]
                elif item.get("kind") == "radiojavan":
                    # Resolve a fresh hosted HLS URL just before streaming.
                    fresh = await asyncio.to_thread(fetch_radiojavan_track, item["track_id"])
                    item.update({
                        "title": fresh["title"],
                        "artist": fresh["artist"],
                        "duration": fresh["duration"],
                        "shareurl": fresh["shareurl"],
                    })
                    source = fresh["stream_url"]
                else:
                    source = item.get("path")
                if not source:
                    raise RuntimeError("The queued media source is empty.")
                await ensure_voice_chat_exists(chat_id)
                current_tracks[chat_id] = item
                await calls.play(chat_id, source)
            except Exception:
                current_tracks.pop(chat_id, None)
                cleanup_item(item)
                log.exception("Could not start queued music in chat %s", chat_id)
                try:
                    await client.send_message(
                        chat_id,
                        "پخش این آهنگ شروع نشد. همراه باید عضو گروه باشد و تماس صوتی فعال یا مجوز ساخت آن را داشته باشد.",
                    )
                except Exception:
                    log.exception("Could not send playback error message")
                continue

            # Playback has started successfully. Announcement failure must not
            # clear the current track or advance the queue.
            title = item.get("title") or "آهنگ"
            artist = item.get("artist") or ""
            artist_text = f" — {artist}" if artist else ""
            announcement = f"🎶 اکنون در ویس‌چت پخش می‌شود: {title}{artist_text}"
            # Keep required Creative Commons attribution for the international fallback.
            # Radio Javan announcements intentionally contain no source label or link.
            if item.get("kind") == "jamendo":
                attribution = []
                if item.get("license_url"):
                    attribution.append(f"مجوز: {item['license_url']}")
                if item.get("shareurl"):
                    attribution.append(item["shareurl"])
                if attribution:
                    announcement += "\n" + "\n".join(attribution)
            try:
                await client.send_message(
                    chat_id,
                    announcement,
                    disable_web_page_preview=True,
                )
            except Exception:
                log.exception("Playback started but its group announcement failed")
            log.info("Started %s in voice chat %s", title, chat_id)
            return True
        current_tracks.pop(chat_id, None)
        return False


pending_queue_ack_tasks = set()


async def send_queue_ack_with_retry(chat_id, queue_id, accepted):
    """Retry delivery acknowledgements; accepted media must not be deleted on ACK loss."""
    marker = "ACK" if accepted else "NACK"
    delay = 2
    while True:
        try:
            await client.send_message(
                BOT_USERNAME,
                f"#NAVA_{marker}:{chat_id}:{queue_id}",
            )
            log.info("Sent %s for saved queue item %s in group %s", marker, queue_id, chat_id)
            return
        except Exception:
            log.exception(
                "Could not send %s for saved queue item %s in group %s; retrying",
                marker,
                queue_id,
                chat_id,
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


def schedule_queue_ack(chat_id, queue_id, accepted):
    """Send an ACK/NACK independently so a temporary network loss does not discard media."""
    task = asyncio.create_task(send_queue_ack_with_retry(chat_id, queue_id, accepted))
    pending_queue_ack_tasks.add(task)
    task.add_done_callback(pending_queue_ack_tasks.discard)


async def request_saved_queue_next(chat_id):
    """Ask the Bot API bot for the next persisted library item in this group."""
    if not allowed_chat(chat_id):
        return
    try:
        await client.send_message(BOT_USERNAME, f"#NAVA_NEXT:{chat_id}")
        log.info("Requested next saved queue item for group %s", chat_id)
    except Exception:
        log.exception("Could not request the saved queue from Nava Music for %s", chat_id)


async def enqueue_item(chat_id, item):
    # Serialize queue mutations so concurrent button clicks cannot exceed the limit
    # or calculate a stale position for the same group.
    async with queue_locks[chat_id]:
        queue = playback_queues[chat_id]
        queue_full = len(queue) >= MAX_QUEUE_PER_CHAT
        if not queue_full:
            queue.append(item)
            position = len(queue) + (1 if current_tracks.get(chat_id) else 0)

    if queue_full:
        cleanup_item(item)
        try:
            await client.send_message(chat_id, "صف پخش پر است؛ بعداً دوباره درخواست بده.")
        except Exception:
            log.exception("Could not report a full playback queue in %s", chat_id)
        return False

    # A user-facing confirmation must never invalidate a file that has already
    # been accepted into the playback queue.
    try:
        await client.send_message(
            chat_id,
            f"✅ به صف پخش اضافه شد: {item.get('title') or 'آهنگ'} (جایگاه {position})",
        )
    except Exception:
        log.exception("Could not announce queued music in %s", chat_id)
    return await start_next_track(chat_id)


async def enqueue_jamendo(chat_id, track_id):
    try:
        item = await asyncio.to_thread(fetch_track, track_id)
    except JamendoError as exc:
        log.warning("Jamendo track %s unavailable: %s", track_id, exc)
        await client.send_message(chat_id, "این قطعه دیگر در کاتالوگ موجود نیست یا مجوز پخش آن تأیید نشد.")
        return
    await enqueue_item(chat_id, {
        "kind": "jamendo",
        "track_id": str(track_id),
        "title": item["title"],
        "artist": item["artist"],
        "duration": item["duration"],
        "license_url": item["license_url"],
        "shareurl": item["shareurl"],
    })


async def enqueue_radiojavan(chat_id, track_id):
    try:
        item = await asyncio.to_thread(fetch_radiojavan_track, track_id)
    except RadioJavanError as exc:
        log.warning("Radio Javan track %s unavailable: %s", track_id, exc)
        await client.send_message(chat_id, "این آهنگ در حال حاضر لینک پخش زندهٔ قابل‌استفاده ندارد.")
        return
    await enqueue_item(chat_id, {
        "kind": "radiojavan",
        "track_id": str(track_id),
        "title": item["title"],
        "artist": item["artist"],
        "duration": item["duration"],
        "shareurl": item["shareurl"],
    })


def download_radiojavan_track_file(track_id, destination):
    """Download only a trusted direct audio URL after the permission flag is enabled."""
    if not RADIOJAVAN_FILE_DELIVERY_APPROVED:
        raise RadioJavanError("Radio Javan file delivery is not enabled.")
    item = fetch_radiojavan_download_track(track_id)
    url = item["download_url"]
    suffix = Path(urlsplit(url).path).suffix.lower()
    if suffix not in {".mp3", ".m4a", ".aac", ".ogg"}:
        suffix = ".m4a"
    target = Path(destination).with_suffix(suffix)
    request = Request(
        url,
        headers={
            "User-Agent": "NavaMusic/1.0 (Telegram audio delivery)",
            "Accept": "audio/*",
        },
    )
    total = 0
    try:
        with urlopen(request, timeout=30) as response, target.open("wb") as output:
            length = response.headers.get("Content-Length")
            if length and int(length) > MAX_DOWNLOAD_BYTES:
                raise RadioJavanError("The audio file exceeds the 50 MB delivery limit.")
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise RadioJavanError("The audio file exceeds the 50 MB delivery limit.")
                output.write(chunk)
    except RadioJavanError:
        target.unlink(missing_ok=True)
        raise
    except HTTPError as exc:
        target.unlink(missing_ok=True)
        raise RadioJavanError(f"Radio Javan refused the audio request (HTTP {exc.code}).") from None
    except (OSError, URLError, TimeoutError, ValueError):
        target.unlink(missing_ok=True)
        raise RadioJavanError("Could not download the authorised audio file.") from None
    if total <= 0:
        target.unlink(missing_ok=True)
        raise RadioJavanError("Radio Javan returned an empty audio file.")
    return item, target


async def deliver_radiojavan_file(chat_id, track_id):
    if not RADIOJAVAN_FILE_DELIVERY_APPROVED:
        await client.send_message(chat_id, "ارسال فایل برای این منبع در تنظیمات فعال نشده است.")
        return
    target = MEDIA_DIR / f"radiojavan-{track_id}-{os.urandom(8).hex()}.m4a"
    actual_path = None
    try:
        item, actual_path = await asyncio.to_thread(
            download_radiojavan_track_file, track_id, target
        )
        await client.send_audio(
            chat_id,
            str(actual_path),
            title=item["title"],
            performer=item["artist"] or None,
            duration=item["duration"] or None,
            caption=f"🎵 {item['title']}\n🎤 {item['artist']}",
        )
        log.info("Delivered Radio Javan audio %s to chat %s", track_id, chat_id)
    except RadioJavanError as exc:
        log.warning("Radio Javan file delivery rejected for %s: %s", track_id, exc)
        await client.send_message(chat_id, "ارسال فایل این آهنگ در حال حاضر مجاز یا ممکن نیست.")
    except Exception:
        log.exception("Radio Javan file delivery failed in %s", chat_id)
        await client.send_message(chat_id, "ارسال فایل ناموفق بود.")
    finally:
        target.unlink(missing_ok=True)
        if actual_path:
            Path(actual_path).unlink(missing_ok=True)


async def deliver_jamendo_file(chat_id, track_id):
    target = MEDIA_DIR / f"jamendo-{track_id}-{os.urandom(8).hex()}.mp3"
    try:
        item, path = await asyncio.to_thread(download_track_file, track_id, target)
        await client.send_audio(
            chat_id,
            str(path),
            title=item["title"],
            performer=item["artist"] or None,
            duration=item["duration"] or None,
            caption=(
                f"🎵 {item['title']}\n"
                f"🎤 {item['artist']}\n"
                f"مجوز: {item['license_url']}\n"
                f"منبع: Jamendo — {item['shareurl']}"
            ),
        )
        log.info("Delivered licensed Jamendo file %s to chat %s", track_id, chat_id)
    except JamendoError as exc:
        log.warning("Jamendo file delivery rejected for %s: %s", track_id, exc)
        await client.send_message(chat_id, "ارسال فایل این آهنگ مجاز یا ممکن نیست.")
    except Exception:
        log.exception("Jamendo file delivery failed in %s", chat_id)
        await client.send_message(chat_id, "ارسال فایل ناموفق بود.")
    finally:
        target.unlink(missing_ok=True)


async def show_queue(chat_id):
    current = current_tracks.get(chat_id)
    queued = list(playback_queues[chat_id])
    lines = ["📡 وضعیت پخش زنده:"]
    if current:
        lines.append("🎶 در حال پخش: " + (current.get("title") or "آهنگ"))
    else:
        lines.append("فعلاً چیزی در ویس‌چت پخش نمی‌شود.")
    if queued:
        lines.append("⏭ صف آنلاین همراه:")
        lines.extend(
            f"{index}. {item.get('title') or 'آهنگ'}"
            for index, item in enumerate(queued, start=1)
        )
    else:
        lines.append("صف آنلاین همراه خالی است.")
    lines.append("صف کتابخانهٔ ذخیره‌شده را پیام جداگانهٔ ربات اصلی نمایش می‌دهد.")
    await client.send_message(chat_id, "\n".join(lines))


async def leave_call_for_manual_transition(chat_id, action):
    # PyTgCalls may emit stream_end asynchronously when leave_call stops a
    # source. Ignore that one late event so it cannot advance a new track.
    manual_end_suppression_until[chat_id] = (
        time.monotonic() + MANUAL_END_SUPPRESSION_SECONDS
    )
    try:
        await calls.leave_call(chat_id)
    except Exception:
        log.exception("Could not leave call while %s in %s", action, chat_id)


async def skip_current(chat_id):
    async with queue_locks[chat_id]:
        current = current_tracks.pop(chat_id, None)
        cleanup_item(current)
        if current:
            await leave_call_for_manual_transition(chat_id, "skipping")
    started = await start_next_track(chat_id)
    if not started:
        await request_saved_queue_next(chat_id)


async def stop_playback(chat_id):
    async with queue_locks[chat_id]:
        queued_items = list(playback_queues[chat_id])
        playback_queues[chat_id].clear()
        for item in queued_items:
            cleanup_item(item)
        current = current_tracks.pop(chat_id, None)
        cleanup_item(current)
        if current:
            await leave_call_for_manual_transition(chat_id, "stopping")


@client.on_message(filters.audio & filters.group)
async def play_marked_audio(_, message):
    if not trusted_bot_message(message) or not allowed_chat(message.chat.id):
        return
    caption = message.caption or ""
    if not re.search(r"#NAVA_PLAY:\d+", caption):
        return

    audio = message.audio
    original_name = Path(audio.file_name or "track.mp3").name
    suffix = Path(original_name).suffix or ".mp3"
    target = MEDIA_DIR / f"chat-{message.chat.id}-message-{message.id}{suffix}"
    try:
        downloaded = await message.download(file_name=str(target))
        if not downloaded:
            raise RuntimeError("Telegram did not return a downloaded file path.")
        await enqueue_item(message.chat.id, {
            "kind": "file",
            "path": str(downloaded),
            "title": audio.title or Path(original_name).stem,
            "artist": audio.performer or "",
        })
    except Exception:
        target.unlink(missing_ok=True)
        log.exception("Could not enqueue local music in %s", message.chat.id)
        await message.reply_text("افزودن فایل به صف پخش ناموفق بود.")


@client.on_message(filters.audio & filters.private)
async def play_private_marked_audio(_, message):
    """Receive library queue audio privately from the trusted Bot API bot."""
    if not trusted_bot_message(message):
        return
    parsed_marker = parse_private_queue_marker(message.caption or "")
    if parsed_marker is None:
        return
    chat_id, queue_id = parsed_marker

    if not allowed_chat(chat_id):
        log.warning("Ignored private queue audio for non-allowlisted group %s", chat_id)
        return

    audio = message.audio
    original_name = Path(audio.file_name or "track.mp3").name
    suffix = Path(original_name).suffix or ".mp3"
    target = MEDIA_DIR / f"private-chat-{chat_id}-message-{message.id}{suffix}"
    try:
        downloaded = await message.download(file_name=str(target))
        if not downloaded:
            raise RuntimeError("Telegram did not return a downloaded file path.")
        accepted = await enqueue_item(chat_id, {
            "kind": "file",
            "path": str(downloaded),
            "title": audio.title or Path(original_name).stem,
            "artist": audio.performer or "",
        })
        schedule_queue_ack(chat_id, queue_id, accepted)
        log.info(
            "Queued private library audio %s for group %s (accepted=%s)",
            queue_id,
            chat_id,
            accepted,
        )
    except Exception:
        target.unlink(missing_ok=True)
        log.exception("Could not enqueue private library audio for group %s", chat_id)
        schedule_queue_ack(chat_id, queue_id, False)


@client.on_message(filters.text & filters.group)
async def handle_marked_control(_, message):
    if not trusted_bot_message(message) or not allowed_chat(message.chat.id):
        return
    text = (message.text or "").strip()
    chat_id = message.chat.id

    play_match = re.fullmatch(r"#NAVA_PLAY:JAMENDO:(\d+)", text)
    if play_match:
        await enqueue_jamendo(chat_id, play_match.group(1))
        return

    radiojavan_match = re.fullmatch(r"#NAVA_PLAY:RADIOJAVAN:(\d+)", text)
    if radiojavan_match:
        await enqueue_radiojavan(chat_id, radiojavan_match.group(1))
        return

    radiojavan_download_match = re.fullmatch(r"#NAVA_DOWNLOAD:RADIOJAVAN:(\d+)", text)
    if radiojavan_download_match:
        await deliver_radiojavan_file(chat_id, radiojavan_download_match.group(1))
        return

    download_match = re.fullmatch(r"#NAVA_DOWNLOAD:JAMENDO:(\d+)", text)
    if download_match:
        await deliver_jamendo_file(chat_id, download_match.group(1))
        return

    match = re.fullmatch(
        r"#NAVA_CTRL:(pause|resume|stop|skip|queue|now|volume:(\d+)|volume_up|volume_down|mute)",
        text,
    )
    if not match:
        return

    command = match.group(1)
    try:
        if command == "pause":
            await calls.pause(chat_id)
        elif command == "resume":
            await calls.resume(chat_id)
        elif command == "stop":
            await stop_playback(chat_id)
        elif command == "skip":
            await skip_current(chat_id)
        elif command in ("queue", "now"):
            await show_queue(chat_id)
        elif command.startswith("volume:"):
            volume = max(0, min(200, int(command.split(":", 1)[1])))
            volume_levels[chat_id] = volume
            if volume > 0:
                unmuted_volume_levels[chat_id] = volume
            await calls.change_volume_call(chat_id, volume)
        elif command in ("volume_up", "volume_down"):
            step = 10 if command == "volume_up" else -10
            volume = max(0, min(200, volume_levels[chat_id] + step))
            volume_levels[chat_id] = volume
            if volume > 0:
                unmuted_volume_levels[chat_id] = volume
            await calls.change_volume_call(chat_id, volume)
            await client.send_message(chat_id, f"🔊 میزان صدا: {volume}%")
        elif command == "mute":
            if volume_levels[chat_id] > 0:
                unmuted_volume_levels[chat_id] = volume_levels[chat_id]
                volume_levels[chat_id] = 0
            else:
                volume_levels[chat_id] = unmuted_volume_levels[chat_id] or 100
            await calls.change_volume_call(chat_id, volume_levels[chat_id])
            await client.send_message(
                chat_id,
                "🔇 صدا قطع شد." if volume_levels[chat_id] == 0 else
                f"🔊 صدا وصل شد: {volume_levels[chat_id]}%",
            )
        log.info("Applied %s in voice chat %s", command, chat_id)
    except Exception:
        log.exception("Voice-chat control failed in %s", chat_id)
        try:
            await message.reply_text("کنترل پخش اجرا نشد؛ وضعیت اتصال و دسترسی ویس‌چت را بررسی کن.")
        except Exception:
            log.exception("Could not send playback error message")


@client.on_message(filters.private & filters.incoming & filters.text)
async def handle_private_bot_instructions(_, message):
    """Accept one-time group invite instructions only from the configured bot."""
    if not trusted_bot_message(message):
        return
    text = (message.text or "").strip()
    join_match = re.fullmatch(r"#NAVA_JOIN:(-?\d+):(https?://\S+)", text)
    if join_match:
        chat_id = int(join_match.group(1))
        invite_link = join_match.group(2)
        if not allowed_chat(chat_id):
            log.warning("Ignored invite for non-allowlisted group %s", chat_id)
            return
        try:
            await client.join_chat(invite_link)
            log.info("Playback account joined group %s using the bot invite", chat_id)
        except Exception as exc:
            if "USER_ALREADY_PARTICIPANT" in str(exc).upper():
                log.info("Playback account was already in group %s", chat_id)
            else:
                log.exception("Could not join group %s from the bot invite", chat_id)
                return
        return

    promoted_match = re.fullmatch(r"#NAVA_PROMOTED:(-?\d+)", text)
    if promoted_match:
        log.info("Bot confirmed voice-chat management permission in group %s", promoted_match.group(1))


@calls.on_update(call_filters.stream_end())
async def on_stream_end(_, update):
    chat_id = update.chat_id
    async with queue_locks[chat_id]:
        suppress_until = manual_end_suppression_until.get(chat_id, 0.0)
        if suppress_until > time.monotonic():
            manual_end_suppression_until.pop(chat_id, None)
            log.info("Ignored stream_end caused by a manual transition in %s", chat_id)
            return
        manual_end_suppression_until.pop(chat_id, None)
        current = current_tracks.pop(chat_id, None)
        cleanup_item(current)
    log.info("Voice-chat stream ended in %s", chat_id)
    started = await start_next_track(chat_id)
    if not started:
        await request_saved_queue_next(chat_id)


async def register_companion_account():
    """Open the bot private chat and register this MTProto account once."""
    async with client:
        account = await client.get_me()
        log.info("Authorised voice-chat account: %s (id=%s)", account.first_name, account.id)
        await client.send_message(BOT_USERNAME, "/start nava_companion")
        log.info("Sent one-time companion registration to @%s", BOT_USERNAME)


def main():
    log.info("Starting Nava Music voice-chat companion")
    log.info("Trusted Bot API bot: @%s", BOT_USERNAME)
    if ALLOWED_CHAT_IDS:
        log.info("Restricted to %s configured group(s)", len(ALLOWED_CHAT_IDS))
    else:
        log.info("Group access is dynamic: only marked commands from the trusted bot are accepted")
    # Register once in the Bot API bot private chat before PyTgCalls takes over the client loop.
    client.run(register_companion_account())
    # PyTgCalls 3.0.1 exposes a synchronous run() facade that starts and idles the client.
    calls.run()


if __name__ == "__main__":
    main()
