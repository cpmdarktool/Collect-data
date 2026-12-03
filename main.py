import re
import csv
import io
import os
import sqlite3
import asyncio
import tempfile
from datetime import datetime

from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, BufferedInputFile, Document
from aiogram.filters import Command
from aiogram.enums import ChatMemberStatus
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

# ================== НАСТРОЙКИ ==================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "ВАШ_ТОКЕН_ЗДЕСЬ")
WEBHOOK_HOST = os.environ.get("RENDER_EXTERNAL_URL", "https://ваш-сервис.onrender.com")
WEBHOOK_PATH = "/webhook"
WEBHOOK_URL = f"{WEBHOOK_HOST}{WEBHOOK_PATH}"

DB = "/data/gifts.db" if os.path.exists("/data") else "gifts.db"
# ===============================================

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


# ================== БАЗА ДАННЫХ ==================
def init_db():
    conn = sqlite3.connect(DB)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS gifts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            gift_name TEXT,
            gift_number TEXT,
            gift_url TEXT NOT NULL,
            source TEXT,
            created_at TEXT,
            UNIQUE(username, gift_url)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_username ON gifts(username)")
    conn.commit()
    conn.close()


def save_rows(rows, source="message"):
    """rows: список кортежей (username, name, number, url). Возвращает кол-во новых."""
    conn = sqlite3.connect(DB)
    cur = conn.cursor()
    new_count = 0
    now = datetime.utcnow().isoformat(timespec="seconds")
    for username, name, number, url in rows:
        cur.execute(
            "INSERT OR IGNORE INTO gifts "
            "(username, gift_name, gift_number, gift_url, source, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (username, name, number, url, source, now),
        )
        if cur.rowcount:
            new_count += 1
    conn.commit()
    conn.close()
    return new_count


def import_from_db_file(file_path: str):
    """
    Читает внешний .db файл, достаёт строки из таблицы gifts
    и вливает в основную базу. Возвращает (всего_строк, добавлено_новых).
    """
    total = 0
    added = 0
    now = datetime.utcnow().isoformat(timespec="seconds")

    src = sqlite3.connect(file_path)
    try:
        cur = src.cursor()
        cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='gifts'"
        )
        if not cur.fetchone():
            raise ValueError("В файле нет таблицы 'gifts'")

        cur.execute(
            "SELECT username, gift_name, gift_number, gift_url FROM gifts"
        )
        rows = cur.fetchall()
    finally:
        src.close()

    conn = sqlite3.connect(DB)
    try:
        cur = conn.cursor()
        for username, name, number, url in rows:
            total += 1
            if not username or not url:
                continue
            cur.execute(
                "INSERT OR IGNORE INTO gifts "
                "(username, gift_name, gift_number, gift_url, source, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (username, name, number, url, "import_db", now),
            )
            if cur.rowcount:
                added += 1
        conn.commit()
    finally:
        conn.close()

    return total, added


# ================== ПАРСИНГ ==================
LINE_RE = re.compile(r"^\s*\d+\.\s*\[.*?\]\s*@(\w+)\s*-\s*(.+?)\s*#(\d+)\s*$")


def make_gift_url(name: str, number: str) -> str:
    slug = name.strip().replace(" ", "")
    return f"https://t.me/nft/{slug}-{number}"


def parse_text(text: str):
    results = []
    for line in text.splitlines():
        line = line.strip()
        if not line or not line[0].isdigit():
            continue
        m = LINE_RE.match(line)
        if not m:
            continue
        username, name, number = m.groups()
        results.append((username, name, number, make_gift_url(name, number)))
    return results


# ================== ХЕНДЛЕРЫ ==================
@dp.message(Command("start"))
async def start(message: Message):
    await message.answer(
        "Привет! Что умею:\n\n"
        "• Пришли список подарков текстом — вытащу юзернеймы и ссылки, сохраню в базу.\n"
        "• Пришли файл .db (SQLite) — импортирую все записи из его таблицы gifts, "
        "дубликаты пропущу.\n"
        "• /export_csv — выгрузить базу в CSV\n"
        "• /export_db — выгрузить сам файл gifts.db\n"
        "• /stats — сколько записей в базе\n\n"
        "📡 Сбор из канала:\n"
        "1. Добавь меня админом в канал.\n"
        "2. /scan_channel @username_канала"
    )


@dp.message(Command("stats"))
async def stats(message: Message):
    conn = sqlite3.connect(DB)
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM gifts")
    total = cur.fetchone()[0]
    cur.execute("SELECT COUNT(DISTINCT username) FROM gifts")
    users = cur.fetchone()[0]
    conn.close()
    await message.answer(f"Всего записей: {total}\nУникальных юзеров: {users}")


@dp.message(Command("export_csv"))
async def export_csv(message: Message):
    conn = sqlite3.connect(DB)
    cur = conn.cursor()
    cur.execute(
        "SELECT username, gift_name, gift_number, gift_url, source, created_at "
        "FROM gifts ORDER BY id"
    )
    rows = cur.fetchall()
    conn.close()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["username", "gift_name", "gift_number", "gift_url", "source", "created_at"]
    )
    writer.writerows(rows)
    data = buf.getvalue().encode("utf-8")

    await message.answer_document(
        BufferedInputFile(data, filename="gifts.csv"),
        caption=f"CSV выгрузка — {len(rows)} строк",
    )


@dp.message(Command("export_db"))
async def export_db(message: Message):
    with open(DB, "rb") as f:
        data = f.read()
    await message.answer_document(
        BufferedInputFile(data, filename="gifts.db"),
        caption="Файл базы данных SQLite",
    )


@dp.message(Command("scan_channel"))
async def scan_channel(message: Message):
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /scan_channel @channel или -100...")
        return

    target = parts[1].strip()
    try:
        chat = await bot.get_chat(target)
    except Exception as e:
        await message.answer(f"Не смог получить канал: {e}")
        return

    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat.id, me.id)
        if member.status not in (
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.CREATOR,
        ):
            await message.answer(
                "Я не админ в этом канале. Добавь меня админом с правом читать сообщения."
            )
            return
    except Exception as e:
        await message.answer(f"Не смог проверить права: {e}")
        return

    status_msg = await message.answer(f"Сканирую «{chat.title}»... Это может занять время.")

    total_found = 0
    new_added = 0
    last_id = 0
    scanned = 0

    while True:
        try:
            batch = await bot.get_chat_history(
                chat_id=chat.id, limit=100, offset_id=last_id
            )
        except Exception as e:
            await status_msg.edit_text(f"Ошибка при чтении истории: {e}")
            return

        if not batch:
            break

        for msg in batch:
            scanned += 1
            text = msg.text or msg.caption or ""
            if not text:
                continue
            rows = parse_text(text)
            if rows:
                total_found += len(rows)
                new_added += save_rows(rows, source=f"channel:{chat.id}")

        last_id = batch[-1].message_id
        if len(batch) < 100:
            break

        await asyncio.sleep(0.5)

    await status_msg.edit_text(
        f"Готово по «{chat.title}»\n\n"
        f"Просмотрено сообщений: {scanned}\n"
        f"Найдено строк с подарками: {total_found}\n"
        f"Добавлено новых в базу: {new_added}"
    )


@dp.message(F.document)
async def handle_db_upload(message: Message):
    doc: Document = message.document
    filename = (doc.file_name or "").lower()

    if not filename.endswith(".db"):
        await message.answer("Пришли файл с расширением .db (SQLite-база).")
        return

    await message.answer("Получил файл, импортирую...")

    with tempfile.NamedTemporaryFile(delete=False, suffix=".db") as tmp:
        tmp_path = tmp.name

    try:
        await bot.download(doc, destination=tmp_path)
        total, added = import_from_db_file(tmp_path)
    except Exception as e:
        await message.answer(f"Ошибка импорта: {e}")
        return
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    await message.answer(
        f"Импорт завершён.\n"
        f"Строк во внешней базе: {total}\n"
        f"Добавлено новых: {added}\n"
        f"Дубликаты пропущены."
    )


@dp.message(F.text)
async def handle_text(message: Message):
    rows = parse_text(message.text)
    if not rows:
        await message.answer("Не нашёл ни одной подходящей строки 🤔")
        return
    new_count = save_rows(rows, source="message")
    preview = "\n".join(f"@{u} → {url}" for u, _, _, url in rows[:15])
    await message.answer(
        f"Найдено: {len(rows)}\n"
        f"Добавлено новых: {new_count}\n\n"
        f"Пример:\n{preview}"
    )


# ================== WEBHOOK + ВЕБ-СЕРВЕР ==================
async def on_startup(bot: Bot):
    await bot.set_webhook(WEBHOOK_URL, drop_pending_updates=True)
    print(f"Webhook set to {WEBHOOK_URL}")


async def on_shutdown(bot: Bot):
    await bot.delete_webhook()


def main():
    init_db()

    app = web.Application()

    webhook_requests_handler = SimpleRequestHandler(dispatcher=dp, bot=bot)
    webhook_requests_handler.register(app, path=WEBHOOK_PATH)

    setup_application(app, dp, bot=bot)
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    async def health(request):
        return web.Response(text="OK")

    app.router.add_get("/health", health)
    app.router.add_get("/", health)

    port = int(os.environ.get("PORT", 8080))
    web.run_app(app, host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
