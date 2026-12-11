"""
Telegram bot - scheduled, sorted sending to a private channel
Standard Python (python-telegram-bot v20+), NOT TPY / Telebot Creator.

Workflow (as requested by Mohammed):
  1. /new  - start a new batch (collection ON)
  2. First send a PHOTO with a caption -> that is the header post.
     It is sent to the channel IMMEDIATELY (option B), with its caption,
     and marked as sent so it is not sent again at the scheduled time.
  3. Then send the related files: ZIP, MHTML, photos, text.
     They are collected from:
       - a private chat with the bot (the owner), and
       - the source group (ID -1005998603769), ONLY inside a range:
         send a marker message like A123 in the group to start,
         then the files, then A123 again to close the range.
         Only files between the two markers are collected,
         in the order they were sent. The bot does NOT upload
         every file that was ever in the group.
  4. At the scheduled time (Asia/Tehran, changeable with /settime),
     or with /sendnow, the bot sends to the private channel
     (ID -1003518383059) the other files, sorted by filename
       - photos are sent in media groups of max 10 per group
         (Telegram limit), documents/text one by one,
         with a short delay between sends to avoid flood limits.
     The header was already sent immediately, so it is NOT sent again.
  5. After a successful send the queue is cleared.

Setup:
  pip install -r requirements.txt
  export BOT_TOKEN="123456:ABC..."   # never put the token in chat / code
  export OWNER_ID="123456789"        # optional; first /start sets it if empty
  python3 bot.py

The bot must run 24/7 somewhere (a VPS, Railway, PythonAnywhere,
or a computer that stays on) for the scheduled send to work.
"""

import asyncio
import json
import os
import re
from datetime import time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, ReplyKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# Glass (inline) buttons shown under /start and /help, so commands can be
# tapped instead of typed. Callback data: new / list / time / sendnow / clear / help
MAIN_KEYBOARD = InlineKeyboardMarkup([
    [InlineKeyboardButton("🆕 دسته جدید", callback_data="new")],
    [InlineKeyboardButton("📋 دیدن فایل‌ها", callback_data="list"),
     InlineKeyboardButton("🕗 ساعت ارسال", callback_data="time")],
    [InlineKeyboardButton("🚀 ارسال فوری", callback_data="sendnow"),
     InlineKeyboardButton("▶️ ادامه ارسال", callback_data="resume")],
    [InlineKeyboardButton("🗑️ پاک‌کردن", callback_data="clear")],
    [InlineKeyboardButton("❓ راهنما", callback_data="help"),
     InlineKeyboardButton("📋 دستورات", callback_data="commands")],
])

HELP_TEXT = (
    "دستورها:\n"
    "/new - شروع یک دسته جدید (جمع‌آوری روشن)\n"
    "/settime HH:MM - تنظیم ساعت ارسال روزانه (تهران)، مثل /settime 21:30\n"
    "/time - دیدن ساعت فعلی ارسال\n"
    "/list - دیدن فایل‌های جمع‌شده\n"
    "/sendnow - ارسال فوری به کانال\n"
    "/resume - ادامه ارسال از جایی که متوقف شد\n"
    "/clear - پاک‌کردن دسته فعلی\n"
    "/help - راهنما\n"
    "/commands - دیدن همه دستورها به‌صورت دکمه شیشه‌ای\n\n"
    "روش کار: اول /new بزنید، بعد عکس با متن توضیح را بفرستید "
    "(همان لحظه به کانال می‌رود)، "
    "بعد فایل‌های مرتبط (zip، mhtml، عکس، متن) را بفرستید. "
    "در گروه، اول یک پیام نشانگر مثل A123 بفرستید و بعد از فایل‌ها "
    "دوباره A123 بفرستید؛ فقط فایل‌های بین این دو پیام جمع می‌شوند."
)

BASE_DIR = Path(__file__).resolve().parent
SETTINGS_FILE = BASE_DIR / "settings.json"
QUEUE_FILE = BASE_DIR / "queue.json"

TEHRAN = ZoneInfo("Asia/Tehran")
DEFAULT_CHANNEL_ID = -1003518383059
DEFAULT_GROUP_ID = -1005998603769

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
OWNER_ID = os.environ.get("OWNER_ID", "").strip()


# ---------- storage ----------

def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def default_settings():
    return {
        "channel_id": DEFAULT_CHANNEL_ID,
        "source_group_id": DEFAULT_GROUP_ID,
        "send_time": "20:00",  # HH:MM, Asia/Tehran - change with /settime
        "collect_from_group": True,
        "owner_id": "",  # set by the first /start, persisted in settings.json
    }


def default_queue():
    return {
        "active": False,
        "header": None,
        "items": [],
        # Range collection from the source group (option: A123 ... A123):
        # first marker starts the range, the same marker again ends it.
        "range_active": False,
        "range_marker": None,
        "seq": 0,  # arrival order, used for range items
        # True while a send is in progress. Each sent item is removed
        # from the queue as soon as it succeeds, so if the bot stops
        # mid-send, the remaining items stay and sending resumes
        # from there (automatically on restart, or with /resume).
        "sending": False,
    }


settings = load_json(SETTINGS_FILE, default_settings())
queue = load_json(QUEUE_FILE, default_queue())

# fill in any missing keys if an older settings file exists
for k, v in default_settings().items():
    settings.setdefault(k, v)

# Owner persisted by the first /start survives a restart (env var still wins).
if not OWNER_ID and settings.get("owner_id"):
    OWNER_ID = str(settings["owner_id"])


def save_all():
    save_json(SETTINGS_FILE, settings)
    save_json(QUEUE_FILE, queue)


def natural_key(name: str):
    """Sort filenames naturally: file2 before file10."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name or "")]


# Range marker: e.g. A123, B45, AB12 - one to three letters + digits.
MARKER_RE = re.compile(r"^[A-Za-z]{1,3}\d{1,6}$")


def send_order_key(item):
    """Range items first, in their arrival order; other items by filename."""
    if item.get("in_range"):
        return (0, item.get("seq", 0))
    return (1, natural_key(item.get("file_name") or ""))


def is_owner(update: Update) -> bool:
    """Owner check. If OWNER_ID is not set, the first /start user becomes owner."""
    global OWNER_ID
    user = update.effective_user
    if not user:
        return False
    if OWNER_ID:
        return str(user.id) == str(OWNER_ID)
    return True


# ---------- commands ----------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global OWNER_ID
    user = update.effective_user
    if not OWNER_ID and user:
        OWNER_ID = str(user.id)
        settings["owner_id"] = OWNER_ID
        save_all()
        await update.message.reply_text(
            f"سلام! شما به‌عنوان مالک ربات ثبت شدید (ID: {user.id}).\n"
            "این ID را در OWNER_ID نگه دارید تا فقط شما بتوانید ربات را کنترل کنید."
        )
    await update.message.reply_text(HELP_TEXT, reply_markup=MAIN_KEYBOARD)
    await update.message.reply_text(
        "دکمه‌های زیر همیشه پایین صفحه در دسترس است؛ با دکمه چهارخانه کنار پیام می‌توانی آن را باز و بسته کنی.",
        reply_markup=REPLY_KEYBOARD,
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await start(update, context)


async def commands_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(COMMANDS_TEXT, reply_markup=COMMANDS_KEYBOARD)


async def new_batch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private" and not is_owner(update):
        return
    queue["active"] = True
    queue["header"] = None
    queue["items"] = []
    queue["range_active"] = False
    queue["range_marker"] = None
    queue["seq"] = 0
    queue["sending"] = False
    save_all()
    await update.message.reply_text(
        "دسته جدید شروع شد. حالا اول عکس با متن توضیح را بفرستید، "
        "بعد فایل‌های مرتبط را بفرستید.\n"
        "در گروه هم می‌توانید با یک پیام نشانگر مثل A123 بازه را شروع کنید "
        "و با همان A123 دوباره آن را ببندید؛ فقط فایل‌های بین این دو پیام جمع می‌شوند."
    )


async def clear_batch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    queue["active"] = False
    queue["header"] = None
    queue["items"] = []
    queue["range_active"] = False
    queue["range_marker"] = None
    queue["seq"] = 0
    queue["sending"] = False
    save_all()
    await update.message.reply_text("دسته فعلی پاک شد.")


async def _reply_long(message, text):
    """Send a reply in 3500-char chunks (Telegram limit is 4096)."""
    chunk = ""
    for line in text.split("\n"):
        if len(chunk) + len(line) + 1 > 3500:
            await message.reply_text(chunk)
            chunk = line
        else:
            chunk = f"{chunk}\n{line}" if chunk else line
    if chunk:
        await message.reply_text(chunk)


def _list_lines(max_items=None):
    lines = [f"وضعیت جمع‌آوری: {'روشن' if queue['active'] else 'خاموش'}"]
    if queue.get("range_active"):
        lines.append(f"بازه باز است: {queue.get('range_marker')}")
    if queue["header"]:
        status = "فرستاده شد" if queue["header"].get("sent") else "در انتظار"
        lines.append(f"عکس اصلی ({status}): {(queue['header'].get('caption') or '(بدون متن)')[:80]}")
    items = sorted(queue["items"], key=send_order_key)
    lines.append(f"تعداد فایل‌ها: {len(items)}")
    if not items:
        lines.append("فایلی جمع نشده است.")
    else:
        shown = items if max_items is None else items[:max_items]
        for it in shown:
            tag = " [بازه]" if it.get("in_range") else ""
            lines.append(f"- {it.get('kind')}: {it.get('file_name') or ''}{tag}")
        if max_items is not None and len(items) > max_items:
            lines.append(f"… و {len(items) - max_items} مورد دیگر")
    return "\n".join(lines)


async def list_batch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _reply_long(update.message, _list_lines())


async def show_time(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"ساعت ارسال روزانه: {settings['send_time']} به وقت تهران (Asia/Tehran)\n"
        f"کانال: {settings['channel_id']}\n"
        f"گروه منبع: {settings['source_group_id']}"
    )


async def set_time(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ /settime HH:MM  - manually change the daily send time (Tehran). """
    if not context.args or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", context.args[0]):
        await update.message.reply_text("فرمت درست: /settime 21:30")
        return
    settings["send_time"] = context.args[0]
    save_all()
    schedule_daily_job(context.application)
    await update.message.reply_text(
        f"ساعت ارسال به {context.args[0]} به وقت تهران تغییر کرد."
    )


# Persistent reply keyboard shown below the message input (opened by
# the 4-squares button in Telegram). Tapping a button sends its command.
REPLY_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["/new", "/list"],
        ["/sendnow", "/resume"],
        ["/time", "/clear"],
        ["/commands", "/help"],
    ],
    resize_keyboard=True,
    one_time_keyboard=False,
)

COMMANDS_KEYBOARD = InlineKeyboardMarkup([
    [InlineKeyboardButton("🆕 دسته جدید", callback_data="new")],
    [InlineKeyboardButton("📋 دیدن فایل‌ها", callback_data="list")],
    [InlineKeyboardButton("🚀 ارسال فوری", callback_data="sendnow")],
    [InlineKeyboardButton("▶️ ادامه ارسال", callback_data="resume")],
    [InlineKeyboardButton("🕗 ساعت ارسال", callback_data="time")],
    [InlineKeyboardButton("🗑️ پاک‌کردن", callback_data="clear")],
    [InlineKeyboardButton("❓ راهنما", callback_data="help")],
    [InlineKeyboardButton("🔙 برگشت", callback_data="back")],
])

COMMANDS_TEXT = (
    "دستورها (روی هر دکمه بزنید):\n\n"
    "دسته جدید - شروع یک دسته جدید\n"
    "دیدن فایل‌ها - دیدن فایل‌های جمع‌شده\n"
    "ارسال فوری - ارسال فوری به کانال\n"
    "ادامه ارسال - ادامه از جایی که متوقف شد\n"
    "ساعت ارسال - دیدن ساعت ارسال روزانه\n"
    "پاک‌کردن - پاک‌کردن دسته فعلی\n"
    "راهنما - راهنما\n\n"
    "برای تنظیم ساعت، دستور را تایپ کنید: /settime 21:30"
)


async def _safe_edit(query, text, markup=None):
    """Edit a button message, ignoring 'Message is not modified' when the
    same button is tapped twice with unchanged content."""
    try:
        await query.edit_message_text(text, reply_markup=markup or MAIN_KEYBOARD)
    except Exception as e:
        if "not modified" not in str(e):
            raise


async def button_click(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle taps on the glass (inline) buttons."""
    query = update.callback_query
    if not query or not is_owner(update):
        if query:
            await query.answer("فقط مالک ربات می‌تواند از دکمه‌ها استفاده کند.")
        return
    await query.answer()
    data = query.data
    if data == "commands":
        await _safe_edit(query, COMMANDS_TEXT, markup=COMMANDS_KEYBOARD)
    elif data == "back":
        await _safe_edit(query, HELP_TEXT)
    elif data == "new":
        queue["active"] = True
        queue["header"] = None
        queue["items"] = []
        queue["range_active"] = False
        queue["range_marker"] = None
        queue["seq"] = 0
        queue["sending"] = False
        save_all()
        await _safe_edit(query, 
            "دسته جدید شروع شد. حالا اول عکس با متن توضیح را بفرستید، "
            "بعد فایل‌های مرتبط را بفرستید.\n"
            "در گروه هم می‌توانید با یک پیام نشانگر مثل A123 بازه را شروع کنید "
            "و با همان A123 دوباره آن را ببندید؛ فقط فایل‌های بین این دو پیام جمع می‌شوند.")
    elif data == "list":
        await _safe_edit(query, _list_lines(max_items=40))
    elif data == "time":
        await _safe_edit(query, 
            f"ساعت ارسال روزانه: {settings['send_time']} به وقت تهران (Asia/Tehran)\n"
            f"کانال: {settings['channel_id']}\n"
            f"گروه منبع: {settings['source_group_id']}")
    elif data == "sendnow":
        result = await send_batch(context)
        await _safe_edit(query, result)
    elif data == "resume":
        result = await send_batch(context)
        await _safe_edit(query, result)
    elif data == "clear":
        queue["active"] = False
        queue["header"] = None
        queue["items"] = []
        queue["range_active"] = False
        queue["range_marker"] = None
        queue["seq"] = 0
        queue["sending"] = False
        save_all()
        await _safe_edit(query, "دسته فعلی پاک شد.")
    elif data == "help":
        await _safe_edit(query, HELP_TEXT)


# ---------- collecting ----------

def _file_name(message) -> str:
    if message.document:
        return message.document.file_name or "file"
    if message.photo:
        return f"photo_{message.photo[-1].file_unique_id}.jpg"
    return "text"


async def collect(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Collect a file/photo/text, but ONLY while a batch is active."""
    msg = update.message
    if not msg or not queue["active"]:
        return

    chat = update.effective_chat
    is_private = chat.type == "private"
    is_source_group = chat.id == int(settings["source_group_id"])

    if is_private:
        if not is_owner(update):
            return
    elif is_source_group:
        if not settings.get("collect_from_group", True):
            return
        # In the group, only the owner's files are collected.
        if OWNER_ID and str(update.effective_user.id) != str(OWNER_ID):
            return
    else:
        return  # ignore every other chat/group

    # --- Range markers in the source group: e.g. A123 ... A123 ---
    # A plain text message like A123 starts a range; the SAME text
    # again ends it. Only files sent between the two markers are
    # collected from the group, in the order they were sent.
    # Note: the bot must already be in the group when the markers
    # and files are sent - the Bot API cannot read old group history.
    if is_source_group and msg.text and not msg.photo and not msg.document:
        text = msg.text.strip()
        if MARKER_RE.fullmatch(text):
            if not queue.get("range_active"):
                queue["range_active"] = True
                queue["range_marker"] = text
                save_all()
                await msg.reply_text(f"بازه {text} شروع شد. فایل‌های بعدی تا {text} بعدی جمع می‌شوند.")
            elif queue.get("range_marker") == text:
                count = sum(1 for it in queue["items"] if it.get("in_range"))
                queue["range_active"] = False
                queue["range_marker"] = None
                save_all()
                await msg.reply_text(f"بازه {text} بسته شد. {count} فایل در این بازه جمع شد.")
            else:
                old = queue.get("range_marker")
                queue["range_marker"] = text
                save_all()
                await msg.reply_text(f"بازه {old} بسته و بازه {text} شروع شد.")
            return

    # Group files are collected ONLY inside an open range.
    # Private-chat files are collected whenever the batch is active.
    if is_source_group and not queue.get("range_active"):
        return

    # Header (option B): the FIRST photo WITH a caption in this batch.
    # A photo without a caption is a regular item, not the header.
    # The header is sent to the channel IMMEDIATELY and marked sent,
    # so the scheduled send does not send it again.
    if msg.photo and msg.caption and queue["header"] is None:
        photo = msg.photo[-1]
        await context.bot.send_photo(
            chat_id=int(settings["channel_id"]),
            photo=photo.file_id,
            caption=msg.caption or None,
        )
        queue["header"] = {
            "file_id": photo.file_id,
            "caption": msg.caption or "",
            "sent": True,
        }
        save_all()
        await msg.reply_text("عکس اصلی با متن همان لحظه به کانال فرستاده شد. حالا فایل‌های مرتبط را بفرستید.")
        return

    item = None
    if msg.photo:
        item = {"kind": "photo", "file_id": msg.photo[-1].file_id,
                "file_name": _file_name(msg), "caption": msg.caption or ""}
    elif msg.document:
        item = {"kind": "document", "file_id": msg.document.file_id,
                "file_name": msg.document.file_name or "file",
                "caption": msg.caption or ""}
    elif msg.text:
        item = {"kind": "text", "file_id": None,
                "file_name": msg.text[:40], "caption": msg.text}

    if item:
        item["in_range"] = bool(is_source_group and queue.get("range_active"))
        queue["seq"] = queue.get("seq", 0) + 1
        item["seq"] = queue["seq"]
        queue["items"].append(item)
        save_all()


# ---------- sending ----------

async def send_batch(context: ContextTypes.DEFAULT_TYPE):
    """Send the batch to the channel, in order, then clear it.
    Resumable: queue['sending'] is True while sending, and each sent
    item is removed from queue.json as soon as it succeeds."""
    if not queue["items"] and not queue["header"]:
        queue["sending"] = False
        save_all()
        return "دسته خالی است؛ چیزی برای ارسال نیست."
    queue["sending"] = True
    save_all()

    channel = int(settings["channel_id"])
    bot = context.bot

    # 1) Header photo + caption: only if it was NOT already sent
    # immediately (option B). If it was sent on arrival, skip it here.
    header_sent_now = False
    if queue["header"] and not queue["header"].get("sent"):
        await bot.send_photo(
            chat_id=channel,
            photo=queue["header"]["file_id"],
            caption=queue["header"].get("caption") or None,
        )
        queue["header"]["sent"] = True
        header_sent_now = True
        await asyncio.sleep(1)

    # 2) Other files: range files first, in the order they were sent
    # in the group; other files sorted by filename.
    # Resilient sending: captions are truncated to Telegram's 1024-char
    # limit, long texts are split into 4000-char chunks, each sent item
    # is removed from the queue as soon as it succeeds (so a crash does
    # not resend it), and one failing item is skipped instead of
    # stopping the whole batch (e.g. "Message is too long").
    def _cap(text):
        text = text or ""
        return text[:1024] if len(text) > 1024 else text or None

    def _drop(done):
        done_seqs = {it.get("seq") for it in done}
        queue["items"] = [it for it in queue["items"] if it.get("seq") not in done_seqs]
        save_all()

    items = sorted(queue["items"], key=send_order_key)
    sent_count = 1 if header_sent_now else 0
    skipped = 0
    retries = {}
    i = 0
    while i < len(items):
        batch_items = []
        try:
            # Group consecutive photos into media groups of max 10
            if items[i]["kind"] == "photo":
                group = []
                while i < len(items) and items[i]["kind"] == "photo" and len(group) < 10:
                    group.append(InputMediaPhoto(media=items[i]["file_id"],
                                                 caption=_cap(items[i].get("caption"))))
                    batch_items.append(items[i])
                    i += 1
                if len(group) == 1:
                    await bot.send_photo(chat_id=channel, photo=group[0].media,
                                         caption=group[0].caption)
                else:
                    await bot.send_media_group(chat_id=channel, media=group)
            elif items[i]["kind"] == "document":
                batch_items.append(items[i])
                await bot.send_document(chat_id=channel, document=items[i]["file_id"],
                                        filename=items[i].get("file_name") or None,
                                        caption=_cap(items[i].get("caption")))
                i += 1
            else:  # text - split long messages (Telegram limit: 4096 chars)
                batch_items.append(items[i])
                text = items[i].get("caption") or ""
                for start in range(0, max(len(text), 1), 4000):
                    await bot.send_message(chat_id=channel, text=text[start:start + 4000] or " ")
                i += 1
        except Exception as e:
            # Transient errors (flood control / timeout / network) must be
            # RETRIED, not skipped: the file has not been sent yet.
            # Only permanent errors (e.g. "Message is too long") skip it.
            name = batch_items[0].get('file_name') if batch_items else (items[i].get('file_name') if i < len(items) else '?')
            msg = str(e)
            retry_after = getattr(e, "retry_after", None)
            if retry_after is None:
                m = re.search(r"Retry in (\d+)", msg)
                retry_after = int(m.group(1)) if m else None
            transient = (
                retry_after is not None
                or "Flood control" in msg
                or "Timed out" in msg
                or "timed out" in msg
                or "NetworkError" in type(e).__name__
                or "TimedOut" in type(e).__name__
                or "RetryAfter" in type(e).__name__
            )
            if transient:
                key = batch_items[0].get('seq') if batch_items else items[i].get('seq')
                tries = retries.get(key, 0) + 1
                retries[key] = tries
                # For a photo group, the group may be partly sent; roll the
                # index back so the whole group is retried, not skipped.
                if batch_items and batch_items[0].get("kind") == "photo":
                    i -= len(batch_items)
                wait = (retry_after + 5) if retry_after else 30
                print(f"Retrying item {name} in {wait}s (attempt {tries}): {e}")
                await asyncio.sleep(wait)
                if tries < 5:
                    continue
                print(f"Giving up on {name} after {tries} retries, skipping it.")
            print(f"Skipping item {name}: {e}")
            skipped += len(batch_items) if batch_items else 1
            if batch_items:
                _drop(batch_items)
            elif i < len(items):
                _drop([items[i]])
                i += 1
            await asyncio.sleep(3)
            continue
        sent_count += len(batch_items)
        _drop(batch_items)
        await asyncio.sleep(3)  # avoid Telegram flood limits

    queue["active"] = False
    queue["header"] = None
    queue["items"] = []
    queue["sending"] = False
    save_all()
    result = f"{sent_count} مورد به کانال فرستاده شد."
    if skipped:
        result += f" {skipped} مورد به‌خاطر خطا رد شد."
    return result


async def send_now(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await send_batch(context)
    await update.message.reply_text(result)


async def resume_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Continue sending from where it stopped: only the items still in
    the queue are sent (already-sent items were removed when sent)."""
    if not queue["items"] and not queue["header"]:
        await update.message.reply_text("چیزی برای ادامه دادن نیست؛ صف خالی است.")
        return
    await update.message.reply_text(
        f"ادامه ارسال از جایی که متوقف شد؛ {len(queue['items'])} مورد باقی مانده است."
    )
    result = await send_batch(context)
    await update.message.reply_text(result)


async def resume_send(context: ContextTypes.DEFAULT_TYPE):
    """Auto-resume after a restart if a send was interrupted mid-way."""
    if not queue.get("sending") or not queue["items"]:
        return
    print(f"Auto-resuming interrupted send: {len(queue['items'])} items left")
    if OWNER_ID:
        try:
            await context.bot.send_message(
                chat_id=int(OWNER_ID),
                text=f"ربات دوباره روشن شد و ارسال را از جایی که متوقف شده بود ادامه می‌دهد؛ {len(queue['items'])} مورد باقی مانده است.",
            )
        except Exception as e:
            print(f"Could not notify owner about resume: {e}")
    await send_batch(context)


async def scheduled_send(context: ContextTypes.DEFAULT_TYPE):
    await send_batch(context)


def schedule_daily_job(app):
    """(Re)schedule the daily job at settings['send_time'], Asia/Tehran."""
    for job in app.job_queue.jobs():
        if job.name == "daily_send":
            job.schedule_removal()
    hh, mm = map(int, settings["send_time"].split(":"))
    app.job_queue.run_daily(
        scheduled_send,
        time=dtime(hour=hh, minute=mm, tzinfo=TEHRAN),
        name="daily_send",
    )


def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is not set. Export it as an environment variable.")
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("new", new_batch))
    app.add_handler(CommandHandler("clear", clear_batch))
    app.add_handler(CommandHandler("list", list_batch))
    app.add_handler(CommandHandler("time", show_time))
    app.add_handler(CommandHandler("settime", set_time))
    app.add_handler(CommandHandler("sendnow", send_now))
    app.add_handler(CommandHandler("resume", resume_cmd))
    app.add_handler(CommandHandler("commands", commands_cmd))
    app.add_handler(CallbackQueryHandler(button_click))
    app.add_handler(MessageHandler(
        (filters.PHOTO | filters.Document.ALL | filters.TEXT) & ~filters.COMMAND,
        collect,
    ))

    schedule_daily_job(app)
    if queue.get("sending") and queue["items"]:
        print(f"Interrupted send found: {len(queue['items'])} items left, auto-resuming in 10s")
        app.job_queue.run_once(resume_send, when=10, name="resume_send")
    print(f"Bot running. Daily send at {settings['send_time']} Asia/Tehran "
          f"to channel {settings['channel_id']}")
    # Python 3.14 (Termux) has no current event loop in the main thread by
    # default; python-telegram-bot's run_polling() expects one to exist.
    import asyncio
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    app.run_polling()


if __name__ == "__main__":
    main()
