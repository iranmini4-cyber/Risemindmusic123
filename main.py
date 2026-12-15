"""New Bot: free Telegram Bot API polling edition.
Live voice-chat streaming is a separate PyTgCalls/MTProto service.
"""
import logging
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path

from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K, MessageEntity, Update
from telegram.constants import ChatType
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from catalog_search import beeptunes_search_url, search_spotify_tracks, spotify_search_url

TOKEN = os.getenv("BOT_TOKEN", "").strip()
DEFAULT_DB_PATH = "/data/new_bot.sqlite3" if Path("/data").exists() else "data/new_bot.sqlite3"
DB_PATH = Path(os.getenv("DB_PATH", DEFAULT_DB_PATH))
OWNERS = {int(x) for x in os.getenv("OWNER_IDS", "").split(",") if x.strip().isdigit()}
LIMIT = 8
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
    return K([[B("🔎 جست‌وجو",callback_data="search"),B("🌐 منابع آنلاین",callback_data="online_search")],
              [B("🎵 کتابخانه",callback_data="library"),B("❤️ علاقه‌مندی‌ها",callback_data="favs")],
              [B("📂 پلی‌لیست‌ها",callback_data="pls"),B("🕘 تاریخچه",callback_data="history")],
              [B("📊 آمار",callback_data="stats"),B("👥 دعوت دوستان",callback_data="invite")],
              [B("ℹ️ راهنما",callback_data="help")]])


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
    await u.effective_message.reply_text("به ربات جدید خوش آمدی. نام آهنگ یا خواننده را بفرست یا از منو استفاده کن.",reply_markup=menu())


async def help_cmd(u,ctx):
    await u.effective_message.reply_text(
        "راهنما:\n• نام آهنگ یا خواننده را برای جست‌وجو بفرست.\n"
        "• مدیر فایل صوتی را در گفت‌وگوی خصوصی ربات می‌فرستد؛ کپشن «آهنگ - خواننده» باشد.\n"
        "• آهنگ‌ها در علاقه‌مندی و پلی‌لیست ذخیره می‌شوند.\n"
        "• در گروه /queue صف را نشان می‌دهد، /next آهنگ بعدی را می‌فرستد و /chatid شناسه گروه را نشان می‌دهد.\n"
        "• کنترل پخش زنده: /pause، /resume، /stop و /volume 50.\n\n"
        "برای پخش زنده باید همراه PyTgCalls روی یک دستگاه جداگانه در همان گروه فعال باشد؛ راه‌اندازی آن در پوشه voicechat-bridge است.",
        reply_markup=menu())


async def show_list(message, rows, label):
    rows=list(rows)
    if not rows:
        await message.reply_text("چیزی پیدا نشد؛ شاید هنوز آهنگی به کتابخانه اضافه نشده باشد.",reply_markup=menu())
        return
    buttons=[[B("🎵 "+r["title"][:42]+(" — "+r["artist"][:20] if r["artist"] else ""),callback_data=f"track:{r['id']}")] for r in rows]
    buttons.append([B("⬅️ منو",callback_data="menu")])
    await message.reply_text(label,reply_markup=K(buttons))


async def show_catalog_results(message, query):
    query = " ".join((query or "").split())[:100]
    if not query:
        await message.reply_text("نام آهنگ یا خواننده را بفرست:", reply_markup=menu())
        return

    local_rows = find_tracks(query, limit=LIMIT)
    spotify_items, spotify_status = await search_spotify_tracks(query)
    lines = [f"نتایج جست‌وجو برای «{query}»:", ""]

    buttons = []
    if local_rows:
        lines.append("🎵 کتابخانه داخلی نوا موزیک:")
        for row in local_rows:
            title = row["title"][:42]
            artist = (" — " + row["artist"][:20]) if row["artist"] else ""
            buttons.append([B("🎵 " + title + artist, callback_data=f"track:{row['id']}")])
    else:
        lines.append("🎵 در کتابخانه داخلی هنوز موردی پیدا نشد.")

    if spotify_items:
        lines.extend(["", "🌍 نتایج Spotify:"])
        for index, item in enumerate(spotify_items, start=1):
            artist_text = f" — {item['artists']}" if item["artists"] else ""
            album_text = f" | آلبوم: {item['album']}" if item["album"] else ""
            lines.append(f"{index}. {item['title']}{artist_text}{album_text}")
            buttons.append([B("▶ Spotify: " + item["title"][:38], url=item["url"])])
    elif spotify_status == "rate_limited":
        lines.extend(["", "Spotify موقتاً محدودیت درخواست اعمال کرده؛ از لینک جست‌وجوی مستقیم استفاده کن."])
    elif spotify_status == "error":
        lines.extend(["", "دریافت نتایج زنده Spotify فعلاً ناموفق بود؛ لینک جست‌وجوی مستقیم در دسترس است."])
    else:
        lines.extend(["", "برای مشاهده نتایج کامل Spotify، جست‌وجوی مستقیم را باز کن."])

    buttons.append([B("🔎 جست‌وجو در Spotify", url=spotify_search_url(query))])
    buttons.append([B("🇮🇷 جست‌وجو در بیپ‌تونز", url=beeptunes_search_url(query))])
    buttons.append([B("⬅️ منو", callback_data="menu")])

    lines.extend(["", "توجه: لینک‌های Spotify و بیپ‌تونز برای کشف و شنیدن/خرید اثرند؛ فایل قابل ارسال به تلگرام محسوب نمی‌شوند.",
                  "برای ارسال فایل، مدیر باید نسخه‌ای را که اجازه اشتراک‌گذاری آن را دارد به کتابخانه اضافه کند."])
    await message.reply_text("\n".join(lines), reply_markup=K(buttons), disable_web_page_preview=True)


async def search_cmd(u,ctx):
    query=" ".join(ctx.args).strip()
    if not query:
        ctx.user_data["searching"]=True
        await u.effective_message.reply_text("نام آهنگ یا خواننده را بفرست:")
    else:
        await show_catalog_results(u.effective_message, query)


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
    await show_catalog_results(u.effective_message, value)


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
    if d=="menu":
        await q.message.reply_text("منوی اصلی:",reply_markup=menu())
    elif d=="search" or d=="online_search":
        ctx.user_data["searching"]=True
        await q.message.reply_text("نام آهنگ یا خواننده را بفرست:")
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


async def queue_cmd(u,ctx):
    with db() as c:
        rows=c.execute("SELECT q.position,t.title FROM group_queue q JOIN tracks t ON t.id=q.track_id WHERE q.chat_id=? ORDER BY q.position LIMIT 15",(u.effective_chat.id,)).fetchall()
    await u.effective_message.reply_text("صف خالی است." if not rows else "صف گروه:\n"+"\n".join(f"{r['position']}. {r['title']}" for r in rows))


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


async def send_bridge_control(u,ctx,command):
    if not await require_group_admin(u,ctx):
        return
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
        ("start",start),("help",help_cmd),("search",search_cmd),
        ("queue",queue_cmd),("next",next_cmd),("chatid",chatid_cmd),("pause",pause_cmd),
        ("resume",resume_cmd),("stop",stop_cmd),("volume",volume_cmd),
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
