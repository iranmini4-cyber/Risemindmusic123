"""Phone-side Telegram voice-chat companion for the New Bot.

The Bot API bot sends hidden #NAVA_PLAY / #NAVA_CTRL markers to a group.
This MTProto user client sees those messages and streams the attached audio
into the group's active voice chat via PyTgCalls.
"""
import logging
import os
import re
from pathlib import Path

from pyrogram import Client, filters
from pytgcalls import PyTgCalls, filters as call_filters

API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "NavaMusicOfficialBot").strip().lstrip("@").lower()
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
log = logging.getLogger("new-bot-voicechat")

if not API_ID or not API_HASH:
    raise SystemExit("Set API_ID and API_HASH from my.telegram.org before starting the companion.")
if not ALLOWED_CHAT_IDS:
    raise SystemExit("Set ALLOWED_CHAT_IDS to one or more group IDs. Use /chatid in each group first.")

# This is a USER account session, not the BotFather token.
# First start asks for the phone number, Telegram login code and 2FA password if enabled.
client = Client("new_bot_voice", api_id=API_ID, api_hash=API_HASH)
calls = PyTgCalls(client)
active_media: dict[int, Path] = {}


def trusted_bot_message(message):
    sender = message.from_user
    if sender is None or not sender.is_bot:
        return False
    username = (sender.username or "").lower()
    return username == BOT_USERNAME


def allowed_chat(chat_id):
    return chat_id in ALLOWED_CHAT_IDS


def cleanup_media(chat_id):
    path = active_media.pop(chat_id, None)
    if path:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            log.exception("Could not remove temporary media file for chat %s", chat_id)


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
        await calls.play(message.chat.id, downloaded)
        cleanup_media(message.chat.id)
        active_media[message.chat.id] = Path(downloaded)
        log.info("Started voice-chat playback in %s: %s", message.chat.id, original_name)
    except Exception:
        log.exception("Voice-chat playback failed in %s", message.chat.id)
        try:
            await message.reply_text("پخش زنده انجام نشد؛ وضعیت اتصال و دسترسی ویس‌چت را بررسی کن.")
        except Exception:
            log.exception("Could not send playback error message")


@client.on_message(filters.text & filters.group)
async def handle_marked_control(_, message):
    if not trusted_bot_message(message) or not allowed_chat(message.chat.id):
        return
    text = (message.text or "").strip()
    match = re.fullmatch(r"#NAVA_CTRL:(pause|resume|stop|volume:(\d+))", text)
    if not match:
        return

    command = match.group(1)
    chat_id = message.chat.id
    try:
        if command == "pause":
            await calls.pause(chat_id)
        elif command == "resume":
            await calls.resume(chat_id)
        elif command == "stop":
            await calls.leave_call(chat_id)
            cleanup_media(chat_id)
        elif command.startswith("volume:"):
            volume = int(command.split(":", 1)[1])
            await calls.change_volume_call(chat_id, volume)
        log.info("Applied %s in voice chat %s", command, chat_id)
    except Exception:
        log.exception("Voice-chat control failed in %s", chat_id)
        try:
            await message.reply_text("کنترل پخش اجرا نشد؛ مطمئن شو همراه در ویس‌چت فعال است.")
        except Exception:
            log.exception("Could not send control error message")


@calls.on_update(call_filters.stream_end())
async def on_stream_end(_, update):
    cleanup_media(update.chat_id)
    log.info("Voice-chat stream ended in %s", update.chat_id)


def main():
    log.info("Starting New Bot voice-chat companion")
    log.info("Trusted BotFather username: @%s", BOT_USERNAME)
    if ALLOWED_CHAT_IDS:
        log.info("Restricted to %s group(s)", len(ALLOWED_CHAT_IDS))
    calls.run()


if __name__ == "__main__":
    main()
