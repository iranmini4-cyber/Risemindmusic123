"""New Bot: free Telegram Bot API polling edition.
Live voice-chat streaming is a separate PyTgCalls/MTProto service.
"""
import asyncio
import logging
import os
import re
import sqlite3
import tempfile
import secrets
import time
from datetime import datetime, timedelta, timezone
from contextlib import contextmanager
from pathlib import Path

from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K, MessageEntity, Update
from telegram.constants import ChatType
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from jamendo_catalog import JamendoError, can_download_track, fetch_track, search_tracks_page
from radiojavan_catalog import RadioJavanError, search_tracks as search_radiojavan_tracks
from music_query import is_persian_query, normalize_music_query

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
        CREATE TABLE IF NOT EXISTS bot_settings(setting_key TEXT PRIMARY KEY, setting_value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS voicechat_companion_groups(chat_id INTEGER PRIMARY KEY, granted_at TEXT DEFAULT CURRENT_TIMESTAMP);
        """)
        group_queue_columns = {
            row["name"] for row in c.execute("PRAGMA table_info(group_queue)").fetchall()
        }
        if "dispatched_at" not in group_queue_columns:
            c.execute("ALTER TABLE group_queue ADD COLUMN dispatched_at TEXT")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_group_queue_dispatch "
            "ON group_queue(chat_id,dispatched_at,position)"
        )


def get_setting(key, default=None):
    with db() as c:
        row = c.execute("SELECT setting_value FROM bot_settings WHERE setting_key=?", (key,)).fetchone()
    return row["setting_value"] if row else default


def set_setting(key, value):
    with db() as c:
        c.execute(
            "INSERT INTO bot_settings(setting_key,setting_value) VALUES(?,?) "
            "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",
            (key, str(value)),
        )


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


MAX_SAVED_QUEUE_PER_CHAT = 25


def enqueue_group_track(chat_id, user_id, track_id):
    """Atomically append a track, enforcing the same 25-item cap as the player."""
    with db() as c:
        cursor = c.execute(
            "INSERT INTO group_queue(chat_id,user_id,track_id,position) "
            "SELECT ?,?,?,COALESCE(MAX(position),0)+1 FROM group_queue "
            "WHERE chat_id=? HAVING COUNT(*) < ?",
            (chat_id, user_id, track_id, chat_id, MAX_SAVED_QUEUE_PER_CHAT),
        )
        if cursor.rowcount != 1:
            raise OverflowError("The group queue is full.")
        row = c.execute(
            "SELECT position FROM group_queue WHERE id=?",
            (cursor.lastrowid,),
        ).fetchone()
        return row["position"]


def acknowledge_group_queue(chat_id, queue_id, accepted=True):
    """Delete an acknowledged delivery or make a rejected item eligible for retry."""
    with db() as c:
        row = c.execute(
            "SELECT user_id,track_id,position FROM group_queue "
            "WHERE id=? AND chat_id=? AND dispatched_at IS NOT NULL",
            (queue_id, chat_id),
        ).fetchone()
        if not row:
            return False

        if not accepted:
            return c.execute(
                "UPDATE group_queue SET dispatched_at=NULL WHERE id=? AND chat_id=?",
                (queue_id, chat_id),
            ).rowcount == 1

        deleted = c.execute(
            "DELETE FROM group_queue WHERE id=? AND chat_id=?",
            (queue_id, chat_id),
        ).rowcount
        if not deleted:
            return False
        c.execute(
            "UPDATE group_queue SET position=position-1 "
            "WHERE chat_id=? AND position>?",
            (chat_id, row["position"]),
        )
        c.execute("UPDATE tracks SET plays=plays+1 WHERE id=?", (row["track_id"],))
        c.execute(
            "INSERT INTO history(user_id,track_id) VALUES(?,?)",
            (row["user_id"] or 0, row["track_id"]),
        )
        return True


async def send_saved_queue_summary(message, chat_id):
    """Display the persistent library queue; the companion separately displays live playback."""
    with db() as c:
        rows = c.execute(
            "SELECT q.position,t.title,t.artist FROM group_queue q "
            "JOIN tracks t ON t.id=q.track_id WHERE q.chat_id=? "
            "ORDER BY q.position,q.id LIMIT 10",
            (chat_id,),
        ).fetchall()

    if rows:
        lines = ["📚 صف ذخیره‌شده کتابخانه:"]
        lines.extend(
            f"{row['position']}. {row['title']}"
            + (f" — {row['artist']}" if row["artist"] else "")
            for row in rows
        )
    else:
        lines = ["📚 صف ذخیره‌شده کتابخانه خالی است."]
    lines.append("وضعیت آهنگ جاری و صف آنلاین در پیام جداگانهٔ همراه پخش نمایش داده می‌شود.")
    await message.reply_text("\n".join(lines))


def menu():
    """Main menu with a prominent Telegram-styled add-to-group deep link."""
    return K([
        [B("➕ افزودن به گروه", url="https://t.me/NavaMusicOfficialBot?startgroup=add", style="primary")],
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
    if arg == "nava_companion":
        user = u.effective_user
        if user is None or u.effective_chat.type != ChatType.PRIVATE:
            return
        current = get_setting("voicechat_companion_id")
        if current and int(current) == user.id:
            await u.effective_message.reply_text("✅ این حساب از قبل به‌عنوان پخش‌کننده نوا موزیک ثبت و تأیید شده است.")
            return
        if current and int(current) != user.id:
            await u.effective_message.reply_text(
                "یک حساب پخش‌کننده قبلاً ثبت شده است. برای تعویض آن، مالک ربات باید در گفت‌وگوی خصوصی /voicechat_reset را اجرا کند."
            )
            return
        pending = get_setting("voicechat_companion_pending_id")
        if pending and int(pending) != user.id:
            await u.effective_message.reply_text(
                "درخواست ثبت حساب دیگری در انتظار تأیید مالک ربات است. بعد از تعیین تکلیف آن دوباره تلاش کن."
            )
            return
        is_new_request = pending is None
        set_setting("voicechat_companion_pending_id", user.id)
        if is_new_request:
            sent = 0
            keyboard = K([[
                B("✅ تأیید این حساب", callback_data=f"vcpair:approve:{user.id}"),
                B("رد درخواست", callback_data=f"vcpair:reject:{user.id}"),
            ]])
            for owner_id in OWNERS:
                try:
                    await ctx.bot.send_message(
                        chat_id=owner_id,
                        text=(
                            "درخواست ثبت حساب پخش‌کننده نوا موزیک\n"
                            f"نام: {user.full_name}\n"
                            f"نام کاربری: @{user.username or 'ندارد'}\n"
                            f"شناسه: {user.id}\n\n"
                            "اگر این همان حسابی است که خودت برای پخش انتخاب کرده‌ای، تأیید کن."
                        ),
                        reply_markup=keyboard,
                    )
                    sent += 1
                except Exception:
                    log.exception("Could not send companion approval request to owner %s", owner_id)
            if not sent:
                with db() as c:
                    c.execute("DELETE FROM bot_settings WHERE setting_key='voicechat_companion_pending_id'")
                await u.effective_message.reply_text(
                    "ربات نتوانست درخواست را به مالک ارسال کند. مقدار OWNER_IDS و گفت‌وگوی خصوصی مالک با ربات باید تنظیم باشد."
                )
                return
        await u.effective_message.reply_text(
            "درخواست ثبت این حساب برای مالک نوا موزیک فرستاده شد. پس از یک تأیید اولیه، دعوت به گروه و تنظیم مجوزها خودکار انجام می‌شود."
        )
        return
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
        "• آهنگ‌های «افزودن به صف گروه» پس از پایان پخش به‌صورت خودکار نوبت می‌گیرند؛ /next مورد بعدی صف کتابخانه را دستی وارد صف زنده می‌کند.\n"
        "• کنترل مدیر گروه: /skip، /pause، /resume، /stop و /volume 50.\n"
        "• سیاست حریم خصوصی: /privacy؛ حذف اطلاعات حساب: /delete_my_data.\n"
        "• در گروه، فرمان‌ها و دکمه‌های پخش فقط برای مدیران همان گروه و مالک نوا موزیک فعال هستند.\n\n"
        "وقتی آهنگ را برای ویس‌چت انتخاب کنی، همراه MTProto/PyTgCalls به گروه می‌پیوندد؛ اگر تماس صوتی فعال نباشد و حساب همراه مجوز مدیریت تماس داشته باشد، خودش تماس را ایجاد می‌کند و پخش را شروع می‌کند. " 
        "حساب پخش‌کننده پس از تأیید اولیه مالک، به گروه دعوت و فقط مجوز مدیریت ویس‌چت را دریافت می‌کند.",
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
    query = normalize_music_query(query)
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
            f"برای «{query}» در آرشیو مجاز فعلی نتیجه‌ای پیدا نشد. نام کامل خواننده یا عنوان آهنگ را امتحان کن."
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
    """Search Radio Javan first; fall back when results have no usable delivery option."""
    query = normalize_music_query(query)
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
        results = await asyncio.to_thread(search_radiojavan_tracks, query, 8)
    except RadioJavanError as exc:
        log.warning("Iranian music catalogue search unavailable: %s", exc)
        if is_persian_query(query):
            await message.reply_text("جست‌وجوی موسیقی ایرانی فعلاً پاسخ نداد؛ کمی بعد دوباره امتحان کن.")
        elif os.getenv("JAMENDO_CLIENT_ID", "").strip():
            await show_jamendo_results(message, query, requester_id=requester_id, enforce_cooldown=False)
        else:
            await message.reply_text("جست‌وجوی موسیقی فعلاً در دسترس نیست.")
        return

    if results:
        usable_results = [
            item for item in results
            if item.get("playback_available")
            or (
                RADIOJAVAN_FILE_DELIVERY_APPROVED
                and item.get("download_available")
            )
        ]
        if not usable_results:
            if not is_persian_query(query) and os.getenv("JAMENDO_CLIENT_ID", "").strip():
                await show_jamendo_results(
                    message, query, requester_id=requester_id, enforce_cooldown=False
                )
                return

            lines = [f"برای «{query}» نتیجه پیدا شد، اما لینک صوتی قابل‌پخش در دسترس نیست."]
            lines.extend(
                f"{index}. {item['title']} — {item['artist']}"
                for index, item in enumerate(results, start=1)
            )
            lines.append("برای پخش این عنوان، نسخه‌ای با مجوز و لینک صوتی معتبر لازم است.")
            await message.reply_text("\n".join(lines), disable_web_page_preview=True)
            return

        results = usable_results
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
                row = []
                if item.get("playback_available"):
                    row.append(
                        B(
                            "🎧 پخش در ویس‌چت",
                            callback_data=f"rjplay:{item['id']}:{search_token}:1:{int(item.get('download_available', False))}",
                        )
                    )
                if (
                    RADIOJAVAN_FILE_DELIVERY_APPROVED
                    and item.get("download_available")
                    and search_token
                ):
                    row.append(
                        B("📥 دانلود و ارسال", callback_data=f"rjdown:{item['id']}:{search_token}")
                    )
                if row:
                    buttons.append(row)

        if message.chat.type == ChatType.PRIVATE:
            lines.extend(["", "برای پخش در ویس‌چت یا دریافت فایل، جست‌وجو را داخل گروه انجام بده."])
        await message.reply_text(
            "\n".join(lines),
            reply_markup=K(buttons) if buttons else None,
            disable_web_page_preview=True,
        )
        return

    if not is_persian_query(query) and os.getenv("JAMENDO_CLIENT_ID", "").strip():
        await show_jamendo_results(message, query, requester_id=requester_id, enforce_cooldown=False)
    else:
        await message.reply_text(
            f"برای «{query}» در آرشیو موسیقی ایرانی نتیجه‌ای پیدا نشد. نام کامل خواننده یا عنوان آهنگ را امتحان کن."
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
    if u.effective_chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        if not await require_group_admin(u, ctx):
            return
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

    if u.effective_chat.type == ChatType.PRIVATE:
        companion_raw = get_setting("voicechat_companion_id")
        if companion_raw and int(companion_raw) == uid:
            delivery_match = re.fullmatch(r"#NAVA_(ACK|NACK):(-?\d+):(\d+)", value)
            if delivery_match:
                action, chat_text, queue_text = delivery_match.groups()
                chat_id, queue_id = int(chat_text), int(queue_text)
                with db() as c:
                    registered = c.execute(
                        "SELECT 1 FROM voicechat_companion_groups WHERE chat_id=?",
                        (chat_id,),
                    ).fetchone()
                if not registered:
                    log.warning("Ignored companion delivery response for unregistered group %s", chat_id)
                    return
                accepted = action == "ACK"
                updated = acknowledge_group_queue(chat_id, queue_id, accepted=accepted)
                if accepted:
                    log.info("Companion acknowledged queued track %s for group %s", queue_id, chat_id)
                elif updated:
                    log.warning("Companion rejected queued track %s for group %s; it remains queued", queue_id, chat_id)
                    try:
                        await ctx.bot.send_message(
                            chat_id,
                            "انتقال آهنگ ناموفق شد؛ مورد در صف ذخیره‌شده باقی ماند. برای تلاش دوباره /next را اجرا کن.",
                        )
                    except Exception:
                        log.exception("Could not report companion delivery failure for %s", chat_id)
                return

            next_match = re.fullmatch(r"#NAVA_NEXT:(-?\d+)", value)
            if next_match:
                chat_id = int(next_match.group(1))
                with db() as c:
                    registered = c.execute(
                        "SELECT 1 FROM voicechat_companion_groups WHERE chat_id=?",
                        (chat_id,),
                    ).fetchone()
                if not registered:
                    log.warning("Ignored saved-queue request for unregistered group %s", chat_id)
                    return
                try:
                    sent = await dispatch_saved_queue_track(ctx.bot, chat_id)
                    if not sent:
                        with db() as c:
                            pending = c.execute(
                                "SELECT COUNT(*) AS n FROM group_queue WHERE chat_id=?",
                                (chat_id,),
                            ).fetchone()["n"]
                        if pending:
                            log.info("Group %s has a library item awaiting delivery acknowledgement", chat_id)
                except Exception:
                    log.exception("Could not dispatch saved group queue for %s", chat_id)
                return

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
    if u.effective_chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        if not await require_group_admin(u, ctx):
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


async def is_group_admin_or_owner(bot, chat_id, user_id):
    """Return True only for the configured bot owner or a Telegram group admin."""
    if user_id is None:
        return False
    if owner(user_id):
        return True
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except Exception:
        log.exception("Could not verify group administrator status for callback")
        return False
    return member.status in ("administrator", "creator")


async def callback(u: Update,ctx: ContextTypes.DEFAULT_TYPE):
    q=u.callback_query
    await q.answer()
    d=q.data or ""
    uid=q.from_user.id
    chat_type=q.message.chat.type
    protected_group_callbacks = (
        "jamnext:", "rjplay:", "rjdown:", "jamplay:", "jamdown:",
        "send:", "qadd:", "vctrl:",
    )
    if (
        chat_type in (ChatType.GROUP, ChatType.SUPERGROUP)
        and d.startswith(protected_group_callbacks)
        and not await is_group_admin_or_owner(ctx.bot, q.message.chat.id, uid)
    ):
        return await q.message.reply_text("فقط مدیران گروه و مالک نوا موزیک اجازه اجرای این عملیات را دارند.")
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
    elif d.startswith("vcpair:"):
        parts = d.split(":")
        if chat_type != ChatType.PRIVATE or not owner(uid):
            return await q.message.reply_text("فقط مالک ربات می‌تواند حساب پخش‌کننده را تأیید کند.")
        if len(parts) != 3 or parts[1] not in {"approve", "reject"} or not parts[2].isdigit():
            return await q.message.reply_text("درخواست تأیید معتبر نیست.")
        companion_id = int(parts[2])
        pending = get_setting("voicechat_companion_pending_id")
        if not pending or int(pending) != companion_id:
            return await q.edit_message_text("این درخواست قبلاً تعیین تکلیف شده یا منقضی است.")
        if parts[1] == "reject":
            with db() as c:
                c.execute("DELETE FROM bot_settings WHERE setting_key='voicechat_companion_pending_id'")
            await q.edit_message_text("درخواست ثبت حساب پخش‌کننده رد شد.")
            try:
                await ctx.bot.send_message(companion_id, "درخواست ثبت این حساب برای پخش نوا موزیک تأیید نشد.")
            except Exception:
                log.exception("Could not notify rejected companion account")
            return
        current = get_setting("voicechat_companion_id")
        if current and int(current) != companion_id:
            return await q.edit_message_text("حساب دیگری قبلاً ثبت شده است؛ ابتدا /voicechat_reset را اجرا کن.")
        set_setting("voicechat_companion_id", companion_id)
        with db() as c:
            c.execute("DELETE FROM bot_settings WHERE setting_key='voicechat_companion_pending_id'")
        await q.edit_message_text(f"✅ حساب پخش‌کننده با شناسه {companion_id} تأیید و ثبت شد.")
        try:
            await ctx.bot.send_message(companion_id, "✅ حساب شما برای پخش نوا موزیک تأیید شد. هنگام درخواست پخش، ربات شما را به گروه دعوت می‌کند.")
        except Exception:
            log.exception("Could not notify approved companion account")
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
        ready, reason = await ensure_voicechat_ready(ctx.bot, q.message.chat.id)
        if not ready:
            return await q.message.reply_text(reason)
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
        ready, reason = await ensure_voicechat_ready(ctx.bot, q.message.chat.id)
        if not ready:
            return await q.message.reply_text(reason)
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
        chat_id = q.message.chat.id
        try:
            pos = enqueue_group_track(chat_id, uid, tid)
        except OverflowError:
            return await q.message.reply_text("صف گروه پر است؛ ابتدا چند آهنگ پخش یا از صف حذف کن.")
        with db() as c:
            companion_ready = c.execute(
                "SELECT 1 FROM voicechat_companion_groups WHERE chat_id=?",
                (chat_id,),
            ).fetchone() is not None

        # Once the companion is already authorised in this group, dispatch the
        # first waiting item immediately. If it is unavailable, keep the item
        # safely in SQLite so /next can start the queue after setup.
        if companion_ready:
            try:
                sent = await dispatch_saved_queue_track(ctx.bot, chat_id)
            except Exception:
                log.exception("Could not auto-dispatch saved group queue for %s", chat_id)
                sent = False
            if sent:
                return await q.message.reply_text(
                    f"✅ آهنگ برای پخش به حساب همراه ارسال شد؛ جایگاه صف: {pos}."
                )
            return await q.message.reply_text(
                f"✅ به صف ذخیره‌شده اضافه شد؛ جایگاه {pos}. اگر انتقال شروع نشد، /next را اجرا کن."
            )
        await q.message.reply_text(
            f"✅ به صف گروه اضافه شد؛ جایگاه {pos}. "
            "پس از آماده‌شدن پخش‌کننده، /next را یک‌بار اجرا کن؛ ادامه صف خودکار است."
        )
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
        if not await is_group_admin_or_owner(ctx.bot, q.message.chat.id, uid):
            return await q.message.reply_text("فقط مدیران گروه و مالک نوا موزیک اجازه کنترل پخش را دارند.")
        await send_bridge_marker(ctx.bot, q.message.chat.id, command)
        if command == "queue":
            await send_saved_queue_summary(q.message, q.message.chat.id)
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
    if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        if not await require_group_admin(u, ctx):
            return
    await u.effective_message.reply_text(f"شناسه این گفتگو: {chat.id}")


async def queue_cmd(u,ctx):
    chat = u.effective_chat
    if chat is None or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return await u.effective_message.reply_text("نمایش صف فقط داخل گروه فعال است.")
    if not await require_group_admin(u, ctx):
        return
    await send_bridge_marker(ctx.bot, chat.id, "queue")
    await send_saved_queue_summary(u.effective_message, chat.id)


async def now_cmd(u,ctx):
    await send_bridge_control(u, ctx, "now")


async def skip_cmd(u,ctx):
    await send_bridge_control(u, ctx, "skip")


async def require_group_admin(u,ctx):
    chat = u.effective_chat
    user = u.effective_user
    if chat is None or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await u.effective_message.reply_text("این دستور فقط داخل گروه قابل استفاده است.")
        return False
    if await is_group_admin_or_owner(ctx.bot, chat.id, user.id if user else None):
        return True
    await u.effective_message.reply_text("فقط مدیران گروه و مالک نوا موزیک اجازه اجرای این دستور را دارند.")
    return False



voicechat_setup_locks = {}


async def ensure_voicechat_ready(bot, chat_id):
    """Invite the registered MTProto account and grant only video-chat management."""
    lock = voicechat_setup_locks.setdefault(chat_id, asyncio.Lock())
    async with lock:
        companion_raw = get_setting("voicechat_companion_id")
        if not companion_raw:
            return False, (
                "حساب پخش‌کننده هنوز ثبت نشده است. همراه ابری را یک‌بار اجرا کن؛ "
                "خودش به گفت‌وگوی خصوصی نوا موزیک وصل و ثبت می‌شود."
            )
        companion_id = int(companion_raw)

        chat = await bot.get_chat(chat_id)
        if chat.type != ChatType.SUPERGROUP:
            return False, (
                "برای افزودن خودکار حساب پخش‌کننده، گروه باید سوپرگروه باشد. "
                "گروه‌های قدیمی را از تنظیمات تلگرام به سوپرگروه ارتقا بده."
            )

        bot_member = await bot.get_chat_member(chat_id, bot.id)
        if bot_member.status not in ("administrator", "creator"):
            return False, "نوا موزیک باید در این گروه مدیر باشد."

        required_rights = {
            "دعوت کاربران (Invite Users)": getattr(bot_member, "can_invite_users", False),
            "افزودن مدیران (Add Admins)": getattr(bot_member, "can_promote_members", False),
            "مدیریت تماس صوتی (Manage Video Chats)": getattr(bot_member, "can_manage_video_chats", False),
        }
        missing = [name for name, enabled in required_rights.items() if not enabled]
        if missing:
            return False, (
                "برای خودکارسازی کامل، این سه دسترسی را به مدیر نوا موزیک بده: "
                + "، ".join(missing)
                + "؛ سپس دوباره پخش را بزن."
            )

        member = await bot.get_chat_member(chat_id, companion_id)
        if member.status in ("kicked", "banned"):
            return False, (
                "حساب پخش‌کننده در این گروه مسدود شده است. ابتدا آن را از فهرست کاربران مسدودشده خارج کن "
                "و دوباره پخش را بزن."
            )
        if member.status == "left":
            invite = await bot.create_chat_invite_link(
                chat_id=chat_id,
                name="Nava Music player",
                expire_date=datetime.now(timezone.utc) + timedelta(minutes=10),
                member_limit=1,
            )
            joined = False
            try:
                # The account has already opened this bot in private during its
                # one-time registration, so Bot API can deliver the invite directly.
                await bot.send_message(
                    chat_id=companion_id,
                    text=f"#NAVA_JOIN:{chat_id}:{invite.invite_link}",
                )
                for _ in range(30):
                    await asyncio.sleep(2)
                    member = await bot.get_chat_member(chat_id, companion_id)
                    if member.status not in ("left", "kicked", "banned"):
                        joined = True
                        break
            except Exception:
                log.exception(
                    "Could not invite or verify companion account in group %s",
                    chat_id,
                )
                return False, (
                    "ربات نتوانست حساب پخش‌کننده را وارد گروه کند. روشن بودن سرویس همراه و "
                    "مجوز دعوت کاربران را بررسی کن."
                )
            finally:
                # Always revoke the temporary invite, including send/join failures.
                try:
                    await bot.revoke_chat_invite_link(
                        chat_id=chat_id,
                        invite_link=invite.invite_link,
                    )
                except Exception:
                    log.exception(
                        "Could not revoke one-time companion invite in group %s",
                        chat_id,
                    )
            if not joined:
                return False, (
                    "دعوت برای حساب پخش‌کننده ارسال شد، اما هنوز وارد گروه نشده است. "
                    "مطمئن شو سرویس همراه Railway روشن است و حساب، ربات را مسدود نکرده است."
                )

        if member.status == "creator":
            return False, (
                "حساب پخش‌کننده مالک اصلی این گروه است؛ تلگرام اجازه نمی‌دهد ربات سطح دسترسی مالک را تغییر دهد."
            )

        companion_rights = {
            "can_manage_chat": False,
            "can_delete_messages": False,
            "can_manage_video_chats": True,
            "can_restrict_members": False,
            "can_promote_members": False,
            "can_change_info": False,
            "can_invite_users": False,
            "can_post_messages": False,
            "can_edit_messages": False,
            "can_pin_messages": False,
            "can_manage_topics": False,
        }
        needs_rights_update = member.status != "administrator" or any(
            getattr(member, right, False) != enabled
            for right, enabled in companion_rights.items()
        )
        if needs_rights_update:
            await bot.promote_chat_member(
                chat_id=chat_id,
                user_id=companion_id,
                is_anonymous=False,
                **companion_rights,
            )

        verified = await bot.get_chat_member(chat_id, companion_id)
        if verified.status != "administrator" or any(
            getattr(verified, right, False) != enabled
            for right, enabled in companion_rights.items()
        ):
            return False, (
                "حساب پخش‌کننده وارد گروه شد، اما تلگرام نتوانست دسترسی آن را دقیقاً به مدیریت ویس‌چت محدود کند. "
                "دسترسی Add Admins نوا موزیک را بررسی کن."
            )

        with db() as c:
            c.execute(
                "INSERT OR IGNORE INTO voicechat_companion_groups(chat_id) VALUES(?)",
                (chat_id,),
            )

        await bot.send_message(
            chat_id=companion_id,
            text=f"#NAVA_PROMOTED:{chat_id}",
        )
        return True, None


async def voicechat_reset_cmd(u, ctx):
    user = u.effective_user
    if user is None or not owner(user.id):
        return await u.effective_message.reply_text("این دستور فقط برای مالک ربات فعال است.")
    if u.effective_chat.type != ChatType.PRIVATE:
        return await u.effective_message.reply_text("برای امنیت، این دستور را در گفت‌وگوی خصوصی اجرا کن.")

    companion_raw = get_setting("voicechat_companion_id")
    if companion_raw:
        companion_id = int(companion_raw)
        with db() as c:
            registered_groups = c.execute(
                "SELECT chat_id FROM voicechat_companion_groups ORDER BY chat_id"
            ).fetchall()

        failed_groups = []
        for row in registered_groups:
            chat_id = int(row["chat_id"])
            try:
                member = await ctx.bot.get_chat_member(chat_id, companion_id)
                if member.status == "creator":
                    failed_groups.append(chat_id)
                    continue
                if member.status == "administrator":
                    await ctx.bot.promote_chat_member(
                        chat_id=chat_id,
                        user_id=companion_id,
                        is_anonymous=False,
                        can_manage_chat=False,
                        can_delete_messages=False,
                        can_manage_video_chats=False,
                        can_restrict_members=False,
                        can_promote_members=False,
                        can_change_info=False,
                        can_invite_users=False,
                        can_post_messages=False,
                        can_edit_messages=False,
                        can_pin_messages=False,
                        can_manage_topics=False,
                    )
                with db() as c:
                    c.execute(
                        "DELETE FROM voicechat_companion_groups WHERE chat_id=?",
                        (chat_id,),
                    )
            except Exception:
                log.exception(
                    "Could not revoke old companion admin rights in group %s",
                    chat_id,
                )
                failed_groups.append(chat_id)

        if failed_groups:
            groups_text = ", ".join(str(chat_id) for chat_id in failed_groups[:10])
            return await u.effective_message.reply_text(
                "لغو دسترسی حساب قبلی در همه گروه‌ها کامل نشد؛ ثبت حساب قبلی را پاک نکردم "
                "تا دسترسی باقی‌مانده گم نشود. در گروه‌های زیر باید دسترسی مدیر حساب قبلی "
                f"بررسی شود: {groups_text}"
            )

    with db() as c:
        c.execute(
            "DELETE FROM bot_settings WHERE setting_key IN "
            "('voicechat_companion_id','voicechat_companion_pending_id')"
        )
        c.execute("DELETE FROM voicechat_companion_groups")
        c.execute("UPDATE group_queue SET dispatched_at=NULL")
    await u.effective_message.reply_text(
        "ثبت حساب پخش‌کننده پاک شد و دسترسی مدیریتی حساب قبلی در گروه‌های ثبت‌شده لغو شد. "
        "حساب جدید با اجرای همراه و ارسال خودکار /start nava_companion ثبت می‌شود."
    )


saved_queue_locks = {}


async def dispatch_saved_queue_track(bot, chat_id):
    """Privately deliver one persisted queue item and keep it until companion ACK."""
    lock = saved_queue_locks.setdefault(chat_id, asyncio.Lock())
    async with lock:
        companion_raw = get_setting("voicechat_companion_id")
        if not companion_raw:
            return False
        companion_id = int(companion_raw)

        with db() as c:
            in_flight = c.execute(
                "SELECT 1 FROM group_queue WHERE chat_id=? AND dispatched_at IS NOT NULL LIMIT 1",
                (chat_id,),
            ).fetchone()
            if in_flight:
                return False
            row = c.execute(
                "SELECT q.id AS queue_id,q.position,t.* "
                "FROM group_queue q JOIN tracks t ON t.id=q.track_id "
                "WHERE q.chat_id=? AND q.dispatched_at IS NULL "
                "ORDER BY q.position,q.id LIMIT 1",
                (chat_id,),
            ).fetchone()
            if not row:
                return False
            claimed = c.execute(
                "UPDATE group_queue SET dispatched_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND chat_id=? AND dispatched_at IS NULL",
                (row["queue_id"], chat_id),
            ).rowcount
            if not claimed:
                return False

        marker = f"#NAVA_PLAY:{chat_id}:{row['queue_id']}"
        caption = marker + "\n🎵 " + row["title"]
        entities = [MessageEntity(type=MessageEntity.SPOILER, offset=0, length=len(marker))]
        try:
            await bot.send_audio(
                chat_id=companion_id,
                audio=row["file_id"],
                title=row["title"],
                performer=row["artist"] or None,
                caption=caption,
                caption_entities=entities,
            )
        except Exception:
            acknowledge_group_queue(chat_id, row["queue_id"], accepted=False)
            raise
        return True


async def next_cmd(u,ctx):
    if not await require_group_admin(u,ctx):
        return
    chat = u.effective_chat
    if chat.type != ChatType.SUPERGROUP:
        return await u.effective_message.reply_text("پخش خودکار ویس‌چت فقط در سوپرگروه پشتیبانی می‌شود.")
    ready, reason = await ensure_voicechat_ready(ctx.bot, chat.id)
    if not ready:
        return await u.effective_message.reply_text(reason)
    try:
        sent = await dispatch_saved_queue_track(ctx.bot, chat.id)
    except Exception:
        log.exception("Failed to send queued track")
        return await u.effective_message.reply_text("ارسال آهنگ ناموفق بود؛ مورد از صف حذف نشد.")
    if not sent:
        with db() as c:
            in_flight = c.execute(
                "SELECT 1 FROM group_queue WHERE chat_id=? AND dispatched_at IS NOT NULL LIMIT 1",
                (chat.id,),
            ).fetchone()
            pending = c.execute(
                "SELECT COUNT(*) AS n FROM group_queue WHERE chat_id=?",
                (chat.id,),
            ).fetchone()["n"]
        if in_flight:
            return await u.effective_message.reply_text(
                "یک آهنگ در حال انتقال به حساب پخش‌کننده است؛ پس از تأیید دریافت، مورد بعدی خودکار ارسال می‌شود."
            )
        if pending:
            return await u.effective_message.reply_text(
                "آهنگ در صف ذخیره‌شده باقی مانده، اما انتقال آن شروع نشد؛ وضعیت همراه را بررسی کن و دوباره /next بزن."
            )
        return await u.effective_message.reply_text("صف خالی است.")
    await u.effective_message.reply_text(
        "✅ آهنگ به صف پخش زنده فرستاده شد؛ بعد از پایان آهنگ‌های در حال پخش، نوبتش می‌رسد."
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
        ("admin",admin_cmd),("backup",backup_cmd),("voicechat_reset",voicechat_reset_cmd),
    ]:
        app.add_handler(CommandHandler(cmd,fn))
    app.add_handler(CallbackQueryHandler(callback))
    app.add_handler(MessageHandler(filters.AUDIO,audio_message))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,text_message))
    log.info("New Bot polling bot is starting")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__=="__main__":
    main()
