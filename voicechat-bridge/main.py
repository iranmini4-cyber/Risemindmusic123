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
from collections import defaultdict, deque
from pathlib import Path

from pyrogram import Client, filters
from pyrogram.raw.functions.phone import CreateGroupCall
from pytgcalls import PyTgCalls, filters as call_filters

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR))
from jamendo_catalog import (  # noqa: E402
    JamendoError,
    can_download_track,
    download_track_file,
    fetch_track,
)
from soundcloud_catalog import SoundCloudError, resolve_track as resolve_soundcloud_track  # noqa: E402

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
group_call_attempted = set()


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


async def ensure_group_call(chat_id):
    if chat_id in group_call_attempted:
        return
    group_call_attempted.add(chat_id)
    try:
        peer = await client.resolve_peer(chat_id)
        await client.invoke(
            CreateGroupCall(
                peer=peer,
                random_id=secrets.randbits(31),
                title="Nava Music",
            )
        )
        log.info("Created a new group call in %s", chat_id)
    except Exception as exc:
        # A running call or missing Manage Video Chats rights may be reported.
        # PyTgCalls will still try to join an already active voice chat.
        log.info("CreateGroupCall was not needed or not permitted in %s: %s", chat_id, exc)


async def start_next_track(chat_id):
    async with queue_locks[chat_id]:
        if current_tracks.get(chat_id):
            return
        queue = playback_queues[chat_id]
        while queue:
            item = queue.popleft()
            try:
                source = item.get("audio") if item.get("kind") == "jamendo" else item.get("path")
                if not source:
                    raise RuntimeError("The queued media source is empty.")
                current_tracks[chat_id] = item
                await ensure_group_call(chat_id)
                await calls.play(chat_id, source)
                title = item.get("title") or "آهنگ"
                artist = item.get("artist") or ""
                artist_text = f" — {artist}" if artist else ""
                provider = {"jamendo": "Jamendo", "soundcloud": "SoundCloud"}.get(item.get("kind"), "کتابخانه نوا موزیک")
                share_url = item.get("shareurl") or ""
                licence_url = item.get("license_url") or ""
                source_lines = [f"منبع: {provider}"]
                if item.get("artist"):
                    source_lines.append(f"هنرمند: {item['artist']}")
                if licence_url:
                    source_lines.append(f"مجوز: {licence_url}")
                if share_url:
                    source_lines.append(share_url)
                await client.send_message(
                    chat_id,
                    f"🎶 اکنون در ویس‌چت پخش می‌شود: {title}{artist_text}\n" + "\n".join(source_lines),
                    disable_web_page_preview=True,
                )
                log.info("Started %s in voice chat %s", title, chat_id)
                return
            except Exception:
                current_tracks.pop(chat_id, None)
                group_call_attempted.discard(chat_id)
                cleanup_item(item)
                log.exception("Could not start queued music in chat %s", chat_id)
                try:
                    await client.send_message(
                        chat_id,
                        "پخش این آهنگ شروع نشد. همراه باید عضو گروه باشد و تماس صوتی فعال یا مجوز ساخت آن را داشته باشد.",
                    )
                except Exception:
                    log.exception("Could not send playback error message")
        current_tracks.pop(chat_id, None)


async def enqueue_item(chat_id, item):
    queue = playback_queues[chat_id]
    if len(queue) >= MAX_QUEUE_PER_CHAT:
        cleanup_item(item)
        await client.send_message(chat_id, "صف پخش پر است؛ بعداً دوباره درخواست بده.")
        return
    queue.append(item)
    position = len(queue) + (1 if current_tracks.get(chat_id) else 0)
    await client.send_message(
        chat_id,
        f"✅ به صف پخش اضافه شد: {item.get('title') or 'آهنگ'} (جایگاه {position})",
    )
    await start_next_track(chat_id)


async def enqueue_jamendo(chat_id, track_id, requester_id):
    try:
        item = await asyncio.to_thread(fetch_track, track_id)
    except JamendoError as exc:
        log.warning("Jamendo track %s unavailable: %s", track_id, exc)
        await client.send_message(chat_id, "این قطعه دیگر در کاتالوگ موجود نیست یا مجوز پخش آن تأیید نشد.")
        return
    await enqueue_item(chat_id, {
        "kind": "jamendo",
        "track_id": str(track_id),
        "requester_id": int(requester_id),
        "title": item["title"],
        "artist": item["artist"],
        "duration": item["duration"],
        "audio": item["audio"],
        "license_url": item["license_url"],
        "shareurl": item["shareurl"],
    })


async def deliver_jamendo_file(chat_id, track_id, requester_id):
    target = MEDIA_DIR / f"jamendo-{track_id}-{requester_id}.mp3"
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
                f"منبع: {item['shareurl']}"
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


async def skip_current(chat_id):
    async with queue_locks[chat_id]:
        current = current_tracks.pop(chat_id, None)
        cleanup_item(current)
        group_call_attempted.discard(chat_id)
        try:
            await calls.leave_call(chat_id)
        except Exception:
            log.exception("Could not leave call while skipping in %s", chat_id)
    await start_next_track(chat_id)


async def stop_playback(chat_id):
    async with queue_locks[chat_id]:
        queued_items = list(playback_queues[chat_id])
        playback_queues[chat_id].clear()
        for item in queued_items:
            cleanup_item(item)
        current = current_tracks.pop(chat_id, None)
        cleanup_item(current)
        group_call_attempted.discard(chat_id)
        try:
            await calls.leave_call(chat_id)
        except Exception:
            log.exception("Could not leave call while stopping in %s", chat_id)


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

    soundcloud_match = re.fullmatch(r"#NAVA_PLAY:SOUNDCLOUD:([A-Za-z0-9%._-]+):(\d+)", text)
    if soundcloud_match:
        encoded_track_id = soundcloud_match.group(1)
        try:
            item = await asyncio.to_thread(resolve_soundcloud_track, encoded_track_id)
        except SoundCloudError as exc:
            log.warning("SoundCloud track %s unavailable: %s", encoded_track_id, exc)
            await client.send_message(chat_id, "این قطعه در SoundCloud دیگر قابل پخش نیست یا دسترسی آن محدود شده است.")
            return
        await enqueue_item(chat_id, {
            "kind": "soundcloud",
            "track_id": encoded_track_id,
            "requester_id": int(soundcloud_match.group(2)),
            "title": item["title"],
            "artist": item["artist"],
            "duration": item["duration"],
            "audio": item["audio"],
            "shareurl": item["permalink_url"],
        })
        return

    play_match = re.fullmatch(r"#NAVA_PLAY:JAMENDO:(\d+):(\d+)", text)
    if play_match:
        await enqueue_jamendo(chat_id, play_match.group(1), play_match.group(2))
        return

    download_match = re.fullmatch(r"#NAVA_DOWNLOAD:JAMENDO:(\d+):(\d+)", text)
    if download_match:
        await deliver_jamendo_file(chat_id, download_match.group(1), download_match.group(2))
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
        current = current_tracks.pop(chat_id, None)
        cleanup_item(current)
    log.info("Voice-chat stream ended in %s", chat_id)
    await start_next_track(chat_id)


def main():
    log.info("Starting Nava Music voice-chat companion")
    log.info("Trusted BotFather username: @%s", BOT_USERNAME)
    if ALLOWED_CHAT_IDS:
        log.info("Restricted to %s group(s)", len(ALLOWED_CHAT_IDS))
    calls.run()


if __name__ == "__main__":
    main()
