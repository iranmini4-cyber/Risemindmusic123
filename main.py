"""New Bot: free Telegram Bot API polling edition.
Live voice-chat streaming is a separate PyTgCalls/MTProto service.
"""
import asyncio
import logging
import os
import sqlite3
import tempfile
import secrets
import time
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path

from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K, MessageEntity, Update
from telegram.constants import ChatType
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from jamendo_catalog import JamendoError, can_download_track, fetch_track, search_tracks_page
from radiojavan_catalog import (
    RadioJavanError,
    fetch_track as fetch_radiojavan_track,
    search_tracks as search_radiojavan_tracks,
)
from rtmp_player import RtmpConfigurationError, RtmpPlaybackError, RtmpPlayer

TOKEN = os.getenv("BOT_TOKEN", "").strip()
DEFAULT_DB_PATH = "/data/new_bot.sqlite3" if Path("/data").exists() else "data/new_bot.sqlite3"
DB_PATH = Path(os.getenv("DB_PATH", DEFAULT_DB_PATH))
OWNERS = {int(x) for x in os.getenv("OWNER_IDS", "").split(",") if x.strip().isdigit()}
LIMIT = 8
SEARCH_COOLDOWN_SECONDS = 2.0
SEARCH_SESSION_TTL = 600
search_sessions = {}
search_cooldowns = {}
RADIOJAVAN_FILE_DELIVERY_APPROVED = os.getenv(
    "RADIOJAVAN_FILE_DELIVERY_APPROVED", "0"
).strip().lower() in {"1", "true", "yes", "on"}
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("newbot")


RTMP_SERVER_URL = os.getenv("TELEGRAM_RTMP_SERVER_URL", "").strip()
RTMP_STREAM_KEY = os.getenv("TELEGRAM_RTMP_STREAM_KEY", "").strip()
RTMP_CHAT_ID = os.getenv("TELEGRAM_RTMP_CHAT_ID", "").strip()
rtmp_player = None
if any((RTMP_SERVER_URL, RTMP_STREAM_KEY, RTMP_CHAT_ID)):
    if not all((RTMP_SERVER_URL, RTMP_STREAM_KEY, RTMP_CHAT_ID)):
        log.error("RTMP fallback disabled: set all TELEGRAM_RTMP_* variables.")
    else:
        try:
            rtmp_player = RtmpPlayer(RTMP_SERVER_URL, RTMP_STREAM_KEY, RTMP_CHAT_ID)
            log.info("Optional RTMP music mode configured for one group.")
        except RtmpConfigurationError as exc:
            log.error("RTMP fallback disabled: %s", exc)


def rtmp_enabled_for(chat_id):
    return rtmp_player is not None and rtmp_player.is_configured_for(chat_id)


def rtmp_controls_markup():
    return K([[
        B("⏭ آهنگ بعدی", callback_data="rctrl:skip"),
        B("⏹ توقف پخش", callback_data="rctrl:stop"),
    ]])


@contextmanager
def db():
    """Open one SQLite connection per operation and always close it."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, invited_by INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS tracks(id INTEGER PRIMARY KEY AUTOINCREMENT, file_id TEXT NOT NULL, file_unique_id TEXT UNIQUE NOT NULL, title TEXT NOT NULL, artist TEXT DEFAULT '', duration INTEGER DEFAULT 0, added_by INTEGER, plays INTEGER DEFAULT 0, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS favorites(user_id INTEGER, track_id INTEGER REFERENCES tracks(id) ON DELETE CASCADE, created_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(user_id,track_id));
        CREATE TABLE IF NOT EXISTS playlists(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,name TEXT,created_at TEXT DEFAULT CURRENT_TIMESTAMP,UNIQUE(user_id,name));
        CREATE TABLE IF NOT EXISTS playlist_tracks(playlist_id INTEGER REFERENCES playlists(id) ON DELETE CASCADE,track_id INTEGER REFERENCES tracks(id) ON DELETE CASCADE,position INTEGER DEFAULT 0,PRIMARY KEY(playlist_id,track_id));
        CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,track_id INTEGER REFERENCES tracks(id) ON DELETE CASCADE,played_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS group_queue(id INTEGER PRIMARY KEY AUTOINCREMENT,chat_id INTEGER,user_id INTEGER,track_id INTEGER REFERENCES tracks(id) ON DELETE CASCADE,position INTEGER,created_at TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE INDEX IF NOT EXISTS idx_tracks_name ON tracks(title,artist);
        CREATE INDEX IF NOT EXISTS idx_queue ON group_queue(chat_id,position);
        """)


def owner(uid): return uid in OWNERS


def register(user, inviter=None):
    if inviter == user.id:
        inviter = None
    with db() as c:
        if inviter is not None:
            valid_inviter = c.execute("SELECT 1 FROM users WHERE user_id=?", (inviter,)).fetchone()
            if not valid_inviter:
                inviter = None
        c.execute("INSERT OR IGNORE INTO users(user_id,username,first_name,invited_by) VALUES(?,?,?,?)",
                  (user.id,user.username or "",user.first_name or "",inviter))
        c.execute("UPDATE users SET username=?,first_name=? WHERE user_id=?",
                  (user.username or "",user.first_name or "",user.id))


def delete_user_data(user_id):
    """Remove a user's profile and personal bot data while preserving shared tracks."""
    user_id = int(user_id)
    with db() as c:
        c.execute("DELETE FROM favorites WHERE user_id=?", (user_id,))
        c.execute(
            "DELETE FROM playlist_tracks WHERE playlist_id IN "
            "(SELECT id FROM playlists WHERE user_id=?)",
            (user_id,),
        )
        c.execute("DELETE FROM playlists WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM history WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM group_queue WHERE user_id=?", (user_id,))
        c.execute("UPDATE users SET invited_by=NULL WHERE invited_by=?", (user_id,))
        # Uploaded library tracks are shared catalog assets; remove their uploader link.
        c.execute("UPDATE tracks SET added_by=NULL WHERE added_by=?", (user_id,))
        c.execute("DELETE FROM users WHERE user_id=?", (user_id,))


def find_tracks(term="", limit=LIMIT):
    p=f"%{term.strip()}%"
    with db() as c:
        return c.execute("SELECT * FROM tracks WHERE title LIKE ? OR artist LIKE ? ORDER BY plays DESC,id DESC LIMIT ?",(p,p,limit)).fetchall()


def track(id):
    with db() as c:
        return c.execute("SELECT * FROM tracks WHERE id=?", (id,)).fetchone()


def add_track(file_id, file_unique_id, title, artist="", duration=0, added_by=None):
    """Add or refresh one Telegram audio file in the local library."""
    with db() as c:
        c.execute(
            "INSERT INTO tracks(file_id,file_unique_id,title,artist,duration,added_by) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(file_unique_id) DO UPDATE SET file_id=excluded.file_id,title=excluded.title,"
            "artist=excluded.artist,duration=excluded.duration",
            (file_id, file_unique_id, title[:120], artist[:120], duration or 0, added_by),
        )
        row = c.execute("SELECT id FROM tracks WHERE file_unique_id=?", (file_unique_id,)).fetchone()
        return row["id"]


def menu():
    """Main menu with a prominent Telegram-styled add-to-group deep link."""
    return K([
        [B("➕ افزودن نوا موزیک به گروه", url="https://t.me/NavaMusicOfficialBot?startgroup=add", style="primary")],
        [B("🎧 جست‌وجو و پخش", callback_data="search"), B("🎵 کتابخانه", callback_data="library")],
        [B("❤️ علاقه‌مندی‌ها", callback_data="favs"), B("📂 پلی‌لیست‌ها", callback_data="pls")],
        [B("🕘 تاریخچه", callback_data="history"), B("📊 آمار", callback_data="stats")],
        [B("👥 دعوت دوستان", callback_data="invite"), B("ℹ️ راهنما", callback_data="help")],
    ])


def playback_controls_markup(download_callback=None):
    """Native transparent Telegram inline buttons; each button invokes a live bridge control."""
    rows = [
        [B("⏸ مکث", callback_data="vctrl:pause"),
         B("▶️ ادامه", callback_data="vctrl:resume")],
        [B("🔉 صدا −", callback_data="vctrl:volume_down"),
         B("🔊 صدا +", callback_data="vctrl:volume_up"),
         B("🔇 قطع/وصل", callback_data="vctrl:mute")],
        [B("⏭ بعدی", callback_data="vctrl:skip"),
         B("📃 صف پخش", callback_data="vctrl:queue")],
        [B("⏹ توقف", callback_data="vctrl:stop")],
    ]
    if download_callback:
        rows.append([B("📥 دانلود و ارسال فایل", callback_data=download_callback)])
    return K(rows)


async def send_bridge_marker(bot, chat_id, command):
    marker = f"#NAVA_CTRL:{command}"
    entity = MessageEntity(type=MessageEntity.SPOILER, offset=0, length=len(marker))
    await bot.send_message(chat_id=chat_id, text=marker, entities=[entity])


def track_menu(tid, chat_type):
    rows=[[B("▶️ ارسال آهنگ",callback_data=f"send:{tid}"),B("❤️ علاقه‌مندی",callback_data=f"fav:{tid}")],
          [B("➕ پلی‌لیست",callback_data=f"pladd:{tid}")]]
    if chat_type in (ChatType.GROUP,ChatType.SUPERGROUP):
        rows.append([B("📥 افزودن به صف گروه",callback_data=f"qadd:{tid}")])
    rows.append([B("⬅️ منو",callback_data="menu")])
    return K(rows)


async def start(u: Update, ctx: ContextTypes.DEFAULT_TYPE):
    arg=ctx.args[0] if ctx.args else ""
    inviter=int(arg[4:]) if arg.startswith("ref_") and arg[4:].isdigit() else None
    register(u.effective_user,inviter)
    await u.effective_message.reply_text(
        "به نوا موزیک خوش آمدی. نام آهنگ یا خواننده را بفرست یا از منو استفاده کن.\n"
        "سیاست حریم خصوصی: /privacy",
        reply_markup=menu(),
    )


async def help_cmd(u,ctx):
    await u.effective_message.reply_text(
        "راهنمای نوا موزیک:\n"
        "• در گفت‌وگوی خصوصی ربات نام آهنگ یا خواننده را بنویس؛ یا در گروه /play نام آهنگ را اجرا کن.\n"
        "• از نتایج، «پخش در ویس‌چت» را بزن؛ آهنگ به صف واقعی گروه می‌رود و مورد بعدی خودکار پخش می‌شود.\n"
        "• «ارسال فایل» فقط برای قطعه‌هایی ظاهر می‌شود که اجازه دانلود و تأیید لازم را دارند.\n"
        "• وضعیت صف: /queue و آهنگ فعلی: /now.\n"
        "• کنترل مدیر گروه در ویس‌چت تعاملی: /skip، /pause، /resume، /stop و /volume 50.\n"
        "• در گروه‌های پیکربندی‌شده، RTMP یک‌طرفه است: /rtmp_status، /rtmp_skip و /rtmp_stop.\n"
        "• سیاست حریم خصوصی: /privacy؛ حذف اطلاعات حساب: /delete_my_data.\n\n"
        "پخش تعاملی ویس‌چت به MTProto/PyTgCalls و حساب همراه نیاز دارد. RTMP به آن حساب نیاز ندارد، اما فقط یک‌طرفه است و اعضای گروه نمی‌توانند در همان تماس صحبت کنند.",
        reply_markup=menu())


async def privacy_cmd(u, ctx):
    await u.effective_message.reply_text(
        "سیاست حریم خصوصی نوا موزیک\n"
        "۱) هنگام شروع ربات، شناسه عددی تلگرام، نام نمایشی و نام کاربری (در صورت وجود) "
        "برای ساخت حساب و امکانات دعوت ذخیره می‌شود.\n"
        "۲) علاقه‌مندی‌ها، پلی‌لیست‌ها، تاریخچه پخش و درخواست‌های صف گروه برای ارائه همین "
        "امکانات در پایگاه داده ربات نگهداری می‌شوند.\n"
        "۳) فایل‌های صوتی‌ای که مدیر به کتابخانه مشترک اضافه می‌کند با شناسه فایل تلگرام "
        "و مشخصات آهنگ ذخیره می‌شوند؛ حذف حساب، آهنگ‌های مشترک را پاک نمی‌کند، اما ارتباط "
        "شناسه مدیر با آن آهنگ‌ها حذف می‌شود.\n"
        "۴) عبارت جست‌وجوی موسیقی ابتدا برای منبع Radio Javan ارسال می‌شود؛ اگر نتیجه‌ای پیدا نشود یا منبع موقتاً در دسترس نباشد، "
        "در صورت فعال بودن به Jamendo هم فرستاده می‌شود. شناسه تلگرام همراه عبارت جست‌وجو ارسال نمی‌شود.\n"
        "۵) داده‌ها برای اجرای ربات و امکانات آن استفاده می‌شوند و توسط ربات فروخته "
        "نمی‌شوند. گزارش‌های فنی میزبان ممکن است طبق نگهداری همان میزبان باقی بمانند.\n"
        "۶) برای حذف اطلاعات حساب، /delete_my_data را در گفت‌وگوی خصوصی ربات بفرستید. "
        "این کار پروفایل، علاقه‌مندی‌ها، پلی‌لیست‌ها، تاریخچه، دعوت‌های مرتبط و درخواست‌های "
        "صف ذخیره‌شده را حذف می‌کند. فایل‌های مشترک کتابخانه باقی می‌مانند."
    )


async def delete_my_data_cmd(u, ctx):
    if u.effective_chat.type != ChatType.PRIVATE or u.effective_user is None:
        await u.effective_message.reply_text(
            "برای حفظ حریم خصوصی، دستور /delete_my_data را در گفت‌وگوی خصوصی ربات اجرا کن."
        )
        return
    uid = u.effective_user.id
    keyboard = K([[
        B("🗑 تأیید حذف اطلاعات من", callback_data=f"privacydelete:{uid}"),
        B("انصراف", callback_data="privacydelete_cancel"),
    ]])
    await u.effective_message.reply_text(
        "این کار پروفایل، علاقه‌مندی‌ها، پلی‌لیست‌ها، تاریخچه، دعوت‌های مرتبط و "
        "درخواست‌های صف ذخیره‌شده را حذف می‌کند. آهنگ‌هایی که به کتابخانه مشترک اضافه "
        "شده‌اند باقی می‌مانند، ولی ارتباط آن‌ها با حساب تو حذف می‌شود. ادامه می‌دهی؟",
        reply_markup=keyboard,
    )


async def show_list(message, rows, label):
    rows=list(rows)
    if not rows:
        await message.reply_text("چیزی پیدا نشد؛ شاید هنوز آهنگی به کتابخانه اضافه نشده باشد.",reply_markup=menu())
        return
    buttons=[[B("🎵 "+r["title"][:42]+(" — "+r["artist"][:20] if r["artist"] else ""),callback_data=f"track:{r['id']}")] for r in rows]
    buttons.append([B("⬅️ منو",callback_data="menu")])
    await message.reply_text(label,reply_markup=K(buttons))


async def show_jamendo_results(message, query, offset=0, requester_id=None, enforce_cooldown=True):
    query = " ".join((query or "").split())[:100]
    if not query:
        await message.reply_text("نام آهنگ یا خواننده را بعد از /play بنویس.")
        return
    if message.chat.type not in (ChatType.PRIVATE, ChatType.GROUP, ChatType.SUPERGROUP):
        await message.reply_text("جست‌وجوی آهنگ در گفت‌وگوی خصوصی ربات یا گروه فعال است.")
        return
    if not os.getenv("JAMENDO_CLIENT_ID", "").strip():
        await message.reply_text("منبع موسیقی مجاز هنوز تنظیم نشده است؛ مدیر باید JAMENDO_CLIENT_ID را در تنظیمات میزبان ثبت کند.")
        return

    if requester_id is None:
        sender = getattr(message, "from_user", None)
        requester_id = sender.id if sender else None
    now = time.monotonic()
    if requester_id is not None and enforce_cooldown:
        last_search = search_cooldowns.get(requester_id, 0)
        if now - last_search < SEARCH_COOLDOWN_SECONDS:
            await message.reply_text("برای جلوگیری از محدود شدن منبع موسیقی، بین جست‌وجوها دو ثانیه فاصله بگذار.")
            return
        search_cooldowns[requester_id] = now
        for user_id, last in list(search_cooldowns.items()):
            if now - last > 3600:
                search_cooldowns.pop(user_id, None)

    try:
        results, next_offset, has_more = await asyncio.to_thread(
            search_tracks_page, query, 5, offset
        )
    except (JamendoError, TypeError, ValueError) as exc:
        log.warning("Jamendo search failed: %s", exc)
        await message.reply_text("جست‌وجوی کاتالوگ موسیقی فعلاً در دسترس نیست؛ تنظیمات API را بررسی کن.")
        return

    buttons = []
    search_token = (
        create_search_session(query, message.chat.id, requester_id, now)
        if requester_id is not None else None
    )
    if not results:
        if has_more and search_token:
            buttons.append([B("🔎 بررسی نتایج بعدی", callback_data=f"jamnext:{search_token}:{next_offset}")])
        message_text = (
            f"در این بخش برای «{query}» قطعه‌ای با مجوز قابل‌قبول پیدا نشد."
            if has_more else
            f"برای «{query}» در کاتالوگ مجاز فعلی نتیجه‌ای پیدا نشد. "
            "Jamendo بیشتر موسیقی مستقل و Creative Commons دارد و آرشیو کامل آهنگ‌های تجاری ایرانی نیست."
        )
        await message.reply_text(message_text, reply_markup=K(buttons) if buttons else None)
        return

    lines = [f"نتایج مجاز برای «{query}» در Jamendo:", ""]
    file_delivery_enabled = os.getenv("JAMENDO_FILE_DELIVERY_APPROVED", "").strip().lower() in {
        "1", "true", "yes", "on"
    }
    for index, item in enumerate(results, start=1):
        mins, secs = divmod(max(0, item["duration"]), 60)
        lines.append(
            f"{index}. {item['title']} — {item['artist']} ({mins}:{secs:02d})\n"
            f"مجوز: {item['license_url']}\n"
            f"منبع: {item['shareurl']}"
        )
        if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            row = [
                B("🎧 پخش در ویس‌چت", callback_data=f"jamplay:{item['id']}:{search_token}:{int(item['audiodownload_allowed'])}")
            ]
            if rtmp_enabled_for(message.chat.id) and search_token:
                row.append(B("📡 پخش RTMP", callback_data=f"jamrtmp:{item['id']}:{search_token}"))
            if file_delivery_enabled and item["audiodownload_allowed"] and search_token:
                row.append(B("📥 دانلود و ارسال", callback_data=f"jamdown:{item['id']}:{search_token}"))
        else:
            row = [B("🔗 مشاهده آهنگ در Jamendo", url=item["shareurl"])]
        buttons.append(row)

    if has_more and search_token:
        buttons.append([B("🔎 نتایج بیشتر", callback_data=f"jamnext:{search_token}:{next_offset}")])

    lines.extend([
        "",
        "پخش فقط برای قطعه‌های دارای مجوز قابل‌قبول فعال شده است.",
        "ارسال فایل تا زمان تأیید کتبی شرایط ارائه فایل در تلگرام غیرفعال می‌ماند."
    ])
    await message.reply_text("\n\n".join(lines), reply_markup=K(buttons), disable_web_page_preview=True)


async def show_music_results(message, query, requester_id=None):
    """Search Radio Javan first; use Jamendo only as an international fallback."""
    query = " ".join((query or "").split())[:100]
    if not query:
        await message.reply_text("نام آهنگ یا خواننده را بنویس.")
        return
    if message.chat.type not in (ChatType.PRIVATE, ChatType.GROUP, ChatType.SUPERGROUP):
        await message.reply_text("جست‌وجوی موسیقی در گفت‌وگوی خصوصی ربات یا گروه فعال است.")
        return

    if requester_id is None:
        sender = getattr(message, "from_user", None)
        requester_id = sender.id if sender else None
    now = time.monotonic()
    if requester_id is not None:
        last_search = search_cooldowns.get(requester_id, 0)
        if now - last_search < SEARCH_COOLDOWN_SECONDS:
            await message.reply_text("برای جلوگیری از محدود شدن منبع موسیقی، بین جست‌وجوها دو ثانیه فاصله بگذار.")
            return
        search_cooldowns[requester_id] = now
        for user_id, last in list(search_cooldowns.items()):
            if now - last > 3600:
                search_cooldowns.pop(user_id, None)

    try:
        results = await asyncio.to_thread(search_radiojavan_tracks, query, 5)
    except RadioJavanError as exc:
        log.warning("Radio Javan search unavailable: %s", exc)
        await message.reply_text("جست‌وجوی رادیوجوان موقتاً پاسخ نداد؛ منبع خارجی به‌عنوان جایگزین بررسی می‌شود.")
        if os.getenv("JAMENDO_CLIENT_ID", "").strip():
            await show_jamendo_results(message, query, requester_id=requester_id, enforce_cooldown=False)
        return

    if results:
        search_token = (
            create_search_session(query, message.chat.id, requester_id, now)
            if requester_id is not None else ""
        )
        lines = [f"🎵 نتایج جست‌وجو برای «{query}»:", ""]
        buttons = []
        for index, item in enumerate(results, start=1):
            mins, secs = divmod(max(0, item["duration"]), 60)
            lines.append(
                f"{index}. {item['title']} — {item['artist']} ({mins}:{secs:02d})"
            )
            if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
                row = [
                    B(
                        "🎧 پخش در ویس‌چت",
                        callback_data=f"rjplay:{item['id']}:{search_token}:{int(item['playback_available'])}:{int(item.get('download_available', False))}",
                    )
                ]
                if rtmp_enabled_for(message.chat.id) and search_token:
                    row.append(B("📡 پخش RTMP", callback_data=f"rjrtmp:{item['id']}:{search_token}"))
                if (
                    RADIOJAVAN_FILE_DELIVERY_APPROVED
                    and item.get("download_available")
                    and search_token
                ):
                    row.append(
                        B("📥 دانلود و ارسال", callback_data=f"rjdown:{item['id']}:{search_token}")
                    )
                buttons.append(row)
        if message.chat.type in (ChatType.PRIVATE, ChatType.GROUP, ChatType.SUPERGROUP):
            if message.chat.type == ChatType.PRIVATE:
                lines.extend(["", "برای پخش در ویس‌چت یا دریافت فایل، جست‌وجو را داخل گروه انجام بده."])
            await message.reply_text(
                "\n".join(lines),
                reply_markup=K(buttons) if buttons else None,
                disable_web_page_preview=True,
            )
        return

    if os.getenv("JAMENDO_CLIENT_ID", "").strip():
        await show_jamendo_results(message, query, requester_id=requester_id, enforce_cooldown=False)
    else:
        await message.reply_text(
            f"در رادیوجوان برای «{query}» نتیجه‌ای پیدا نشد و منبع مکمل خارجی هم تنظیم نشده است."
        )


def create_search_session(query, chat_id, user_id, now):
    for token, session in list(search_sessions.items()):
        if now - session["created_at"] > SEARCH_SESSION_TTL:
            search_sessions.pop(token, None)
    token = secrets.token_urlsafe(5)
    search_sessions[token] = {
        "query": query,
        "chat_id": chat_id,
        "user_id": user_id,
        "created_at": now,
    }
    if len(search_sessions) > 1000:
        oldest = sorted(search_sessions, key=lambda key: search_sessions[key]["created_at"])
        for stale_token in oldest[: len(search_sessions) - 1000]:
            search_sessions.pop(stale_token, None)
    return token


async def play_cmd(u,ctx):
    query = " ".join(ctx.args).strip()
    if not query:
        await u.effective_message.reply_text("روش استفاده: /play نام آهنگ یا خواننده")
        return
    await show_music_results(u.effective_message, query)


async def search_cmd(u,ctx):
    await play_cmd(u,ctx)


async def text_message(u,ctx):
    value=(u.effective_message.text or "").strip()
    uid=u.effective_user.id
    if ctx.user_data.pop("new_playlist",False):
        if len(value)>40:
            ctx.user_data["new_playlist"]=True
            await u.effective_message.reply_text("نام پلی‌لیست حداکثر ۴۰ نویسه باشد؛ دوباره بفرست:")
            return
        try:
            with db() as c: c.execute("INSERT INTO playlists(user_id,name) VALUES(?,?)",(uid,value))
            await u.effective_message.reply_text(f"پلی‌لیست «{value}» ساخته شد.",reply_markup=menu())
        except sqlite3.IntegrityError:
            await u.effective_message.reply_text("این نام قبلاً استفاده شده است.",reply_markup=menu())
        return
    await show_music_results(u.effective_message, value)


async def audio_message(u,ctx):
    user = u.effective_user
    if user is None or not owner(user.id):
        await u.effective_message.reply_text("افزودن آهنگ فقط برای مدیر ربات فعال است.")
        return
    if u.effective_chat.type != ChatType.PRIVATE:
        await u.effective_message.reply_text("برای افزودن آهنگ، فایل را در گفت‌وگوی خصوصی ربات بفرست.")
        return
    audio = u.effective_message.audio
    caption = (u.effective_message.caption or "").strip()
    if " - " in caption:
        title, artist = caption.split(" - ", 1)
    else:
        title = caption or audio.title or Path(audio.file_name or "آهنگ").stem
        artist = audio.performer or ""
    add_track(audio.file_id, audio.file_unique_id, title, artist, audio.duration, user.id)
    await u.effective_message.reply_text(f"✅ «{title}» به کتابخانه اضافه شد.")


async def callback(u: Update,ctx: ContextTypes.DEFAULT_TYPE):
    q=u.callback_query
    await q.answer()
    d=q.data or ""
    uid=q.from_user.id
    chat_type=q.message.chat.type
    if d == "privacydelete_cancel":
        if chat_type != ChatType.PRIVATE:
            return await q.message.reply_text("این عملیات فقط در گفت‌وگوی خصوصی قابل انجام است.")
        await q.edit_message_text("حذف اطلاعات لغو شد.")
    elif d.startswith("privacydelete:"):
        parts = d.split(":")
        if chat_type != ChatType.PRIVATE or len(parts) != 2 or not parts[1].isdigit():
            return await q.message.reply_text("درخواست حذف معتبر نیست.")
        if int(parts[1]) != uid:
            return await q.message.reply_text("فقط صاحب حساب می‌تواند حذف اطلاعات را تأیید کند.")
        delete_user_data(uid)
        for token, session in list(search_sessions.items()):
            if session.get("user_id") == uid:
                search_sessions.pop(token, None)
        search_cooldowns.pop(uid, None)
        ctx.user_data.clear()
        await q.edit_message_text(
            "اطلاعات حساب و فعالیت‌های شخصی ذخیره‌شده حذف شد. "
            "آهنگ‌های موجود در کتابخانه مشترک باقی مانده‌اند، اما شناسه حساب از آن‌ها جدا شد."
        )
    elif d=="menu":
        await q.message.reply_text("منوی اصلی:",reply_markup=menu())
    elif d=="search" or d=="online_search":
        await q.message.reply_text("در گروه دستور /play نام آهنگ یا خواننده را بفرست.")
    elif d.startswith("jamnext:"):
        parts = d.split(":")
        if len(parts) != 3 or not parts[2].isdigit():
            return await q.message.reply_text("پیوند صفحهٔ نتایج معتبر نیست.")
        token, offset_text = parts[1], parts[2]
        session = search_sessions.get(token)
        if not session or time.monotonic() - session["created_at"] > SEARCH_SESSION_TTL:
            search_sessions.pop(token, None)
            return await q.message.reply_text("این صفحهٔ نتایج منقضی شده است؛ دوباره جست‌وجو کن.")
        if session["chat_id"] != q.message.chat.id or session["user_id"] != uid:
            return await q.message.reply_text("این دکمه فقط برای درخواست‌کنندهٔ جست‌وجو فعال است.")
        await show_jamendo_results(
            q.message,
            session["query"],
            offset=int(offset_text),
            requester_id=uid,
        )
    elif d.startswith("rjrtmp:"):
        if chat_type not in (ChatType.GROUP, ChatType.SUPERGROUP):
            return await q.message.reply_text("این دکمه را داخل گروه استفاده کن.")
        parts = d.split(":")
        if len(parts) != 3 or not parts[1].isdigit():
            return await q.message.reply_text("درخواست RTMP معتبر نیست.")
        track_id, token = parts[1], parts[2]
        session = search_sessions.get(token)
        if (
            not rtmp_enabled_for(q.message.chat.id)
            or not session
            or time.monotonic() - session["created_at"] > SEARCH_SESSION_TTL
            or session["chat_id"] != q.message.chat.id
            or session["user_id"] != uid
        ):
            search_sessions.pop(token, None)
            return await q.message.reply_text("این نتیجه منقضی شده یا RTMP برای این گروه تنظیم نشده است.")
        try:
            item = await asyncio.to_thread(fetch_radiojavan_track, track_id)
            status = await rtmp_player.enqueue(
                q.message.chat.id,
                {"title": item["title"], "url": item["stream_url"]},
            )
        except (RadioJavanError, RtmpPlaybackError, OverflowError) as exc:
            log.warning("RTMP request failed for Radio Javan track %s: %s", track_id, type(exc).__name__)
            return await q.message.reply_text("پخش RTMP شروع نشد؛ لینک آهنگ، تنظیمات RTMP و وضعیت میزبان را بررسی کن.")
        await q.message.reply_text(
            "📡 آهنگ به پخش RTMP اضافه شد. اگر صفحه پخش تلگرام باز است، گزینه «Start Streaming» را بزن.\n"
            f"آهنگ جاری: {status.get('current') or item['title']}\n"
            "این حالت یک‌طرفه است؛ اعضای گروه نمی‌توانند در همان تماس صحبت کنند.",
            reply_markup=rtmp_controls_markup(),
        )
    elif d.startswith("jamrtmp:"):
        if chat_type not in (ChatType.GROUP, ChatType.SUPERGROUP):
            return await q.message.reply_text("این دکمه را داخل گروه استفاده کن.")
        parts = d.split(":")
        if len(parts) != 3 or not parts[1].isdigit():
            return await q.message.reply_text("درخواست RTMP معتبر نیست.")
        track_id, token = parts[1], parts[2]
        session = search_sessions.get(token)
        if (
            not rtmp_enabled_for(q.message.chat.id)
            or not session
            or time.monotonic() - session["created_at"] > SEARCH_SESSION_TTL
            or session["chat_id"] != q.message.chat.id
            or session["user_id"] != uid
        ):
            search_sessions.pop(token, None)
            return await q.message.reply_text("این نتیجه منقضی شده یا RTMP برای این گروه تنظیم نشده است.")
        try:
            item = await asyncio.to_thread(fetch_track, track_id)
            status = await rtmp_player.enqueue(
                q.message.chat.id,
                {"title": item["title"], "url": item["audio"]},
            )
        except (JamendoError, RtmpPlaybackError, OverflowError) as exc:
            log.warning("RTMP request failed for Jamendo track %s: %s", track_id, type(exc).__name__)
            return await q.message.reply_text("پخش RTMP شروع نشد؛ لینک آهنگ، تنظیمات RTMP و وضعیت میزبان را بررسی کن.")
        await q.message.reply_text(
            "📡 آهنگ به پخش RTMP اضافه شد. اگر صفحه پخش تلگرام باز است، گزینه «Start Streaming» را بزن.\n"
            f"آهنگ جاری: {status.get('current') or item['title']}\n"
            "این حالت یک‌طرفه است؛ اعضای گروه نمی‌توانند در همان تماس صحبت کنند.",
            reply_markup=rtmp_controls_markup(),
        )
    elif d.startswith("rctrl:"):
        if chat_type not in (ChatType.GROUP, ChatType.SUPERGROUP):
            return await q.message.reply_text("کنترل RTMP فقط داخل گروه فعال است.")
        if not rtmp_enabled_for(q.message.chat.id):
            return await q.message.reply_text("RTMP برای این گروه تنظیم نشده است.")
        if not await require_group_admin(u, ctx):
            return
        command = d.split(":", 1)[1]
        if command == "skip":
            started = await rtmp_player.skip(q.message.chat.id)
            await q.message.reply_text("آهنگ بعدی شروع شد." if started else "آهنگ دیگری در صف نیست.")
        elif command == "stop":
            await rtmp_player.stop(q.message.chat.id)
            await q.message.reply_text("پخش RTMP متوقف شد. پایان تماس را از داخل تلگرام انجام بده.")
        else:
            await q.message.reply_text("فرمان RTMP نامعتبر است.")
    elif d.startswith("rjplay:"):
        if chat_type not in (ChatType.GROUP, ChatType.SUPERGROUP):
            return await q.message.reply_text("این دکمه را داخل گروه استفاده کن.")
        parts = d.split(":")
        if (
            len(parts) != 5
            or not parts[1].isdigit()
            or parts[3] not in {"0", "1"}
            or parts[4] not in {"0", "1"}
        ):
            return await q.message.reply_text("درخواست پخش معتبر نیست.")
        track_id, token, can_play, can_download = parts[1], parts[2], parts[3], parts[4]
        session = search_sessions.get(token)
        if (
            not session
            or time.monotonic() - session["created_at"] > SEARCH_SESSION_TTL
            or session["chat_id"] != q.message.chat.id
            or session["user_id"] != uid
        ):
            search_sessions.pop(token, None)
            return await q.message.reply_text("این نتیجه منقضی شده یا متعلق به درخواست‌کننده نیست؛ دوباره جست‌وجو کن.")
        if can_play != "1":
            return await q.message.reply_text("برای این قطعه لینک صوتی قابل‌پخش پیدا نشد.")
        marker = f"#NAVA_PLAY:RADIOJAVAN:{track_id}"
        entity = MessageEntity(type=MessageEntity.SPOILER, offset=0, length=len(marker))
        await ctx.bot.send_message(chat_id=q.message.chat.id, text=marker, entities=[entity])
        download_callback = (
            f"rjdown:{track_id}:{token}"
            if can_download == "1" and RADIOJAVAN_FILE_DELIVERY_APPROVED else None
        )
        await q.message.reply_text(
            "🎶 کنترل پخش ویس‌چت",
            reply_markup=playback_controls_markup(download_callback),
        )
    elif d.startswith("rjdown:"):
        if chat_type not in (ChatType.GROUP, ChatType.SUPERGROUP):
            return await q.message.reply_text("ارسال فایل فقط داخل گروه امکان‌پذیر است.")
        parts = d.split(":")
        if len(parts) != 3 or not parts[1].isdigit():
            return await q.message.reply_text("درخواست ارسال فایل معتبر نیست.")
        track_id, token = parts[1], parts[2]
        session = search_sessions.get(token)
        if (
            not RADIOJAVAN_FILE_DELIVERY_APPROVED
            or not session
            or time.monotonic() - session["created_at"] > SEARCH_SESSION_TTL
            or session["chat_id"] != q.message.chat.id
            or session["user_id"] != uid
        ):
            search_sessions.pop(token, None)
            return await q.message.reply_text("ارسال فایل برای این نتیجه فعال نیست؛ تنظیم مجوز و نتیجه را بررسی کن.")
        marker = f"#NAVA_DOWNLOAD:RADIOJAVAN:{track_id}"
        entity = MessageEntity(type=MessageEntity.SPOILER, offset=0, length=len(marker))
        await ctx.bot.send_message(chat_id=q.message.chat.id, text=marker, entities=[entity])
        await q.message.reply_text("درخواست دانلود و ارسال فایل ثبت شد.")
    elif d.startswith("jamplay:"):
        if chat_type not in (ChatType.GROUP, ChatType.SUPERGROUP):
            return await q.message.reply_text("این دکمه را در گروه استفاده کن.")
        parts = d.split(":")
        if len(parts) != 4 or not parts[1].isdigit() or parts[3] not in {"0", "1"}:
            return await q.message.reply_text("درخواست پخش معتبر نیست.")
        track_id, token, can_download = parts[1], parts[2], parts[3]
        session = search_sessions.get(token)
        if (
            not session
            or time.monotonic() - session["created_at"] > SEARCH_SESSION_TTL
            or session["chat_id"] != q.message.chat.id
            or session["user_id"] != uid
        ):
            search_sessions.pop(token, None)
            return await q.message.reply_text("این نتیجه منقضی شده یا متعلق به درخواست‌کننده نیست؛ دوباره جست‌وجو کن.")
        marker = f"#NAVA_PLAY:JAMENDO:{track_id}"
        entity = MessageEntity(type=MessageEntity.SPOILER, offset=0, length=len(marker))
        await ctx.bot.send_message(chat_id=q.message.chat.id, text=marker, entities=[entity])
        download_callback = (
            f"jamdown:{track_id}:{token}"
            if can_download == "1"
            and os.getenv("JAMENDO_FILE_DELIVERY_APPROVED", "").strip().lower() in {"1", "true", "yes", "on"}
            else None
        )
        await q.message.reply_text(
            "🎶 کنترل پخش ویس‌چت",
            reply_markup=playback_controls_markup(download_callback),
        )
    elif d.startswith("jamdown:"):
        if chat_type not in (ChatType.GROUP, ChatType.SUPERGROUP):
            return await q.message.reply_text("ارسال فایل فقط داخل گروه انجام می‌شود.")
        parts = d.split(":")
        if len(parts) != 3 or not parts[1].isdigit():
            return await q.message.reply_text("درخواست ارسال فایل معتبر نیست.")
        track_id, token = parts[1], parts[2]
        session = search_sessions.get(token)
        if not session or time.monotonic() - session["created_at"] > SEARCH_SESSION_TTL:
            search_sessions.pop(token, None)
            return await q.message.reply_text("مهلت این درخواست تمام شده؛ دوباره آهنگ را جست‌وجو کن.")
        if session["chat_id"] != q.message.chat.id or session["user_id"] != uid:
            return await q.message.reply_text("فقط درخواست‌کنندهٔ اصلی می‌تواند فایل این نتیجه را دریافت کند.")
        try:
            item = await asyncio.to_thread(fetch_track, track_id)
        except JamendoError:
            return await q.message.reply_text("این آهنگ دیگر در دسترس نیست یا مجوز پخشش تأیید نشد.")
        if not can_download_track(item):
            return await q.message.reply_text("ارسال فایل برای این آهنگ مجاز یا فعال نیست.")
        marker = f"#NAVA_DOWNLOAD:JAMENDO:{track_id}"
        entity = MessageEntity(type=MessageEntity.SPOILER, offset=0, length=len(marker))
        await ctx.bot.send_message(chat_id=q.message.chat.id, text=marker, entities=[entity])
        await q.message.reply_text("درخواست ارسال فایل به همراه ارسال شد؛ نتیجهٔ ارسال جداگانه اعلام می‌شود.")
    elif d=="library":
        await show_list(q.message,find_tracks(""),"کتابخانه آهنگ‌ها:")
    elif d.startswith("track:"):
        t=track(int(d.split(":")[1]))
        if t:
            txt=f"🎵 {t['title']}\n"
            if t["artist"]: txt+=f"🎤 {t['artist']}\n"
            txt+=f"▶️ {t['plays']} بار ارسال شده است."
            await q.message.reply_text(txt,reply_markup=track_menu(t["id"],chat_type))
        else: await q.message.reply_text("این آهنگ پیدا نشد.")
    elif d.startswith("send:"):
        tid=int(d.split(":")[1]); t=track(tid)
        if not t: return await q.message.reply_text("آهنگ پیدا نشد.")
        await ctx.bot.send_audio(chat_id=q.message.chat.id,audio=t["file_id"],title=t["title"],
                                 performer=t["artist"] or None,caption="🎶 "+t["title"])
        with db() as c:
            c.execute("UPDATE tracks SET plays=plays+1 WHERE id=?", (tid,))
            c.execute("INSERT INTO history(user_id,track_id) VALUES(?,?)", (uid,tid))
    elif d.startswith("fav:"):
        tid=int(d.split(":")[1])
        with db() as c:
            exists=c.execute("SELECT 1 FROM favorites WHERE user_id=? AND track_id=?",(uid,tid)).fetchone()
            if exists:
                c.execute("DELETE FROM favorites WHERE user_id=? AND track_id=?",(uid,tid)); msg="از علاقه‌مندی‌ها حذف شد."
            else:
                c.execute("INSERT OR IGNORE INTO favorites(user_id,track_id) VALUES(?,?)",(uid,tid)); msg="به علاقه‌مندی‌ها اضافه شد."
        await q.message.reply_text(msg)
    elif d=="favs":
        with db() as c: rows=c.execute("SELECT t.* FROM tracks t JOIN favorites f ON f.track_id=t.id WHERE f.user_id=? ORDER BY f.created_at DESC LIMIT ?",(uid,LIMIT)).fetchall()
        await show_list(q.message,rows,"علاقه‌مندی‌های تو:")
    elif d=="history":
        with db() as c: rows=c.execute("SELECT t.* FROM history h JOIN tracks t ON t.id=h.track_id WHERE h.user_id=? ORDER BY h.played_at DESC LIMIT ?",(uid,LIMIT)).fetchall()
        await show_list(q.message,rows,"تاریخچه پخش:")
    elif d=="pls":
        with db() as c: rows=c.execute("SELECT * FROM playlists WHERE user_id=? ORDER BY id DESC",(uid,)).fetchall()
        buttons=[[B("📂 "+p["name"],callback_data=f"pl:{p['id']}")] for p in rows]
        buttons += [[B("➕ ساخت پلی‌لیست",callback_data="newpl")],[B("⬅️ منو",callback_data="menu")]]
        await q.message.reply_text("پلی‌لیست‌های تو:",reply_markup=K(buttons))
    elif d=="newpl":
        ctx.user_data["new_playlist"]=True
        await q.message.reply_text("نام پلی‌لیست را بفرست:")
    elif d.startswith("pladd:"):
        tid=int(d.split(":")[1])
        with db() as c: rows=c.execute("SELECT * FROM playlists WHERE user_id=? ORDER BY id DESC",(uid,)).fetchall()
        if not rows: await q.message.reply_text("اول از بخش پلی‌لیست‌ها یک پلی‌لیست بساز.")
        else: await q.message.reply_text("انتخاب پلی‌لیست:",reply_markup=K([[B(p["name"],callback_data=f"plto:{tid}:{p['id']}")] for p in rows]))
    elif d.startswith("plto:"):
        _,tid,pid=d.split(":")
        with db() as c:
            owned=c.execute("SELECT id FROM playlists WHERE id=? AND user_id=?",(int(pid),uid)).fetchone()
            if not owned: return await q.message.reply_text("پلی‌لیست پیدا نشد.")
            pos=c.execute("SELECT COALESCE(MAX(position),0)+1 n FROM playlist_tracks WHERE playlist_id=?",(int(pid),)).fetchone()["n"]
            c.execute("INSERT OR IGNORE INTO playlist_tracks(playlist_id,track_id,position) VALUES(?,?,?)",(int(pid),int(tid),pos))
        await q.message.reply_text("✅ به پلی‌لیست اضافه شد.")
    elif d.startswith("pl:"):
        pid=int(d.split(":")[1])
        with db() as c:
            p=c.execute("SELECT * FROM playlists WHERE id=? AND user_id=?",(pid,uid)).fetchone()
            rows=c.execute("SELECT t.* FROM playlist_tracks pt JOIN tracks t ON t.id=pt.track_id WHERE pt.playlist_id=? ORDER BY pt.position LIMIT ?",(pid,LIMIT)).fetchall()
        await show_list(q.message,rows,"آهنگ‌های پلی‌لیست "+p["name"]+":" if p else "پلی‌لیست پیدا نشد:")
    elif d.startswith("qadd:"):
        if chat_type not in (ChatType.GROUP,ChatType.SUPERGROUP):
            return await q.message.reply_text("افزودن به صف فقط داخل گروه امکان‌پذیر است.")
        tid=int(d.split(":")[1])
        with db() as c:
            pos=c.execute("SELECT COALESCE(MAX(position),0)+1 n FROM group_queue WHERE chat_id=?",(q.message.chat.id,)).fetchone()["n"]
            c.execute("INSERT INTO group_queue(chat_id,user_id,track_id,position) VALUES(?,?,?,?)",(q.message.chat.id,uid,tid,pos))
        await q.message.reply_text(f"✅ به صف گروه اضافه شد؛ جایگاه {pos}.")
    elif d.startswith("vctrl:"):
        if chat_type not in (ChatType.GROUP, ChatType.SUPERGROUP):
            return await q.message.reply_text("کنترل پخش فقط داخل گروه فعال است.")
        command = d.split(":", 1)[1]
        allowed_commands = {
            "pause", "resume", "stop", "skip", "queue", "now",
            "volume_up", "volume_down", "mute",
        }
        if command not in allowed_commands:
            return await q.message.reply_text("این فرمان کنترل معتبر نیست.")
        if command not in {"queue", "now"} and not owner(uid):
            try:
                member = await ctx.bot.get_chat_member(q.message.chat.id, uid)
            except Exception:
                log.exception("Could not verify playback controller permissions")
                return await q.message.reply_text("دسترسی کنترل پخش بررسی نشد.")
            if member.status not in ("administrator", "creator"):
                return await q.message.reply_text("کنترل توقف و تنظیم صدا فقط برای مدیران گروه فعال است.")
        await send_bridge_marker(ctx.bot, q.message.chat.id, command)
    elif d=="stats":
        with db() as c:
            users=c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
            tracks=c.execute("SELECT COUNT(*) n FROM tracks").fetchone()["n"]
            plays=c.execute("SELECT COALESCE(SUM(plays),0) n FROM tracks").fetchone()["n"]
            referrals=c.execute("SELECT COUNT(*) n FROM users WHERE invited_by=?", (uid,)).fetchone()["n"]
        await q.message.reply_text(f"📊 آمار ربات جدید\nکاربران: {users}\nآهنگ‌ها: {tracks}\nارسال‌ها: {plays}\nدعوت‌های تو: {referrals}")
    elif d=="invite":
        me=await ctx.bot.get_me()
        await q.message.reply_text(f"لینک دعوت اختصاصی تو:\nhttps://t.me/{me.username}?start=ref_{uid}")
    elif d=="help":
        await help_cmd(u,ctx)


async def chatid_cmd(u,ctx):
    chat = u.effective_chat
    if chat is None:
        return
    await u.effective_message.reply_text(f"شناسه این گفتگو: {chat.id}")


async def rtmp_status_cmd(u, ctx):
    chat = u.effective_chat
    if chat is None or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return await u.effective_message.reply_text("وضعیت RTMP فقط داخل گروه نمایش داده می‌شود.")
    if not rtmp_enabled_for(chat.id):
        return await u.effective_message.reply_text("RTMP برای این گروه تنظیم نشده است.")
    status = rtmp_player.status(chat.id)
    lines = ["📡 وضعیت پخش RTMP"]
    if status["active"]:
        lines.append("در حال پخش: " + (status["current"] or "آهنگ"))
    else:
        lines.append("اکنون پخشی فعال نیست.")
    if status["queued"]:
        lines.append("صف بعدی:")
        lines.extend(f"{index}. {title}" for index, title in enumerate(status["queued"], 1))
    if status.get("last_error"):
        lines.append("آخرین وضعیت خطا: " + status["last_error"])
    await u.effective_message.reply_text("\n".join(lines), reply_markup=rtmp_controls_markup())


async def rtmp_skip_cmd(u, ctx):
    if not await require_group_admin(u, ctx):
        return
    chat = u.effective_chat
    if not rtmp_enabled_for(chat.id):
        return await u.effective_message.reply_text("RTMP برای این گروه تنظیم نشده است.")
    started = await rtmp_player.skip(chat.id)
    await u.effective_message.reply_text("آهنگ بعدی شروع شد." if started else "آهنگ دیگری در صف نیست.")


async def rtmp_stop_cmd(u, ctx):
    if not await require_group_admin(u, ctx):
        return
    chat = u.effective_chat
    if not rtmp_enabled_for(chat.id):
        return await u.effective_message.reply_text("RTMP برای این گروه تنظیم نشده است.")
    await rtmp_player.stop(chat.id)
    await u.effective_message.reply_text("پخش RTMP متوقف شد. پایان تماس را از داخل تلگرام انجام بده.")


async def queue_cmd(u,ctx):
    await send_bridge_control(u, ctx, "queue", require_admin=False)


async def now_cmd(u,ctx):
    await send_bridge_control(u, ctx, "now", require_admin=False)


async def skip_cmd(u,ctx):
    await send_bridge_control(u, ctx, "skip")


async def require_group_admin(u,ctx):
    chat = u.effective_chat
    user = u.effective_user
    if chat is None or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await u.effective_message.reply_text("این دستور فقط داخل گروه قابل استفاده است.")
        return False
    if user is not None and owner(user.id):
        return True
    try:
        member = await ctx.bot.get_chat_member(chat.id, user.id)
    except Exception:
        log.exception("Could not verify group administrator status")
        await u.effective_message.reply_text("نتوانستم دسترسی مدیر گروه را بررسی کنم.")
        return False
    if member.status not in ("administrator", "creator"):
        await u.effective_message.reply_text("این دستور فقط برای مدیران گروه فعال است.")
        return False
    return True


async def next_cmd(u,ctx):
    if not await require_group_admin(u,ctx):
        return
    chat = u.effective_chat
    with db() as c:
        row = c.execute(
            "SELECT q.id AS queue_id,q.user_id AS queued_by,q.position AS queue_position,t.* "
            "FROM group_queue q JOIN tracks t ON t.id=q.track_id "
            "WHERE q.chat_id=? ORDER BY q.position LIMIT 1",
            (chat.id,),
        ).fetchone()
    if not row:
        return await u.effective_message.reply_text("صف خالی است.")
    marker = f"#NAVA_PLAY:{row['queue_id']}"
    caption = marker + "\n🎵 " + row["title"]
    entities = [MessageEntity(type=MessageEntity.SPOILER, offset=0, length=len(marker))]
    try:
        await ctx.bot.send_audio(
            chat_id=chat.id, audio=row["file_id"], title=row["title"],
            performer=row["artist"] or None, caption=caption, caption_entities=entities,
        )
    except Exception:
        log.exception("Failed to send queued track")
        return await u.effective_message.reply_text("ارسال آهنگ ناموفق بود؛ مورد از صف حذف نشد.")
    with db() as c:
        c.execute("DELETE FROM group_queue WHERE id=?", (row["queue_id"],))
        c.execute(
            "UPDATE group_queue SET position=position-1 WHERE chat_id=? AND position>?",
            (chat.id, row["queue_position"]),
        )
        c.execute("UPDATE tracks SET plays=plays+1 WHERE id=?", (row["id"],))
        c.execute("INSERT INTO history(user_id,track_id) VALUES(?,?)",
                  (row["queued_by"] or u.effective_user.id, row["id"]))
    await u.effective_message.reply_text(
        "✅ آهنگ به گروه ارسال شد. همراه پخش زنده در صورت فعال بودن، آن را به ویس‌چت منتقل می‌کند."
    )


async def send_bridge_control(u,ctx,command,require_admin=True):
    if require_admin and not await require_group_admin(u,ctx):
        return
    if u.effective_chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return await u.effective_message.reply_text("این دستور فقط داخل گروه قابل استفاده است.")
    marker = f"#NAVA_CTRL:{command}"
    entity = MessageEntity(type=MessageEntity.SPOILER, offset=0, length=len(marker))
    await ctx.bot.send_message(
        chat_id=u.effective_chat.id, text=marker, entities=[entity]
    )
    await u.effective_message.reply_text(
        "فرمان کنترل ارسال شد؛ برای اجرا، همراه PyTgCalls باید آنلاین و عضو این گروه باشد."
    )


async def pause_cmd(u,ctx):
    await send_bridge_control(u,ctx,"pause")


async def resume_cmd(u,ctx):
    await send_bridge_control(u,ctx,"resume")


async def stop_cmd(u,ctx):
    await send_bridge_control(u,ctx,"stop")


async def volume_cmd(u,ctx):
    if not ctx.args or not ctx.args[0].isdigit():
        return await u.effective_message.reply_text("روش استفاده: /volume 50 (عدد 0 تا 200)")
    level = int(ctx.args[0])
    if not 0 <= level <= 200:
        return await u.effective_message.reply_text("میزان صدا باید بین 0 تا 200 باشد.")
    await send_bridge_control(u,ctx,f"volume:{level}")


async def mute_cmd(u,ctx):
    await send_bridge_control(u,ctx,"mute")


async def admin_cmd(u,ctx):
    if not owner(u.effective_user.id):
        return await u.effective_message.reply_text("این دستور فقط برای مدیر اصلی فعال است.")
    with db() as c:
        users=c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        tracks=c.execute("SELECT COUNT(*) n FROM tracks").fetchone()["n"]
        queue=c.execute("SELECT COUNT(*) n FROM group_queue").fetchone()["n"]
    await u.effective_message.reply_text(
        f"پنل مدیریت\\nکاربران: {users}\\nآهنگ‌ها: {tracks}\\nموارد صف: {queue}\\n"
        "برای افزودن آهنگ، فایل صوتی را در گفت‌وگوی خصوصی بفرست و کپشن «آهنگ - خواننده» بگذار.\\n"
        "برای دریافت نسخه پشتیبان پایگاه داده در همین گفت‌وگوی خصوصی /backup را اجرا کن."
    )


async def backup_cmd(u,ctx):
    user = u.effective_user
    if user is None or not owner(user.id):
        return await u.effective_message.reply_text("این دستور فقط برای مدیر اصلی فعال است.")
    if u.effective_chat.type != ChatType.PRIVATE:
        return await u.effective_message.reply_text("برای امنیت، /backup را در گفت‌وگوی خصوصی ربات اجرا کن.")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    backup_path = Path(tempfile.gettempdir()) / f"new_bot_backup_{user.id}_{stamp}.sqlite3"
    try:
        with sqlite3.connect(DB_PATH) as source, sqlite3.connect(backup_path) as target:
            source.backup(target)
        with backup_path.open("rb") as backup_file:
            await ctx.bot.send_document(
                chat_id=user.id,
                document=backup_file,
                filename=backup_path.name,
                caption="نسخه پشتیبان پایگاه داده ربات جدید",
            )
    except Exception:
        log.exception("Database backup failed")
        await u.effective_message.reply_text("ساخت نسخه پشتیبان ناموفق بود.")
    finally:
        backup_path.unlink(missing_ok=True)


async def post_init(app):
    # Polling cannot run while a webhook is configured for this token.
    await app.bot.delete_webhook(drop_pending_updates=False)


async def error_handler(update, context):
    log.exception("Unhandled bot error while processing update", exc_info=context.error)


def main():
    if not TOKEN:
        raise SystemExit("Set BOT_TOKEN in the host's secret environment variables.")
    if not OWNERS:
        log.warning("OWNER_IDS is empty; song uploads and /admin are disabled.")
    init_db()
    app=Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_error_handler(error_handler)
    for cmd,fn in [
        ("start",start),("help",help_cmd),("privacy",privacy_cmd),
        ("delete_my_data",delete_my_data_cmd),("search",search_cmd),("play",play_cmd),
        ("queue",queue_cmd),("now",now_cmd),("skip",skip_cmd),("next",next_cmd),
        ("chatid",chatid_cmd),("pause",pause_cmd),("resume",resume_cmd),
        ("stop",stop_cmd),("volume",volume_cmd),("mute",mute_cmd),
        ("rtmp_status",rtmp_status_cmd),("rtmp_skip",rtmp_skip_cmd),("rtmp_stop",rtmp_stop_cmd),
        ("admin",admin_cmd),("backup",backup_cmd),
    ]:
        app.add_handler(CommandHandler(cmd,fn))
    app.add_handler(CallbackQueryHandler(callback))
    app.add_handler(MessageHandler(filters.AUDIO,audio_message))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,text_message))
    log.info("New Bot polling bot is starting")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__=="__main__":
    main()
