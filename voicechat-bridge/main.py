"""MTProto assistant for Nava Music group voice playback.

The Bot API bot emits hidden commands. This user-account client resolves
licensed Jamendo tracks, queues them per group and plays them with PyTgCalls.
"""
import asyncio
import logging
import os
import re
import sys
import time
from collections import defaultdict, deque
from pathlib import Path

from pyrogram import Client, filters
from pytgcalls import PyTgCalls, filters as call_filters

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR))
from jamendo_catalog import (  # noqa: E402
    JamendoError,
    can_download_track,
    download_track_file,
    fetch_track,
)
from radiojavan_catalog import RadioJavanError, fetch_track as fetch_radiojavan_track  # noqa: E402

API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "NavaMusicOfficialBot").strip().lstrip("@").lower()
JAMENDO_CLIENT_ID = os.getenv("JAMENDO_CLIENT_ID", "").strip()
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
if not ALLOWED_CHAT_IDS:
    raise SystemExit("Set ALLOWED_CHAT_IDS to one or more group IDs. Use /chatid in each group first.")
if not JAMENDO_CLIENT_ID:
    log.warning("JAMENDO_CLIENT_ID is missing; online tracks cannot be resolved.")

client = Client("new_bot_voice", api_id=API_ID, api_hash=API_HASH)
calls = PyTgCalls(client)

MAX_QUEUE_PER_CHAT = 25
playback_queues = defaultdict(deque)
current_tracks = {}
queue_locks = defaultdict(asyncio.Lock)
manual_end_suppression_until = defaultdict(float)
MANUAL_END_SUPPRESSION_SECONDS = 5.0


def trusted_bot_message(message):
    sender = message.from_user
    if sender is None or not sender.is_bot:
        return False
    return (sender.username or "").lower() == BOT_USERNAME


def allowed_chat(chat_id):
    return chat_id in ALLOWED_CHAT_IDS


def cleanup_item(item):
    if not item:
        return
    path = item.get("path")
    if path:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            log.exception("Could not remove temporary media file %s", path)




async def start_next_track(chat_id):
    async with queue_locks[chat_id]:
        if current_tracks.get(chat_id):
            return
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
                    # Resolve a fresh official-hosted HLS URL just before streaming.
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
            provider = (
                "Radio Javan" if item.get("kind") == "radiojavan"
                else "Jamendo" if item.get("kind") == "jamendo"
                else "کتابخانه نوا موزیک"
            )
            source_lines = [f"منبع: {provider}"]
            if item.get("license_url"):
                source_lines.append(f"مجوز: {item['license_url']}")
            if item.get("shareurl"):
                source_lines.append(item["shareurl"])
            try:
                await client.send_message(
                    chat_id,
                    f"🎶 اکنون در ویس‌چت پخش می‌شود: {title}{artist_text}\n"
                    + "\n".join(source_lines),
                    disable_web_page_preview=True,
                )
            except Exception:
                log.exception("Playback started but its group announcement failed")
            log.info("Started %s in voice chat %s", title, chat_id)
            return
        current_tracks.pop(chat_id, None)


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
        await client.send_message(chat_id, "صف پخش پر است؛ بعداً دوباره درخواست بده.")
        return

    await client.send_message(
        chat_id,
        f"✅ به صف پخش اضافه شد: {item.get('title') or 'آهنگ'} (جایگاه {position})",
    )
    await start_next_track(chat_id)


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
    lines = []
    if current:
        lines.append("🎶 در حال پخش: " + (current.get("title") or "آهنگ"))
    else:
        lines.append("فعلاً چیزی در ویس‌چت پخش نمی‌شود.")
    if queued:
        lines.append("⏭ صف بعدی:")
        lines.extend(
            f"{index}. {item.get('title') or 'آهنگ'}"
            for index, item in enumerate(queued, start=1)
        )
    else:
        lines.append("صف بعدی خالی است.")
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
    await start_next_track(chat_id)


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

    download_match = re.fullmatch(r"#NAVA_DOWNLOAD:JAMENDO:(\d+)", text)
    if download_match:
        await deliver_jamendo_file(chat_id, download_match.group(1))
        return

    match = re.fullmatch(r"#NAVA_CTRL:(pause|resume|stop|skip|queue|now|volume:(\d+))", text)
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
            volume = int(command.split(":", 1)[1])
            await calls.change_volume_call(chat_id, volume)
        log.info("Applied %s in voice chat %s", command, chat_id)
    except Exception:
        log.exception("Voice-chat control failed in %s", chat_id)
        try:
            await message.reply_text("کنترل پخش اجرا نشد؛ وضعیت اتصال و دسترسی ویس‌چت را بررسی کن.")
        except Exception:
            log.exception("Could not send playback error message")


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
    await start_next_track(chat_id)


def main():
    log.info("Starting Nava Music voice-chat companion")
    log.info("Trusted BotFather username: @%s", BOT_USERNAME)
    if ALLOWED_CHAT_IDS:
        log.info("Restricted to %s group(s)", len(ALLOWED_CHAT_IDS))
    # py-tgcalls 3.0.1 exposes a sync facade: run() starts the loop and blocks.
    calls.run()


if __name__ == "__main__":
    main()
