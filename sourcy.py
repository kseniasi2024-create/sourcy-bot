import asyncio
import logging
import os
import re
import json
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon.tl.types import User
import aiosqlite
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

API_ID = int(os.getenv("TG_API_ID"))
API_HASH = os.getenv("TG_API_HASH")
BOT_TOKEN = os.getenv("BOT_TOKEN")
OWNER_ID = int(os.getenv("OWNER_TELEGRAM_ID"))
DB_PATH = "sourcy.db"

# Каналы и теги хранятся в БД — можно добавлять через бота
DEFAULT_CHANNELS = os.getenv("CHANNELS", "").split(",")
DEFAULT_TAGS = os.getenv("WATCH_TAGS", "#CV #resume #opentowork #looking #designer #developer").split()
VACANCY_FILE = "vacancy.txt"

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS candidates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id INTEGER UNIQUE,
                channel TEXT,
                text TEXT,
                tags TEXT,
                candidate_username TEXT,
                found_at TEXT,
                status TEXT DEFAULT 'pending'
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS sent_to (
                username TEXT PRIMARY KEY,
                sent_at TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS channels (
                username TEXT PRIMARY KEY,
                added_at TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS tags (
                tag TEXT PRIMARY KEY,
                added_at TEXT
            )
        """)
        # Добавляем дефолтные каналы
        for ch in DEFAULT_CHANNELS:
            ch = ch.strip()
            if ch:
                await db.execute(
                    "INSERT OR IGNORE INTO channels VALUES (?, ?)",
                    (ch, datetime.utcnow().isoformat())
                )
        # Добавляем дефолтные теги
        for tag in DEFAULT_TAGS:
            tag = tag.strip().lower()
            if tag:
                await db.execute(
                    "INSERT OR IGNORE INTO tags VALUES (?, ?)",
                    (tag, datetime.utcnow().isoformat())
                )
        await db.commit()

async def get_channels():
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT username FROM channels") as cur:
            rows = await cur.fetchall()
            return [r[0] for r in rows]

async def get_tags():
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT tag FROM tags") as cur:
            rows = await cur.fetchall()
            return {r[0] for r in rows}

async def add_channel(username):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO channels VALUES (?, ?)",
            (username, datetime.utcnow().isoformat())
        )
        await db.commit()

async def remove_channel(username):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM channels WHERE username=?", (username,))
        await db.commit()

async def add_tag(tag):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO tags VALUES (?, ?)",
            (tag.lower(), datetime.utcnow().isoformat())
        )
        await db.commit()

async def remove_tag(tag):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM tags WHERE tag=?", (tag.lower(),))
        await db.commit()

async def save_candidate(msg_id, channel, text, tags, username):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT OR IGNORE INTO candidates
                (message_id, channel, text, tags, candidate_username, found_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (msg_id, channel, text, json.dumps(list(tags)),
              username, datetime.utcnow().isoformat()))
        await db.commit()

async def get_candidate(msg_id):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT * FROM candidates WHERE message_id=?", (msg_id,)
        ) as cur:
            return await cur.fetchone()

async def update_status(msg_id, status):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE candidates SET status=? WHERE message_id=?", (status, msg_id)
        )
        await db.commit()

async def already_sent(username):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT 1 FROM sent_to WHERE username=?", (username,)
        ) as cur:
            return await cur.fetchone() is not None

async def mark_sent(username):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO sent_to VALUES (?, ?)",
            (username, datetime.utcnow().isoformat())
        )
        await db.commit()

def extract_contact(text):
    patterns = [
        r'(?:contact|write|dm|telegram|tg|написать|связаться|контакт)\s*:?\s*@(\w+)',
        r'@(\w+)',
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1)
    return None

def has_watched_tag(text, watch_tags):
    found = {t.lower() for t in re.findall(r"#\w+", text)}
    return found & watch_tags

def load_vacancy():
    try:
        with open(VACANCY_FILE, "r", encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return "Здравствуйте! Увидели ваше резюме и хотим предложить интересную вакансию. Можем пообщаться?"

user_client = None

async def notify_owner(row):
    _, msg_id, channel, text, tags_json, candidate_username, found_at, status = row
    tags = json.loads(tags_json)
    preview = text[:400] + ("..." if len(text) > 400 else "")
    caption = (
        f"Новый кандидат в @{channel}!\n\n"
        f"Теги: {' '.join(tags)}\n"
        f"Контакт: @{candidate_username}\n\n"
        f"{preview}"
    )
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Отправить вакансию", callback_data=f"send:{msg_id}"),
            InlineKeyboardButton("Пропустить", callback_data=f"skip:{msg_id}"),
        ]
    ])
    bot = Bot(token=BOT_TOKEN)
    await bot.send_message(chat_id=OWNER_ID, text=caption, reply_markup=keyboard)

async def process_message(msg_id, channel, text):
    watch_tags = await get_tags()
    matched = has_watched_tag(text, watch_tags)
    if not matched:
        return
    candidate_username = extract_contact(text)
    if not candidate_username:
        return
    existing = await get_candidate(msg_id)
    if existing:
        return
    logger.info("Найден кандидат! @%s в канале @%s", candidate_username, channel)
    await save_candidate(msg_id, channel, text, matched, candidate_username)
    row = await get_candidate(msg_id)
    if row:
        await notify_owner(row)
    await asyncio.sleep(1)

async def scan_history():
    channels = await get_channels()
    logger.info("Сканирую историю за 7 дней в %d каналах...", len(channels))
    week_ago = datetime.now(timezone.utc) - timedelta(days=7)
    for channel in channels:
        try:
            count = 0
            async for message in user_client.iter_messages(channel):
                if message.date < week_ago:
                    break
                if message.raw_text:
                    await process_message(message.id, channel, message.raw_text)
                    count += 1
            logger.info("Канал @%s — проверено %d сообщений", channel, count)
        except Exception as e:
            logger.error("Ошибка в канале @%s: %s", channel, e)

# ── КОМАНДЫ БОТА ──────────────────────────────

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    channels = await get_channels()
    tags = await get_tags()
    text = (
        "Sourcy запущен!\n\n"
        f"Каналов: {len(channels)}\n"
        f"Тегов: {len(tags)}\n\n"
        "Команды:\n"
        "/channels — список каналов\n"
        "/addchannel username — добавить канал\n"
        "/removechannel username — удалить канал\n"
        "/tags — список тегов\n"
        "/addtag #tag — добавить тег\n"
        "/removetag #tag — удалить тег\n"
        "/scan — сканировать историю заново"
    )
    await update.message.reply_text(text)

async def cmd_channels(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    channels = await get_channels()
    text = "Каналы:\n" + "\n".join(f"• @{ch}" for ch in channels) if channels else "Каналов нет."
    await update.message.reply_text(text)

async def cmd_addchannel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    if not ctx.args:
        await update.message.reply_text("Напиши: /addchannel username")
        return
    username = ctx.args[0].lstrip("@")
    await add_channel(username)
    await update.message.reply_text(f"Канал @{username} добавлен!")

async def cmd_removechannel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    if not ctx.args:
        await update.message.reply_text("Напиши: /removechannel username")
        return
    username = ctx.args[0].lstrip("@")
    await remove_channel(username)
    await update.message.reply_text(f"Канал @{username} удалён!")

async def cmd_tags(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    tags = await get_tags()
    text = "Теги:\n" + "\n".join(f"• {t}" for t in sorted(tags)) if tags else "Тегов нет."
    await update.message.reply_text(text)

async def cmd_addtag(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    if not ctx.args:
        await update.message.reply_text("Напиши: /addtag #tag")
        return
    tag = ctx.args[0].lower()
    await add_tag(tag)
    await update.message.reply_text(f"Тег {tag} добавлен!")

async def cmd_removetag(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    if not ctx.args:
        await update.message.reply_text("Напиши: /removetag #tag")
        return
    tag = ctx.args[0].lower()
    await remove_tag(tag)
    await update.message.reply_text(f"Тег {tag} удалён!")

async def cmd_scan(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        return
    await update.message.reply_text("Сканирую историю за 7 дней...")
    await scan_history()
    await update.message.reply_text("Готово!")

async def button_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    action, msg_id = query.data.split(":", 1)
    msg_id = int(msg_id)
    row = await get_candidate(msg_id)
    if not row:
        await query.edit_message_text("Кандидат не найден.")
        return
    _, _, channel, text, _, candidate_username, _, status = row
    if status != "pending":
        await query.edit_message_text(f"Уже обработано: {status}")
        return
    if action == "send":
        if candidate_username:
            if await already_sent(candidate_username):
                await update_status(msg_id, "skipped_duplicate")
                await query.edit_message_text("Этому кандидату уже отправляли вакансию.")
            else:
                try:
                    await user_client.send_message(candidate_username, load_vacancy())
                    await mark_sent(candidate_username)
                    await update_status(msg_id, "sent")
                    await query.edit_message_text(f"Вакансия отправлена @{candidate_username}!")
                except Exception as e:
                    await query.edit_message_text(f"Ошибка: {e}")
        else:
            await query.edit_message_text("Не удалось найти контакт кандидата.")
    elif action == "skip":
        await update_status(msg_id, "skipped")
        await query.edit_message_text("Пропущено.")

async def main():
    global user_client
    await init_db()
    user_client = TelegramClient("sourcy_session", API_ID, API_HASH)
    await user_client.start()

    channels = await get_channels()

    @user_client.on(events.NewMessage(chats=channels))
    async def on_new_post(event):
        text = event.raw_text or ""
        channel = event.chat.username or str(event.chat_id)
        await process_message(event.id, channel, text)

    bot_app = Application.builder().token(BOT_TOKEN).build()
    bot_app.add_handler(CommandHandler("start", cmd_start))
    bot_app.add_handler(CommandHandler("channels", cmd_channels))
    bot_app.add_handler(CommandHandler("addchannel", cmd_addchannel))
    bot_app.add_handler(CommandHandler("removechannel", cmd_removechannel))
    bot_app.add_handler(CommandHandler("tags", cmd_tags))
    bot_app.add_handler(CommandHandler("addtag", cmd_addtag))
    bot_app.add_handler(CommandHandler("removetag", cmd_removetag))
    bot_app.add_handler(CommandHandler("scan", cmd_scan))
    bot_app.add_handler(CallbackQueryHandler(button_handler))

    await bot_app.initialize()
    await bot_app.start()
    await bot_app.updater.start_polling()

    await scan_history()

    logger.info("Sourcy запущен! Мониторю %d каналов", len(channels))
    await user_client.run_until_disconnected()
    await bot_app.updater.stop()
    await bot_app.stop()
    await bot_app.shutdown()

if __name__ == "__main__":
    asyncio.run(main())
