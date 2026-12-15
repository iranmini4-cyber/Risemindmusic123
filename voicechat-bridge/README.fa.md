# همراه پخش زنده ویس‌چت — ربات جدید

این برنامه روی گوشی اندرویدی اجرا می‌شود و یک حساب معمولی تلگرام را با MTProto به ویس‌چت متصل می‌کند. ربات اصلی روی هاست رایگان FadeHost می‌ماند. این همراه، پیام‌های صوتی علامت‌گذاری‌شده‌ای را که ربات به گروه می‌فرستد دریافت و در Voice Chat پخش می‌کند.

## پیش‌نیازها

- گوشی Android 64-bit و اینترنت پایدار
- حساب عادی تلگرام که عضو گروه هدف باشد و اجازه ورود به ویس‌چت داشته باشد
- ربات اصلی در همان گروه عضو باشد
- شناسه عددی گروه که با دستور `/chatid@NavaMusicOfficialBot` از ربات گرفته می‌شود
- API ID و API Hash از [my.telegram.org](https://my.telegram.org)
- شناسه برنامه Jamendo از [پورتال توسعه‌دهندگان](https://devportal.jamendo.com/)
- Termux به‌همراه Debian در proot-distro؛ نسخهٔ خالص Termux از کتابخانه‌های باینری glibc استفاده نمی‌کند

## نصب روی گوشی

۱. Termux را از منبع معتبر مانند F-Droid یا صفحه رسمی GitHub پروژه نصب کن؛ از نسخه‌های قدیمی Play Store استفاده نکن.

۲. در برنامه Termux:

    pkg update && pkg upgrade -y
    pkg install proot-distro -y
    proot-distro install debian
    proot-distro login debian

۳. داخل محیط Debian:

    apt update
    apt install -y python3 python3-pip python3-venv ffmpeg git
    git clone -b feat/nava-music-free-bot-20261215 https://github.com/iranmini4-cyber/Risemindmusic123.git
    cd Risemindmusic123/voicechat-bridge
    python3 -m venv .venv
    . .venv/bin/activate
    python -m pip install --upgrade pip
    python -m pip install -r requirements.txt

۴. مقادیر را در همان نشست Debian تنظیم کن:

    export API_ID="عدد API ID"
    export API_HASH="API HASH"
    export BOT_USERNAME="NavaMusicOfficialBot"
    export JAMENDO_CLIENT_ID="شناسه برنامه Jamendo"
    # فقط بعد از تأیید کتبی Jamendo برای ارسال فایل در تلگرام:
    export JAMENDO_FILE_DELIVERY_APPROVED="1"
    # اختیاری؛ شناسه گروه‌ها را با کاما جدا کن
    export ALLOWED_CHAT_IDS="-1001234567890"

۵. اجرا:

    python main.py

در اولین اجرا، شماره تلفن حساب عادی، کد ورود تلگرام و در صورت فعال بودن رمز دومرحله‌ای درخواست می‌شود. نشست در فایل محلی `new_bot_voice.session` ذخیره می‌شود. این فایل را به هیچ‌کس نده و داخل GitHub یا چت بارگذاری نکن.

اگر حسابی که همراه با آن وارد شده مدیر گروه نیست، مدیر گروه باید پیش از `/next` ویس‌چت را دستی باز کند. اگر حساب همراه مجوز ساخت تماس گروهی داشته باشد، PyTgCalls با تنظیم پیش‌فرض تلاش می‌کند تماس را ایجاد کند.

## فعال نگه‌داشتن در Android

- در تنظیمات Android، برای Termux محدودیت Battery Optimization را خاموش کن یا آن را روی Unrestricted قرار بده.
- برای جلوگیری از خواب CPU، اپ Termux:API را از همان منبع نصب کن؛ سپس در Termux میزبان (نه Debian) دستورهای زیر را اجرا کن:

    pkg install termux-api
    termux-wake-lock

- برای آزاد کردن wake lock از `termux-wake-unlock` استفاده کن.
- اگر Debian باز است، ابتدا با `exit` به نشست اصلی Termux برگرد و بعد دستورهای بالا را اجرا کن.
- خاموش‌شدن گوشی، بسته‌شدن Termux، قطع اینترنت یا بستن ویس‌چت می‌تواند پخش را متوقف کند. این روش تضمین uptime شبانه‌روزی ندارد.

## استفاده

ربات اصلی را به گروه اضافه کن. حساب عادی‌ای که همراه با آن وارد می‌شوی نیز باید عضو گروه باشد. در همان گروه دستور `/chatid@NavaMusicOfficialBot` را بفرست، شناسه عددی پاسخ را در `ALLOWED_CHAT_IDS` ذخیره کن و همراه را دوباره اجرا کن.

برای جست‌وجو در گروه دستور `/play نام آهنگ یا خواننده` را بفرست. بعد از انتخاب «پخش در ویس‌چت»، همراه اطلاعات مجوز و لینک استریم را از Jamendo می‌گیرد و قطعه را وارد صف می‌کند. پس از پایان هر قطعه، همراه خودکار مورد بعدی را شروع می‌کند. فرمان‌های مدیریتی گروه:

- `/next` آهنگ بعدی صف را به همراه پخش زنده می‌فرستد.
- `/pause` مکث
- `/resume` ادامه
- `/stop` خروج همراه از ویس‌چت
- `/volume 50` تنظیم صدا (۰ تا ۲۰۰)
- `/queue` نمایش صف
- `/now` نمایش آهنگ فعلی
- `/skip` ردکردن قطعه فعلی و شروع قطعه بعدی

ربات اصلی پیام‌های صوتی و فرمان‌های مخفیِ علامت‌گذاری‌شده می‌فرستد. همراه فقط پیام‌هایی را می‌پذیرد که از ربات مشخص‌شده با `BOT_USERNAME` آمده باشند. برای محدودسازی بیشتر، `ALLOWED_CHAT_IDS` را تنظیم کن.

## محدودیت‌ها و امنیت

- همراه باید روشن و متصل به اینترنت بماند و `JAMENDO_CLIENT_ID` را داشته باشد.
- همراه برای ساخت تماس صوتی جدید تلاش می‌کند؛ اگر حساب همراه مجوز Manage Video Chats نداشته باشد، مدیر گروه باید تماس را قبلاً باز کرده باشد.
- ارسال فایل تا زمان تأیید کتبی شرایط API با `JAMENDO_FILE_DELIVERY_APPROVED=1` فعال نمی‌شود. مجوز CC و گزینه `audiodownload_allowed` برای هر قطعه دوباره بررسی می‌شوند.
- این نسخه از دریافت فایل صوتی Bot API در گروه استفاده می‌کند؛ اندازه فایل و محدودیت‌های دانلود تلگرام اعمال می‌شوند.
- حسابی که Pyrogram با آن وارد می‌شود یک حساب شخصی است؛ آن را فقط در گروه‌های مورداعتماد استفاده کن.
- هرگز BotFather token، API_HASH یا فایل Session را در GitHub قرار نده یا برای دیگران ارسال نکن.
- فقط فایل‌هایی را پخش کن که اجازهٔ پخش و اشتراک‌گذاری آن‌ها را داری.
