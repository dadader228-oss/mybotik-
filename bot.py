# -*- coding: utf-8 -*-
"""
Telegram-бот для скачивания медиа с YouTube, TikTok, Pinterest и других площадок.

Стек: Python 3.10+, aiogram 3.x, yt-dlp, aiosqlite, FFmpeg.
Вся логика находится в одном файле bot.py. База данных database.db создаётся
автоматически рядом с bot.py при первом запуске.

Перед запуском:
  1. Установите зависимости:  pip install aiogram yt-dlp aiosqlite
  2. Установите FFmpeg и добавьте его в PATH.
  3. Впишите свои значения в блок НАСТРОЙКИ ниже.
  4. (Необязательно) Чтобы отправлять файлы больше 50 МБ (до 2 ГБ), запустите
     собственный сервер telegram-bot-api с флагом --local и укажите LOCAL_API_URL.
  5. Запустите:  python bot.py

Как включить отправку файлов до 2 ГБ (локальный Bot API сервер):
  Ограничение 50 МБ — это лимит облачного api.telegram.org, в коде его обойти
  нельзя. Telegram разрешает ботам загружать файлы до 2000 МБ только через
  собственный сервер telegram-bot-api, запущенный в локальном режиме (--local).
  Шаги:
    1) Получите api_id и api_hash на https://my.telegram.org (API development tools).
    2) Запустите сервер (Docker-образ aiogram/telegram-bot-api):
         docker run -d --name telegram-bot-api --restart always \\
           -p 127.0.0.1:8081:8081 \\
           -e TELEGRAM_API_ID=<api_id> -e TELEGRAM_API_HASH=<api_hash> \\
           -e TELEGRAM_LOCAL=1 \\
           -v telegram-bot-api-data:/var/lib/telegram-bot-api \\
           aiogram/telegram-bot-api:latest
       (без Docker: соберите tdlib/telegram-bot-api и запустите
        telegram-bot-api --local --api-id=... --api-hash=... --http-port=8081)
    3) Один раз выйдите бота из облачного API (остановив бота):
         curl "https://api.telegram.org/bot<BOT_TOKEN>/logOut"
    4) В блоке НАСТРОЙКИ укажите LOCAL_API_URL = "http://127.0.0.1:8081".
  После этого лимит файла станет MAX_FILE_SIZE_MB (2000 МБ), а таймаут
  запросов — LOCAL_API_TIMEOUT. Бот и сервер должны быть доступны друг другу;
  на диске нужно место под временные файлы до ~2 ГБ на скачивание.
"""

import asyncio
import html
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode, urlparse

import aiohttp
import aiosqlite
import yt_dlp

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ChatMemberStatus, ContentType, ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import BaseFilter, Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeDefault,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
    LinkPreviewOptions,
    Message,
    PreCheckoutQuery,
    ReplyKeyboardMarkup,
    TelegramObject,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder


# ============================================================================
#                               НАСТРОЙКИ
# ============================================================================

# Токен бота от @BotFather (обязательно замените)
BOT_TOKEN = "PUT_YOUR_BOT_TOKEN_HERE"

# Telegram ID администраторов (числа). Например: [123456789, 987654321]
ADMIN_IDS: list[int] = [123456789]

# Юзернейм менеджера для покупки VIP за рубли / крипту (без @)
MANAGER_USERNAME = "manager_username"

# Цена VIP-подписки в Telegram Stars
VIP_PRICE_STARS = 200

# Срок VIP-подписки в днях
VIP_DAYS = 30

# Максимум бесплатных скачиваний в сутки (сброс каждые 24 часа)
FREE_DAILY_LIMIT = 5

# Юзернейм бота без @ (при запуске автоматически уточняется через getMe)
BOT_USERNAME = "your_bot_username"

# ==================== ЛОКАЛЬНЫЙ СЕРВЕР BOT API (ФАЙЛЫ ДО 2 ГБ) ====================
# Облачный Telegram Bot API (api.telegram.org) разрешает ботам отправлять файлы
# максимум 50 МБ. Чтобы отправлять файлы до 2 ГБ, нужен собственный сервер
# telegram-bot-api, запущенный с флагом --local (см. инструкцию в docstring выше
# и в README). Укажите здесь адрес этого сервера.
#
# Пока LOCAL_API_URL пустой — бот работает через облачный Telegram Bot API
# и автоматически ограничивает размер отправляемого файла 50 МБ.
# Пример: LOCAL_API_URL = "http://127.0.0.1:8081"
LOCAL_API_URL = ""

# Максимальный размер отправляемого файла (МБ) при работе через локальный сервер.
# Технический предел Telegram — 2000 МБ (2 ГБ).
MAX_FILE_SIZE_MB = 2000

# Таймаут одного запроса к локальному серверу, секунды (загрузка 2 ГБ идёт долго)
LOCAL_API_TIMEOUT = 3600

# Таймаут одного запроса к облачному Bot API, секунды
CLOUD_API_TIMEOUT = 300

# Жёсткий лимит облачного Telegram Bot API на отправку файла ботом (МБ)
CLOUD_FILE_SIZE_LIMIT_MB = 50

# Лимит Telegram на отправку фото (10 МБ); большие фото уходят документом
MAX_PHOTO_SIZE = 10 * 1024 * 1024

DAY_SECONDS = 24 * 60 * 60

# ============================================================================
#                         ПУТИ, ЛОГИ, КОНСТАНТЫ
# ============================================================================

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "database.db"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("media_bot")
logging.getLogger("aiogram.event").setLevel(logging.WARNING)
logging.getLogger("aiogram.dispatcher").setLevel(logging.WARNING)
logging.getLogger("yt_dlp").setLevel(logging.WARNING)

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

BTN_VIP = "💎 VIP-подписка"
BTN_PROFILE = "👤 Профиль"
BTN_HELP = "ℹ️ Помощь"
BTN_MYID = "🆔 Мой ID"
BTN_ADMIN = "🛠 Админ-панель"

ALL_MENU_TEXTS = {BTN_VIP, BTN_PROFILE, BTN_HELP, BTN_MYID, BTN_ADMIN}

ADMIN_PANEL_TEXT = (
    "🛠 <b>Админ-панель</b>\n\n"
    "Выберите действие:"
)

TOO_BIG_MARKERS = ("too big", "too large", "request entity too large", "file is too big")

URL_RE = re.compile(
    r"(?<![\w.])("
    r"https?://[^\s<>\"']+"
    r"|www\.[^\s<>\"']+"
    r"|(?:youtu\.be|youtube\.com|tiktok\.com|vt\.tiktok\.com|vm\.tiktok\.com|pin\.it"
    r"|pinterest\.[a-z.]+|instagram\.com|instagr\.am|twitter\.com|x\.com|t\.co|vk\.com"
    r"|vkvideo\.ru|vk\.ru|rutube\.ru|ok\.ru|soundcloud\.com|vimeo\.com|reddit\.com"
    r"|redd\.it|twitch\.tv|facebook\.com|fb\.watch|dailymotion\.com|dai\.ly"
    r"|likee\.[a-z]+|snapchat\.com|telegram\.me|t\.me)/[^\s<>\"']*"
    r")",
    re.IGNORECASE,
)

PINTEREST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
}

EXT_BY_CONTENT_TYPE = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
}

KNOWN_MEDIA_EXTS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif",
    ".mp4", ".mov", ".webm", ".mkv", ".m4v",
    ".mp3", ".m4a",
}

# Пользователи, у которых прямо сейчас идёт скачивание (защита от двойного клика)
ACTIVE_DOWNLOADS: set[int] = set()

# Флаг активной рассылки и фоновые задачи
BROADCAST_IN_PROGRESS = False
BACKGROUND_TASKS: set[asyncio.Task] = set()


# ============================================================================
#                                  FSM
# ============================================================================

class DownloadStates(StatesGroup):
    waiting_subscription = State()
    choose_format = State()


class AdminStates(StatesGroup):
    give_vip_id = State()
    give_vip_days = State()
    take_vip_id = State()
    ban_id = State()
    unban_id = State()
    channel_id = State()
    channel_link = State()
    broadcast_content = State()


# ============================================================================
#                              БАЗА ДАННЫХ
# ============================================================================

@asynccontextmanager
async def get_db():
    """Открывает соединение с SQLite с row_factory=Row и закрывает после использования."""
    db = await aiosqlite.connect(str(DB_PATH), timeout=30)
    db.row_factory = aiosqlite.Row
    try:
        yield db
    finally:
        await db.close()


async def db_init() -> None:
    """Создаёт таблицы базы данных, если их ещё нет."""
    async with get_db() as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                joined_at INTEGER NOT NULL DEFAULT 0,
                last_seen_at INTEGER NOT NULL DEFAULT 0,
                vip_until INTEGER NOT NULL DEFAULT 0,
                is_banned INTEGER NOT NULL DEFAULT 0,
                downloads_count INTEGER NOT NULL DEFAULT 0,
                downloads_reset_at INTEGER NOT NULL DEFAULT 0,
                downloads_total INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id TEXT NOT NULL UNIQUE,
                invite_link TEXT NOT NULL,
                title TEXT
            );

            CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                platform TEXT,
                fmt TEXT,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                currency TEXT NOT NULL,
                days INTEGER NOT NULL,
                charge_id TEXT,
                created_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_downloads_created_at ON downloads(created_at);
            CREATE INDEX IF NOT EXISTS idx_users_vip_until ON users(vip_until);
            """
        )
        await db.commit()


async def get_user(user_id: int) -> Optional[dict]:
    async with get_db() as db:
        async with db.execute("SELECT * FROM users WHERE user_id = ?", (int(user_id),)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None


async def ensure_user(user: Any) -> Optional[dict]:
    """Создаёт запись пользователя или обновляет его имя/username/время визита."""
    now = int(time.time())
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO users (user_id, username, first_name, joined_at, last_seen_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name,
                last_seen_at = excluded.last_seen_at
            """,
            (int(user.id), user.username, user.first_name, now, now),
        )
        await db.commit()
    return await get_user(int(user.id))


async def extend_vip(user_id: int, days: int) -> int:
    """Продлевает VIP на days дней (от текущей даты или от конца текущего VIP)."""
    now = int(time.time())
    user = await get_user(user_id)
    if not user:
        raise ValueError("Пользователь не найден")
    base = max(now, int(user.get("vip_until") or 0))
    new_until = base + int(days) * DAY_SECONDS
    async with get_db() as db:
        await db.execute("UPDATE users SET vip_until = ? WHERE user_id = ?", (new_until, int(user_id)))
        await db.commit()
    return new_until


async def set_vip_until(user_id: int, timestamp: int) -> None:
    async with get_db() as db:
        await db.execute("UPDATE users SET vip_until = ? WHERE user_id = ?", (int(timestamp), int(user_id)))
        await db.commit()


async def set_banned(user_id: int, banned: bool) -> None:
    async with get_db() as db:
        await db.execute(
            "UPDATE users SET is_banned = ? WHERE user_id = ?",
            (1 if banned else 0, int(user_id)),
        )
        await db.commit()


async def register_download(user_id: int, platform: str, fmt: str) -> None:
    """Учитывает успешное скачивание: обновляет суточный счётчик Free и пишет лог."""
    now = int(time.time())
    new_reset = now + DAY_SECONDS
    async with get_db() as db:
        await db.execute(
            """
            UPDATE users SET
                downloads_count = CASE WHEN downloads_reset_at <= ? THEN 1 ELSE downloads_count + 1 END,
                downloads_reset_at = CASE WHEN downloads_reset_at <= ? THEN ? ELSE downloads_reset_at END,
                downloads_total = downloads_total + 1
            WHERE user_id = ?
            """,
            (now, now, new_reset, int(user_id)),
        )
        await db.execute(
            "INSERT INTO downloads (user_id, platform, fmt, created_at) VALUES (?, ?, ?, ?)",
            (int(user_id), platform, fmt, now),
        )
        await db.commit()


async def log_payment(user_id: int, amount: int, currency: str, days: int, charge_id: str) -> None:
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO payments (user_id, amount, currency, days, charge_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (int(user_id), int(amount), currency, int(days), charge_id, int(time.time())),
        )
        await db.commit()


async def get_channels() -> list[dict]:
    async with get_db() as db:
        async with db.execute("SELECT id, channel_id, invite_link, title FROM channels ORDER BY id") as cur:
            rows = await cur.fetchall()
    return [dict(row) for row in rows]


async def add_or_update_channel(channel_id: str, invite_link: str, title: Optional[str]) -> None:
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO channels (channel_id, invite_link, title)
            VALUES (?, ?, ?)
            ON CONFLICT(channel_id) DO UPDATE SET
                invite_link = excluded.invite_link,
                title = COALESCE(excluded.title, channels.title)
            """,
            (channel_id, invite_link, title),
        )
        await db.commit()


async def delete_channel_by_row_id(row_id: int) -> None:
    async with get_db() as db:
        await db.execute("DELETE FROM channels WHERE id = ?", (int(row_id),))
        await db.commit()


async def get_stats() -> dict:
    now = int(time.time())
    day_start = int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    async with get_db() as db:
        async with db.execute("SELECT COUNT(*) AS c FROM users") as cur:
            total_users = (await cur.fetchone())["c"]
        async with db.execute("SELECT COUNT(*) AS c FROM users WHERE vip_until > ?", (now,)) as cur:
            active_vip = (await cur.fetchone())["c"]
        async with db.execute("SELECT COUNT(*) AS c FROM users WHERE is_banned = 1") as cur:
            banned = (await cur.fetchone())["c"]
        async with db.execute("SELECT COUNT(*) AS c FROM downloads WHERE created_at >= ?", (day_start,)) as cur:
            downloads_today = (await cur.fetchone())["c"]
        async with db.execute("SELECT COUNT(*) AS c FROM downloads") as cur:
            downloads_total = (await cur.fetchone())["c"]
    return {
        "total_users": int(total_users),
        "active_vip": int(active_vip),
        "banned": int(banned),
        "downloads_today": int(downloads_today),
        "downloads_total": int(downloads_total),
    }


async def get_broadcast_user_ids(audience: str) -> list[int]:
    """Возвращает ID получателей рассылки (забаненные исключаются всегда)."""
    now = int(time.time())
    async with get_db() as db:
        if audience == "free":
            async with db.execute(
                "SELECT user_id FROM users WHERE is_banned = 0 AND vip_until <= ? ORDER BY user_id",
                (now,),
            ) as cur:
                rows = await cur.fetchall()
        else:
            async with db.execute("SELECT user_id FROM users WHERE is_banned = 0 ORDER BY user_id") as cur:
                rows = await cur.fetchall()
    ids = [int(row["user_id"]) for row in rows]
    if audience == "free":
        ids = [uid for uid in ids if uid not in ADMIN_IDS and not has_vip({"user_id": uid, "vip_until": 0})]
    return ids


# ============================================================================
#                         ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================================

def now_ts() -> int:
    return int(time.time())


def fmt_dt(timestamp: int) -> str:
    return datetime.fromtimestamp(int(timestamp)).strftime("%d.%m.%Y %H:%M")


def fmt_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours} ч {minutes:02d} мин"
    if minutes:
        return f"{minutes} мин {secs:02d} сек"
    return f"{secs} сек"


def to_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def has_vip(user: Optional[dict]) -> bool:
    """VIP-статус. Администраторы также получают доступ без ограничений."""
    if not user:
        return False
    uid = to_int(user.get("user_id"))
    if uid in ADMIN_IDS:
        return True
    return to_int(user.get("vip_until")) > now_ts()


def free_limit_state(user: dict) -> tuple[int, int]:
    """
    Возвращает (использовано_сегодня, timestamp_сброса).
    Если 24-часовое окно истекло или ещё не начиналось — (0, 0).
    """
    reset_at = to_int(user.get("downloads_reset_at"))
    used = to_int(user.get("downloads_count"))
    if reset_at <= now_ts():
        return 0, 0
    return used, reset_at


def format_label(fmt: str) -> str:
    return {
        "video_max": "Видео (максимальное качество 1080p+)",
        "video_720": "Видео (720p)",
        "audio": "Только звук (MP3)",
        "pinterest_original": "Оригинальное качество (Pinterest)",
    }.get(fmt, fmt)


def extract_url(text: str) -> Optional[str]:
    match = URL_RE.search(text or "")
    if not match:
        return None
    url = match.group(1).rstrip(".,;:!?)]}>\"'")
    if url.lower().startswith("www."):
        url = "https://" + url
    elif not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url
    return url


def detect_platform(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        host = ""
    if host.startswith("www."):
        host = host[4:]
    if host in ("youtu.be", "youtube.com", "m.youtube.com", "music.youtube.com", "youtube-nocookie.com") or host.endswith(".youtube.com"):
        return "YouTube"
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return "TikTok"
    if host == "pin.it" or host.endswith(".pin.it") or host.startswith("pinterest.") or ".pinterest." in host:
        return "Pinterest"
    if host == "instagr.am" or host == "instagram.com" or host.endswith(".instagram.com"):
        return "Instagram"
    if host in ("x.com", "twitter.com", "t.co", "mobile.twitter.com", "vxtwitter.com", "fxtwitter.com"):
        return "X (Twitter)"
    if host in ("fb.watch", "facebook.com") or host.endswith(".facebook.com") or host == "fb.com":
        return "Facebook"
    if host in ("vk.com", "vk.ru", "vkvideo.ru", "m.vk.com", "m.vk.ru") or host.endswith(".vk.com") or host.endswith(".vk.ru") or host.endswith(".vkvideo.ru"):
        return "VK"
    if host == "vimeo.com" or host.endswith(".vimeo.com"):
        return "Vimeo"
    if host in ("reddit.com", "redd.it") or host.endswith(".reddit.com"):
        return "Reddit"
    if host == "soundcloud.com" or host.endswith(".soundcloud.com"):
        return "SoundCloud"
    if host == "twitch.tv" or host.endswith(".twitch.tv"):
        return "Twitch"
    if host in ("dailymotion.com", "dai.ly") or host.endswith(".dailymotion.com"):
        return "Dailymotion"
    if host.startswith("likee."):
        return "Likee"
    if host == "snapchat.com" or host.endswith(".snapchat.com"):
        return "Snapchat"
    if host == "rutube.ru" or host.endswith(".rutube.ru"):
        return "Rutube"
    if host in ("ok.ru", "m.ok.ru") or host.endswith(".ok.ru"):
        return "OK.ru"
    if host in ("t.me", "telegram.me"):
        return "Telegram"
    return "Другая площадка"


def normalize_channel_ref(value: str) -> Any:
    value = (value or "").strip()
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return value if value.startswith("@") else "@" + value


def parse_telegram_id(text: Optional[str]) -> Optional[int]:
    value = (text or "").strip()
    if not re.fullmatch(r"\d{1,20}", value):
        return None
    number = int(value)
    if number <= 0:
        return None
    return number


def strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text or "")


def friendly_download_error(exc: Exception) -> str:
    raw = strip_ansi(str(exc)).strip()
    raw = re.sub(r"^ERROR:\s*", "", raw, flags=re.IGNORECASE).strip()
    low = raw.lower()
    if "unsupported url" in low:
        return "❌ Эта ссылка не поддерживается."
    if (
        "private video" in low
        or "video unavailable" in low
        or "this video is unavailable" in low
        or "not available" in low
        or "has been removed" in low
        or "content isn't available" in low
    ):
        return "🔒 Видео недоступно: возможно, оно приватное или удалено."
    if (
        "sign in" in low
        or "not a bot" in low
        or "login required" in low
        or "cookies" in low
        or "age-restricted" in low
    ):
        return "🔐 Площадка требует авторизацию (например, YouTube ограничил доступ). Попробуйте другую ссылку или позже."
    if "requested format is not available" in low:
        return "🎞 Выбранный формат недоступен для этого видео. Попробуйте другой формат."
    if "ffmpeg" in low and ("not found" in low or "not installed" in low or "please install" in low):
        return "⚙️ Не найден FFmpeg. Установите FFmpeg и добавьте его в PATH."
    if "timed out" in low or "timeout" in low:
        return "🌐 Превышено время ожидания. Проверьте соединение и попробуйте снова."
    if "http error 404" in low or "404: not found" in low:
        return "🔍 Страница не найдена (404). Проверьте ссылку."
    if "http error 403" in low or "403: forbidden" in low:
        return "🚫 Доступ запрещён (403). Возможно, контент защищён или требует входа."
    first_line = raw.splitlines()[0] if raw else "Неизвестная ошибка"
    if len(first_line) > 250:
        first_line = first_line[:247] + "..."
    return f"Причина: <code>{html.escape(first_line)}</code>"


async def notify_user(bot: Bot, user_id: int, text: str, reply_markup=None) -> bool:
    try:
        await bot.send_message(
            chat_id=int(user_id),
            text=text,
            reply_markup=reply_markup,
            link_preview_options=NO_PREVIEW,
        )
        return True
    except TelegramAPIError as exc:
        logger.info("Не удалось уведомить пользователя %s: %s", user_id, exc)
        return False


async def safe_send_message(bot: Bot, chat_id: int, text: str, reply_markup=None) -> Optional[Message]:
    try:
        return await bot.send_message(
            chat_id=int(chat_id),
            text=text,
            reply_markup=reply_markup,
            link_preview_options=NO_PREVIEW,
        )
    except TelegramAPIError as exc:
        logger.warning("Не удалось отправить сообщение %s: %s", chat_id, exc)
        return None


async def answer_callback(callback: CallbackQuery, text: Optional[str] = None, show_alert: bool = False) -> None:
    try:
        if text is None:
            await callback.answer()
        else:
            await callback.answer(text=text, show_alert=show_alert)
    except TelegramBadRequest:
        pass


async def edit_callback_message(callback: CallbackQuery, text: str, reply_markup=None) -> None:
    """Редактирует сообщение, к которому привязана кнопка; если нельзя — шлёт новое."""
    msg = callback.message
    if isinstance(msg, Message):
        try:
            await msg.edit_text(text, reply_markup=reply_markup, link_preview_options=NO_PREVIEW)
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
    try:
        await callback.bot.send_message(
            chat_id=callback.from_user.id,
            text=text,
            reply_markup=reply_markup,
            link_preview_options=NO_PREVIEW,
        )
    except TelegramAPIError as exc:
        logger.warning("Не удалось отредактировать/отправить сообщение: %s", exc)


async def call_with_retry(func, *args, **kwargs):
    """Вызывает метод Telegram API, пережидая флуд-лимит (TelegramRetryAfter)."""
    last_error: Optional[Exception] = None
    for _ in range(4):
        try:
            return await func(*args, **kwargs)
        except TelegramRetryAfter as exc:
            last_error = exc
            retry_after = float(getattr(exc, "retry_after", 3) or 3)
            await asyncio.sleep(retry_after + 0.5)
    if last_error is not None:
        raise last_error
    raise RuntimeError("Не удалось выполнить запрос к Telegram API")


def looks_like_too_big(exc: Exception) -> bool:
    low = str(exc).lower()
    return any(marker in low for marker in TOO_BIG_MARKERS)


def is_local_api_enabled() -> bool:
    """True, если настроен собственный сервер Bot API (файлы до 2 ГБ)."""
    return bool(str(LOCAL_API_URL or "").strip())


def max_file_size_mb() -> int:
    """Действующий лимит размера файла в МБ: 50 в облаке или MAX_FILE_SIZE_MB локально."""
    if is_local_api_enabled():
        try:
            limit_mb = int(MAX_FILE_SIZE_MB)
        except (TypeError, ValueError):
            limit_mb = 2000
        return max(1, min(limit_mb, 2000))
    return CLOUD_FILE_SIZE_LIMIT_MB


def max_file_size_bytes() -> int:
    return max_file_size_mb() * 1024 * 1024


async def get_missing_channels(bot: Bot, user_id: int, channels: list[dict]) -> list[dict]:
    """Возвращает каналы из списка, на которые пользователь НЕ подписан."""
    missing: list[dict] = []
    for channel in channels:
        chat_ref = normalize_channel_ref(str(channel["channel_id"]))
        subscribed = False
        try:
            member = await bot.get_chat_member(chat_id=chat_ref, user_id=int(user_id))
            status = member.status
            if status in (
                ChatMemberStatus.CREATOR,
                ChatMemberStatus.ADMINISTRATOR,
                ChatMemberStatus.MEMBER,
            ):
                subscribed = True
            elif status == ChatMemberStatus.RESTRICTED:
                subscribed = bool(getattr(member, "is_member", False))
        except TelegramAPIError as exc:
            logger.warning("Не удалось проверить подписку на канал %s: %s", channel["channel_id"], exc)
            subscribed = False
        if not subscribed:
            missing.append(channel)
    return missing


# ============================================================================
#                               КЛАВИАТУРЫ
# ============================================================================

def main_menu_kb(user_id: int) -> ReplyKeyboardMarkup:
    builder = ReplyKeyboardBuilder()
    builder.row(KeyboardButton(text=BTN_VIP), KeyboardButton(text=BTN_PROFILE))
    builder.row(KeyboardButton(text=BTN_HELP), KeyboardButton(text=BTN_MYID))
    if int(user_id) in ADMIN_IDS:
        builder.row(KeyboardButton(text=BTN_ADMIN))
    return builder.as_markup(resize_keyboard=True)


def limit_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="💎 Оформить VIP", callback_data="vip:open")
    return kb.as_markup()


def vip_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(
        text=f"💳 Оплатить {VIP_PRICE_STARS} ⭐️ на {VIP_DAYS} дней (Telegram Stars)",
        callback_data="vip:stars",
    )
    kb.button(text="💵 Купить за рубли / крипту", callback_data="vip:manager")
    kb.adjust(1)
    return kb.as_markup()


def format_kb(platform: str, vip: bool) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if platform == "Pinterest":
        kb.button(text="🖼 Скачать в оригинальном качестве", callback_data="fmt:pinterest_original")
    else:
        if vip:
            kb.button(text="🎬 Видео (Максимальное качество 1080p+)", callback_data="fmt:video_max")
            kb.button(text="🎬 Видео (720p)", callback_data="fmt:video_720")
        else:
            kb.button(text="🎬 Видео (до 720p)", callback_data="fmt:video_720")
        kb.button(text="🎵 Только звук (MP3)", callback_data="fmt:audio")
    kb.adjust(1)
    return kb.as_markup()


def subscription_kb(channels: list[dict]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for channel in channels:
        title = str(channel.get("title") or channel.get("channel_id") or "Канал")
        if len(title) > 40:
            title = title[:39] + "…"
        kb.button(text=f"📢 {title}", url=str(channel["invite_link"]))
    kb.button(text="✅ Проверить подписку", callback_data="sub:check")
    kb.button(text="💎 Купить VIP без подписок", callback_data="vip:open")
    kb.adjust(1)
    return kb.as_markup()


def retry_kb(fmt: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if fmt in ("video_max", "video_720", "audio", "pinterest_original"):
        kb.button(text="🔄 Попробовать снова", callback_data=f"fmt:{fmt}")
    kb.button(text="⬅️ Выбрать другой формат", callback_data="dl:menu")
    kb.adjust(1)
    return kb.as_markup()


def too_big_kb(vip: bool, fmt: str, platform: str) -> Optional[InlineKeyboardMarkup]:
    if platform == "Pinterest":
        return None
    kb = InlineKeyboardBuilder()
    added = False
    if vip and fmt == "video_max":
        kb.button(text="🎬 Видео (720p)", callback_data="fmt:video_720")
        added = True
    if fmt != "audio":
        kb.button(text="🎵 Только звук (MP3)", callback_data="fmt:audio")
        added = True
    if not added:
        return None
    kb.button(text="⬅️ Выбрать другой формат", callback_data="dl:menu")
    kb.adjust(1)
    return kb.as_markup()


def admin_panel_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="📊 Статистика", callback_data="adm:stats")
    kb.button(text="🎁 Выдать VIP", callback_data="adm:give_vip")
    kb.button(text="🚫 Забрать VIP", callback_data="adm:take_vip")
    kb.button(text="⛔ Забанить пользователя", callback_data="adm:ban")
    kb.button(text="✅ Разбанить пользователя", callback_data="adm:unban")
    kb.button(text="📢 Обязательные подписки", callback_data="adm:channels")
    kb.button(text="📨 Рассылка", callback_data="adm:broadcast")
    kb.button(text="✖️ Закрыть", callback_data="adm:close")
    kb.adjust(2, 2, 2, 1, 1)
    return kb.as_markup()


def back_to_panel_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ В админ-панель", callback_data="adm:panel")
    return kb.as_markup()


def cancel_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data="adm:cancel")
    return kb.as_markup()


# ============================================================================
#                          ТЕКСТЫ СООБЩЕНИЙ
# ============================================================================

def vip_text(user: dict) -> str:
    lines = [
        "💎 <b>VIP-подписка</b>",
        "",
        "Что даёт VIP:",
        "• ♾ <b>Безлимитные скачивания</b> — без суточного лимита",
        "• 🎬 <b>Максимальное качество</b> — 1080p, 2K, 4K",
        "• 🚫 <b>Отключение обязательных подписок</b>",
        "• 📵 <b>Отключение рекламы</b>",
        "",
        f"Стоимость: <b>{VIP_PRICE_STARS} ⭐️ на {VIP_DAYS} дней</b>",
    ]
    if to_int(user.get("vip_until")) > now_ts():
        lines += [
            "",
            f"✅ Ваш VIP активен до <b>{fmt_dt(to_int(user['vip_until']))}</b>. Новая покупка продлит срок.",
        ]
    lines += ["", "Выберите способ оплаты:"]
    return "\n".join(lines)


def limit_exhausted_text(user: dict) -> str:
    _, reset_at = free_limit_state(user)
    left = max(0, reset_at - now_ts())
    reset_line = f"⏳ Счётчик сбросится через <b>{fmt_duration(left)}</b>.\n\n" if left > 0 else ""
    return (
        "❌ <b>Лимит бесплатных скачиваний исчерпан</b>\n\n"
        f"Вы использовали <b>{FREE_DAILY_LIMIT} из {FREE_DAILY_LIMIT}</b> скачиваний за сутки.\n"
        f"{reset_line}"
        "💎 Оформите VIP-подписку, чтобы скачивать без ограничений и в максимальном качестве 1080p+."
    )


def profile_text(user: dict) -> str:
    uid = to_int(user.get("user_id"))
    vip_until = to_int(user.get("vip_until"))
    lines = ["👤 <b>Профиль</b>", "", f"🆔 Ваш Telegram ID: <code>{uid}</code>"]
    name = html.escape(str(user.get("first_name") or ""))
    username = user.get("username")
    if username:
        lines.append(f"👤 Имя: {name} (@{html.escape(str(username))})")
    elif name:
        lines.append(f"👤 Имя: {name}")
    if vip_until > now_ts():
        lines.append(f"💎 Статус: <b>VIP</b> до <b>{fmt_dt(vip_until)}</b>")
        lines.append("📥 Скачиваний сегодня: <b>безлимит</b>")
    elif uid in ADMIN_IDS:
        lines.append("🛠 Статус: <b>Администратор</b> (доступ без ограничений)")
        lines.append("📥 Скачиваний сегодня: <b>безлимит</b>")
    else:
        used, reset_at = free_limit_state(user)
        suffix = f" (сброс через {fmt_duration(reset_at - now_ts())})" if used > 0 and reset_at > now_ts() else ""
        lines.append("🆓 Статус: <b>Free</b>")
        lines.append(f"📥 Скачиваний сегодня: <b>{used}/{FREE_DAILY_LIMIT}</b>{suffix}")
    lines.append(f"📊 Всего скачиваний: <b>{to_int(user.get('downloads_total'))}</b>")
    return "\n".join(lines)


def help_text() -> str:
    return (
        "ℹ️ <b>Как пользоваться ботом</b>\n\n"
        "1. Отправьте ссылку на видео, фото или аудио.\n"
        "2. Выберите формат во встроенных кнопках.\n"
        "3. Получите готовый файл с подписью.\n\n"
        "<b>Поддерживаемые площадки:</b> YouTube, TikTok, Pinterest, Instagram, VK, "
        "X (Twitter), Facebook, Vimeo, Reddit, SoundCloud, Twitch, Rutube, OK.ru, Likee, "
        "Snapchat, Dailymotion и другие (через yt-dlp).\n\n"
        "<b>Особенности:</b>\n"
        f"• 🆓 Free: до {FREE_DAILY_LIMIT} скачиваний в сутки, видео до 720p и MP3.\n"
        "• 💎 VIP: безлимит, максимальное качество 1080p/2K/4K, без обязательных подписок и рекламы.\n"
        "• 🖼 Pinterest: картинки, GIF и видео скачиваются в оригинальном качестве.\n"
        "• 📦 Ограничение Telegram: бот может отправить файл размером не более 50 МБ.\n\n"
        "<b>Команды:</b> /start, /help, /vip, /profile, /cancel"
    )


def format_text(platform: str, user: dict) -> str:
    vip = has_vip(user)
    if platform == "Pinterest":
        hint = "🖼 Это Pinterest — медиа будет скачано в <b>оригинальном качестве</b> (картинка, GIF или видео)."
    elif vip:
        hint = "💎 Доступно максимальное качество (1080p, 2K, 4K)."
    else:
        used, _ = free_limit_state(user)
        hint = (
            "🆓 Осталось бесплатных скачиваний сегодня: "
            f"<b>{max(0, FREE_DAILY_LIMIT - used)}/{FREE_DAILY_LIMIT}</b>."
        )
    return f"🔗 Платформа: <b>{html.escape(platform)}</b>\n\n{hint}\n\nВыберите формат:"


def subscription_text(channels: list[dict]) -> str:
    lines = [
        "🔒 <b>Обязательная подписка</b>",
        "",
        "Чтобы скачать медиа, подпишитесь на каналы ниже:",
        "",
    ]
    for channel in channels:
        title = html.escape(str(channel.get("title") or channel.get("channel_id") or "Канал"))
        lines.append(f"• <b>{title}</b>")
    lines += ["", "После подписки нажмите «✅ Проверить подписку»."]
    return "\n".join(lines)


async def channels_view() -> tuple[str, InlineKeyboardMarkup]:
    channels = await get_channels()
    lines = ["📢 <b>Обязательные подписки</b>", ""]
    if not channels:
        lines.append("Список пуст. Пока каналов нет — проверка подписки не выполняется.")
    else:
        lines.append("Пользователи (кроме VIP) должны быть подписаны на каналы:")
        lines.append("")
        for channel in channels:
            title = html.escape(str(channel.get("title") or channel.get("channel_id") or "Канал"))
            cid = html.escape(str(channel.get("channel_id") or ""))
            link = html.escape(str(channel.get("invite_link") or ""))
            lines.append(f"• <b>{title}</b>\n  ID: <code>{cid}</code>\n  Ссылка: {link}")
    kb = InlineKeyboardBuilder()
    for channel in channels:
        label = str(channel.get("title") or channel.get("channel_id") or channel.get("id"))
        if len(label) > 35:
            label = label[:34] + "…"
        kb.button(text=f"🗑 Удалить: {label}", callback_data=f"adm:chdel:{channel['id']}")
    kb.button(text="➕ Добавить канал", callback_data="adm:chadd")
    kb.button(text="⬅️ Назад", callback_data="adm:panel")
    kb.adjust(1)
    return "\n".join(lines), kb.as_markup()


# ============================================================================
#                         ФИЛЬТРЫ И MIDDLEWARE
# ============================================================================

class IsAdmin(BaseFilter):
    async def __call__(self, event: TelegramObject) -> bool:
        from_user = getattr(event, "from_user", None)
        return bool(from_user and from_user.id in ADMIN_IDS)


class AccessMiddleware(BaseMiddleware):
    """Создаёт/обновляет пользователя в БД и блокирует забаненных (кроме админов)."""

    async def __call__(self, handler, event, data):
        from_user = getattr(event, "from_user", None)
        if from_user is None or getattr(from_user, "is_bot", False):
            return await handler(event, data)

        user_row = await ensure_user(from_user)

        is_admin = from_user.id in ADMIN_IDS
        if not is_admin and user_row and to_int(user_row.get("is_banned")) == 1:
            if isinstance(event, Message):
                try:
                    await event.answer("🚫 Вы заблокированы в боте.")
                except TelegramAPIError:
                    pass
            elif isinstance(event, CallbackQuery):
                await answer_callback(event, "🚫 Вы заблокированы в боте.", show_alert=True)
            return None

        data["user_row"] = user_row
        return await handler(event, data)


# ============================================================================
#                       СКАЧИВАНИЕ: YT-DLP И PINTEREST
# ============================================================================

def clear_dir_files(directory: str) -> None:
    try:
        for name in os.listdir(directory):
            path = os.path.join(directory, name)
            try:
                if os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    os.remove(path)
            except OSError:
                pass
    except OSError:
        pass


def normalize_media_url(value: Any) -> str:
    url = html.unescape(str(value or "")).strip()
    url = url.replace("\\/", "/").replace("\\u002F", "/").replace("\\u0026", "&")
    if url.startswith("//"):
        url = "https:" + url
    return url


def extract_pinterest_pin_id(url: str) -> Optional[str]:
    if not url:
        return None
    match = re.search(r"/pin/(?:[^/?#]+--)?(\d{5,})", url)
    if match:
        return match.group(1)
    match = re.search(r"[?&]pin_id=(\d+)", url)
    if match:
        return match.group(1)
    return None


def pick_video_from_list(video_list: Any) -> Optional[dict]:
    """Выбирает лучший прямой MP4 из video_list Pinterest (HLS пропускается)."""
    if not isinstance(video_list, dict):
        return None
    best: Optional[tuple[int, dict]] = None
    for _, item in video_list.items():
        if not isinstance(item, dict):
            continue
        raw_url = item.get("url")
        if not isinstance(raw_url, str) or not raw_url.startswith("http"):
            continue
        url = normalize_media_url(raw_url)
        low = url.lower()
        if ".mp4" not in low:
            continue
        width = to_int(item.get("width"))
        height = to_int(item.get("height"))
        score = 1_000_000 + width * height + height
        if any(tag in low for tag in ("/1080p/", "/2k/", "/4k/")):
            score += 50_000_000
        elif "/720p/" in low:
            score += 10_000_000
        candidate = {
            "url": url,
            "width": width or None,
            "height": height or None,
            "duration": item.get("duration"),
        }
        if best is None or score > best[0]:
            best = (score, candidate)
    return best[1] if best else None


def pick_pinterest_media_from_api(data: Any) -> Optional[dict]:
    if not isinstance(data, dict):
        return None
    videos = data.get("videos")
    if isinstance(videos, dict):
        picked = pick_video_from_list(videos.get("video_list"))
        if picked:
            return picked
    story = data.get("story_pin_data")
    if isinstance(story, dict):
        for page in story.get("pages") or []:
            if not isinstance(page, dict):
                continue
            for block in page.get("blocks") or []:
                if not isinstance(block, dict):
                    continue
                video = block.get("video")
                if isinstance(video, dict):
                    picked = pick_video_from_list(video.get("video_list"))
                    if picked:
                        return picked
    images = data.get("images")
    if isinstance(images, dict):
        orig = images.get("orig")
        if isinstance(orig, dict) and isinstance(orig.get("url"), str) and orig["url"].startswith("http"):
            return {
                "url": normalize_media_url(orig["url"]),
                "width": to_int(orig.get("width")) or None,
                "height": to_int(orig.get("height")) or None,
            }
        best: Optional[tuple[int, str, dict]] = None
        for key, image in images.items():
            if not isinstance(image, dict):
                continue
            img_url = image.get("url")
            if not isinstance(img_url, str) or not img_url.startswith("http"):
                continue
            score = to_int(image.get("width")) * to_int(image.get("height"))
            if key == "orig":
                score += 10 ** 12
            if best is None or score > best[0]:
                best = (score, normalize_media_url(img_url), image)
        if best is not None:
            return {
                "url": best[1],
                "width": to_int(best[2].get("width")) or None,
                "height": to_int(best[2].get("height")) or None,
            }
    return None


def pick_pinterest_media_from_html(html_text: str) -> Optional[dict]:
    """Запасной парсер HTML-страницы Pinterest (если API недоступен)."""
    if not html_text:
        return None
    text = html.unescape(html_text).replace("\\/", "/").replace("\\u002F", "/")
    meta: dict[str, str] = {}
    for tag_match in re.finditer(r"<meta\b[^>]*>", text, flags=re.IGNORECASE):
        tag = tag_match.group(0)
        key_match = re.search(r'(?:property|name|itemprop)\s*=\s*["\']([^"\']+)["\']', tag, flags=re.IGNORECASE)
        val_match = re.search(r'content\s*=\s*["\']([^"\']*)["\']', tag, flags=re.IGNORECASE)
        if key_match and val_match:
            meta.setdefault(key_match.group(1).lower(), html.unescape(val_match.group(1)))
    for key in ("og:video:secure_url", "og:video:url", "og:video", "twitter:player:stream"):
        value = meta.get(key)
        if value and value.startswith("http") and ".m3u8" not in value.lower():
            return {"url": normalize_media_url(value)}
    best_video: Optional[tuple[int, str]] = None
    for key, raw_url in re.findall(
        r'"(V_[A-Za-z0-9_]+)"\s*:\s*\{[^{}]*?"url"\s*:\s*"([^"]+)"',
        text,
        flags=re.DOTALL,
    ):
        video_url = normalize_media_url(raw_url)
        low = video_url.lower()
        if not video_url.startswith("http") or ".mp4" not in low:
            continue
        digits = re.search(r"(\d+)", key)
        score = int(digits.group(1)) if digits else 0
        if any(tag in low for tag in ("/1080p/", "/2k/", "/4k/")):
            score += 1000
        elif "/720p/" in low:
            score += 500
        if best_video is None or score > best_video[0]:
            best_video = (score, video_url)
    if best_video is not None:
        return {"url": best_video[1]}
    orig_match = re.search(r'"orig"\s*:\s*\{[^{}]*?"url"\s*:\s*"([^"]+)"', text, flags=re.DOTALL)
    if orig_match:
        return {"url": normalize_media_url(orig_match.group(1))}
    for key in ("og:image:secure_url", "og:image", "twitter:image", "twitter:image:src"):
        value = meta.get(key)
        if value and value.startswith("http"):
            return {"url": normalize_media_url(value)}
    for match in re.finditer(r"https://v1\.pinimg\.com/videos/[^\"'\\\s<>]+\.mp4", text):
        return {"url": match.group(0)}
    return None


async def fetch_pinterest_pin_api(pin_id: str) -> Optional[dict]:
    options = json.dumps({"options": {"field_set_key": "unauth_react_main_pin", "id": pin_id}})
    api_url = "https://www.pinterest.com/resource/PinResource/get/?" + urlencode({"data": options})
    headers = {
        **PINTEREST_HEADERS,
        "X-Pinterest-PWS-Handler": "www/[username].js",
        "Accept": "application/json",
    }
    timeout = aiohttp.ClientTimeout(total=25, connect=15)
    try:
        async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
            async with session.get(api_url) as response:
                if response.status != 200:
                    logger.warning("Pinterest API вернул статус %s для pin %s", response.status, pin_id)
                    return None
                payload = await response.json(content_type=None)
        if isinstance(payload, dict):
            data = (payload.get("resource_response") or {}).get("data")
            if isinstance(data, dict):
                return data
    except Exception as exc:
        logger.warning("Ошибка Pinterest API для pin %s: %s", pin_id, exc)
    return None


async def resolve_pinterest_url(url: str) -> tuple[str, str]:
    """Переходит по ссылке (в т.ч. pin.it) и возвращает (конечный_URL, html)."""
    timeout = aiohttp.ClientTimeout(total=35, connect=20)
    async with aiohttp.ClientSession(headers=PINTEREST_HEADERS, timeout=timeout) as session:
        async with session.get(url, allow_redirects=True) as response:
            response.raise_for_status()
            final_url = str(response.url)
            if extract_pinterest_pin_id(final_url):
                return final_url, ""
            text = await response.text(errors="ignore")
            return final_url, text


def guess_extension(url: str, content_type: str) -> str:
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype in EXT_BY_CONTENT_TYPE:
        return EXT_BY_CONTENT_TYPE[ctype]
    path = urlparse(url).path
    ext = os.path.splitext(path)[1].lower()
    if ext in KNOWN_MEDIA_EXTS:
        return ext
    return ".bin"


async def download_url_to_file(media_url: str, out_dir: str) -> tuple[str, str]:
    headers = {**PINTEREST_HEADERS, "Referer": "https://www.pinterest.com/"}
    timeout = aiohttp.ClientTimeout(total=240, connect=30, sock_read=90)
    async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
        async with session.get(media_url, allow_redirects=True) as response:
            response.raise_for_status()
            content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if "text/html" in content_type:
                raise RuntimeError("Pinterest вернул HTML вместо медиафайла")
            ext = guess_extension(str(response.url), content_type)
            path = os.path.join(out_dir, "pinterest" + ext)
            with open(path, "wb") as file_obj:
                async for chunk in response.content.iter_chunked(64 * 1024):
                    if chunk:
                        file_obj.write(chunk)
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        raise RuntimeError("Скачанный файл пуст")
    return path, content_type


def pinterest_duration_seconds(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    if number > 1000:
        number = number / 1000.0
    return int(round(number))


def classify_media(path: str, content_type: str = "") -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".mp3":
        return "audio"
    if ext in (".jpg", ".jpeg", ".png"):
        return "photo"
    if ext == ".gif":
        return "animation"
    if ext in (".mp4", ".mov", ".mkv", ".webm", ".m4v"):
        return "video"
    if ext in (".webp", ".bmp", ".tiff", ".avif"):
        return "document"
    ctype = (content_type or "").lower()
    if ctype.startswith("image/"):
        return "photo" if ("jpeg" in ctype or "jpg" in ctype or "png" in ctype) else "document"
    if ctype.startswith("video/"):
        return "video"
    if ctype.startswith("audio/"):
        return "audio"
    return "document"


def build_media_result(
    path: str,
    platform: str = "",
    title: str = "",
    performer: str = "",
    duration: Any = None,
    width: Any = None,
    height: Any = None,
    content_type: str = "",
) -> dict:
    duration_int: Optional[int] = None
    if duration is not None and not isinstance(duration, bool):
        try:
            value = float(duration)
            if value > 0:
                duration_int = int(round(value))
        except (TypeError, ValueError):
            duration_int = None
    width_int = to_int(width) or None
    height_int = to_int(height) or None
    return {
        "path": path,
        "platform": platform,
        "title": (title or "Без названия").strip() or "Без названия",
        "performer": (performer or "").strip(),
        "duration": duration_int,
        "width": width_int,
        "height": height_int,
        "ext": os.path.splitext(path)[1].lower().lstrip("."),
        "kind": classify_media(path, content_type),
    }


def find_downloaded_file(out_dir: str, preferred_ext: Optional[str] = None) -> Optional[str]:
    candidates: list[tuple[int, str]] = []
    for root, _, files in os.walk(out_dir):
        for name in files:
            if name.startswith(".") or name.endswith((".part", ".ytdl", ".temp", ".tmp")):
                continue
            path = os.path.join(root, name)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if size > 0:
                candidates.append((size, path))
    if not candidates:
        return None
    if preferred_ext:
        preferred = [item for item in candidates if item[1].lower().endswith(preferred_ext.lower())]
        if preferred:
            preferred.sort(key=lambda item: item[0], reverse=True)
            return preferred[0][1]
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def run_ytdlp_sync(url: str, fmt: str, out_dir: str) -> dict:
    """Синхронное скачивание через yt-dlp (запускается в отдельном потоке)."""
    outtmpl = os.path.join(out_dir, "media.%(ext)s")
    options: dict[str, Any] = {
        "outtmpl": outtmpl,
        "noplaylist": True,
        "playlist_items": "1",
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "nocheckcertificate": True,
        "restrictfilenames": True,
        "windowsfilenames": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
        "concurrent_fragment_downloads": 4,
        "overwrites": True,
        "nopart": False,
    }
    preferred_ext: Optional[str] = None
    if fmt == "audio":
        options["format"] = "bestaudio/best"
        options["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ]
        preferred_ext = ".mp3"
    elif fmt == "video_max":
        options["format"] = "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b"
        options["merge_output_format"] = "mp4"
        options["remuxvideo"] = "mp4"
        preferred_ext = ".mp4"
    elif fmt == "video_720":
        options["format"] = (
            "bv*[height<=720][ext=mp4]+ba[ext=m4a]/"
            "bv*[height<=720]+ba/"
            "b[height<=720][ext=mp4]/"
            "b[height<=720]/"
            "best[height<=720]/best"
        )
        options["merge_output_format"] = "mp4"
        options["remuxvideo"] = "mp4"
        preferred_ext = ".mp4"
    else:
        options["format"] = "best"
        options["merge_output_format"] = "mp4"

    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=True)
        if isinstance(info, dict) and info.get("entries") is not None:
            entries = [entry for entry in info.get("entries") if entry]
            if entries:
                info = entries[0]
        path = find_downloaded_file(out_dir, preferred_ext)
        if not path:
            raise RuntimeError("yt-dlp не создал файл для скачивания")
    info = info if isinstance(info, dict) else {}
    duration = info.get("duration")
    width = info.get("width")
    height = info.get("height")
    if fmt == "audio":
        kind = "audio" if path.lower().endswith(".mp3") else classify_media(path)
    else:
        kind = classify_media(path)
    result = build_media_result(
        path=path,
        platform="",
        title=str(info.get("title") or "Без названия"),
        performer=str(info.get("uploader") or info.get("channel") or ""),
        duration=duration,
        width=width,
        height=height,
    )
    result["kind"] = kind
    return result


async def download_with_ytdlp(url: str, fmt: str, out_dir: str) -> dict:
    return await asyncio.to_thread(run_ytdlp_sync, url, fmt, out_dir)


async def download_pinterest(url: str, out_dir: str) -> dict:
    """Скачивает Pinterest в оригинальном качестве: картинка, GIF или видео."""
    pin_id = extract_pinterest_pin_id(url)
    html_text = ""
    if not pin_id:
        try:
            final_url, html_text = await resolve_pinterest_url(url)
            pin_id = extract_pinterest_pin_id(final_url)
        except Exception as exc:
            logger.warning("Не удалось открыть ссылку Pinterest %s: %s", url, exc)

    data: Optional[dict] = None
    if pin_id:
        data = await fetch_pinterest_pin_api(pin_id)

    picked = pick_pinterest_media_from_api(data) if data else None
    if not picked:
        if not html_text:
            try:
                _, html_text = await resolve_pinterest_url(url)
            except Exception as exc:
                logger.warning("Не удалось получить HTML Pinterest %s: %s", url, exc)
        if html_text:
            picked = pick_pinterest_media_from_html(html_text)

    if picked and picked.get("url"):
        try:
            path, content_type = await download_url_to_file(str(picked["url"]), out_dir)
            title = ""
            if data:
                title = str(
                    data.get("grid_title")
                    or data.get("title")
                    or data.get("closeup_unified_title")
                    or ""
                )
            return build_media_result(
                path=path,
                platform="Pinterest",
                title=title or "Pinterest",
                duration=pinterest_duration_seconds(picked.get("duration")),
                width=picked.get("width"),
                height=picked.get("height"),
                content_type=content_type,
            )
        except Exception as exc:
            logger.warning("Прямое скачивание Pinterest не удалось (%s), пробую yt-dlp", exc)
            clear_dir_files(out_dir)

    result = await download_with_ytdlp(url, "pinterest_original", out_dir)
    result["platform"] = "Pinterest"
    return result


# ============================================================================
#                          ОТПРАВКА ФАЙЛОВ В TELEGRAM
# ============================================================================

async def send_downloaded_media(bot: Bot, chat_id: int, result: dict, caption: str) -> Message:
    path = result["path"]
    kind = result.get("kind") or classify_media(path)
    size = os.path.getsize(path)

    if kind == "photo":
        if size <= MAX_PHOTO_SIZE:
            try:
                return await call_with_retry(
                    bot.send_photo,
                    chat_id=int(chat_id),
                    photo=FSInputFile(path),
                    caption=caption,
                )
            except TelegramBadRequest as exc:
                if looks_like_too_big(exc):
                    raise
                logger.warning("send_photo не удался (%s), отправляю документом", exc)
        return await call_with_retry(
            bot.send_document,
            chat_id=int(chat_id),
            document=FSInputFile(path),
            caption=caption,
        )

    if kind == "video":
        kwargs: dict[str, Any] = {
            "chat_id": int(chat_id),
            "video": FSInputFile(path),
            "caption": caption,
            "supports_streaming": True,
        }
        duration = result.get("duration")
        width = result.get("width")
        height = result.get("height")
        if isinstance(duration, (int, float)) and duration > 0:
            kwargs["duration"] = int(duration)
        if isinstance(width, int) and width > 0:
            kwargs["width"] = width
        if isinstance(height, int) and height > 0:
            kwargs["height"] = height
        try:
            return await call_with_retry(bot.send_video, **kwargs)
        except TelegramBadRequest as exc:
            if looks_like_too_big(exc):
                raise
            logger.warning("send_video не удался (%s), отправляю документом", exc)
            return await call_with_retry(
                bot.send_document,
                chat_id=int(chat_id),
                document=FSInputFile(path),
                caption=caption,
            )

    if kind == "audio":
        kwargs = {
            "chat_id": int(chat_id),
            "audio": FSInputFile(path),
            "caption": caption,
        }
        title = str(result.get("title") or "").strip()
        performer = str(result.get("performer") or "").strip()
        if title:
            kwargs["title"] = title[:64]
        if performer:
            kwargs["performer"] = performer[:64]
        duration = result.get("duration")
        if isinstance(duration, (int, float)) and duration > 0:
            kwargs["duration"] = int(duration)
        try:
            return await call_with_retry(bot.send_audio, **kwargs)
        except TelegramBadRequest as exc:
            if looks_like_too_big(exc):
                raise
            logger.warning("send_audio не удался (%s), отправляю документом", exc)
            return await call_with_retry(
                bot.send_document,
                chat_id=int(chat_id),
                document=FSInputFile(path),
                caption=caption,
            )

    if kind == "animation":
        try:
            return await call_with_retry(
                bot.send_animation,
                chat_id=int(chat_id),
                animation=FSInputFile(path),
                caption=caption,
            )
        except TelegramBadRequest as exc:
            if looks_like_too_big(exc):
                raise
            logger.warning("send_animation не удался (%s), отправляю документом", exc)
            return await call_with_retry(
                bot.send_document,
                chat_id=int(chat_id),
                document=FSInputFile(path),
                caption=caption,
            )

    return await call_with_retry(
        bot.send_document,
        chat_id=int(chat_id),
        document=FSInputFile(path),
        caption=caption,
    )


# ============================================================================
#                       ФОНОВАЯ РАССЫЛКА
# ============================================================================

def spawn_background(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    BACKGROUND_TASKS.add(task)
    task.add_done_callback(BACKGROUND_TASKS.discard)
    return task


async def update_status_message(bot: Bot, chat_id: int, message_id: int, text: str, reply_markup=None) -> None:
    try:
        await bot.edit_message_text(
            chat_id=int(chat_id),
            message_id=int(message_id),
            text=text,
            reply_markup=reply_markup,
            link_preview_options=NO_PREVIEW,
        )
    except TelegramAPIError:
        pass


async def run_broadcast(
    bot: Bot,
    admin_chat_id: int,
    from_chat_id: int,
    message_id: int,
    audience: str,
    status_message_id: int,
) -> None:
    global BROADCAST_IN_PROGRESS
    try:
        user_ids = await get_broadcast_user_ids(audience)
        total = len(user_ids)
        delivered = 0
        failed = 0
        audience_label = "всем пользователям" if audience == "all" else "пользователям без VIP"
        await update_status_message(
            bot, admin_chat_id, status_message_id,
            f"⏳ Рассылка запущена ({audience_label}).\nПолучателей: <b>{total}</b>",
        )
        for index, user_id in enumerate(user_ids, start=1):
            try:
                await bot.copy_message(
                    chat_id=user_id,
                    from_chat_id=from_chat_id,
                    message_id=message_id,
                )
                delivered += 1
            except TelegramRetryAfter as exc:
                await asyncio.sleep(float(getattr(exc, "retry_after", 3) or 3) + 1)
                try:
                    await bot.copy_message(
                        chat_id=user_id,
                        from_chat_id=from_chat_id,
                        message_id=message_id,
                    )
                    delivered += 1
                except TelegramAPIError:
                    failed += 1
            except TelegramAPIError:
                failed += 1
            except Exception as exc:
                logger.warning("Ошибка рассылки для %s: %s", user_id, exc)
                failed += 1

            if index % 25 == 0 and index < total:
                await update_status_message(
                    bot, admin_chat_id, status_message_id,
                    f"⏳ Рассылка идёт…\nОбработано: <b>{index}/{total}</b>\n"
                    f"✅ Доставлено: <b>{delivered}</b>\n❌ Ошибок: <b>{failed}</b>",
                )
            await asyncio.sleep(0.05)

        await update_status_message(
            bot, admin_chat_id, status_message_id,
            "✅ <b>Рассылка завершена</b>\n\n"
            f"👥 Аудитория: {audience_label}\n"
            f"📋 Всего получателей: <b>{total}</b>\n"
            f"📬 Доставлено: <b>{delivered}</b>\n"
            f"❌ Не доставлено: <b>{failed}</b>",
        )
    except Exception as exc:
        logger.exception("Ошибка рассылки: %s", exc)
        await update_status_message(
            bot, admin_chat_id, status_message_id,
            "❌ Произошла ошибка во время рассылки. Подробности в логах.",
        )
    finally:
        BROADCAST_IN_PROGRESS = False


# ============================================================================
#                              РОУТЕРЫ
# ============================================================================

admin_router = Router(name="admin")
user_router = Router(name="user")

admin_router.message.filter(IsAdmin())
admin_router.callback_query.filter(IsAdmin())


# ============================================================================
#                       ПОЛЬЗОВАТЕЛЬСКИЕ ОБРАБОТЧИКИ
# ============================================================================

@user_router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    if not message.from_user:
        return
    await state.clear()
    name = html.escape(message.from_user.first_name or "друг")
    text = (
        f"👋 Привет, <b>{name}</b>!\n\n"
        "Я умею скачивать видео, фото и аудио в высоком качестве с YouTube, TikTok, "
        "Pinterest, Instagram, VK, X (Twitter) и других популярных площадок.\n\n"
        "📎 Просто отправьте мне ссылку — я предложу выбрать формат.\n\n"
        f"🆓 Бесплатно: до <b>{FREE_DAILY_LIMIT}</b> скачиваний в сутки (видео до 720p и MP3).\n"
        "💎 С VIP: безлимит, качество 1080p+, без обязательных подписок и рекламы."
    )
    await message.answer(text, reply_markup=main_menu_kb(message.from_user.id))


@user_router.message(Command("help"))
@user_router.message(F.text == BTN_HELP)
async def cmd_help(message: Message, state: FSMContext) -> None:
    if not message.from_user:
        return
    await state.clear()
    await message.answer(help_text(), reply_markup=main_menu_kb(message.from_user.id))


@user_router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    if not message.from_user:
        return
    await state.clear()
    await message.answer("❌ Действие отменено.", reply_markup=main_menu_kb(message.from_user.id))


@user_router.message(Command("vip"))
@user_router.message(F.text == BTN_VIP)
async def cmd_vip(message: Message, state: FSMContext) -> None:
    if not message.from_user:
        return
    await state.clear()
    user = await get_user(message.from_user.id)
    if not user:
        await message.answer("Профиль не найден. Нажмите /start.")
        return
    await message.answer(vip_text(user), reply_markup=vip_kb())


@user_router.message(Command("profile"))
@user_router.message(F.text == BTN_PROFILE)
async def cmd_profile(message: Message, state: FSMContext) -> None:
    if not message.from_user:
        return
    await state.clear()
    user = await get_user(message.from_user.id)
    if not user:
        await message.answer("Профиль не найден. Нажмите /start.")
        return
    kb = None
    if not has_vip(user):
        builder = InlineKeyboardBuilder()
        builder.button(text="💎 Оформить VIP", callback_data="vip:open")
        kb = builder.as_markup()
    await message.answer(profile_text(user), reply_markup=kb)


@user_router.message(F.text == BTN_MYID)
async def cmd_my_id(message: Message, state: FSMContext) -> None:
    if not message.from_user:
        return
    await state.clear()
    uid = message.from_user.id
    await message.answer(
        f"🆔 Ваш Telegram ID: <code>{uid}</code>\n\n"
        "Нажмите на число, чтобы скопировать его.",
        reply_markup=main_menu_kb(uid),
    )


@user_router.message(Command("admin"))
@user_router.message(F.text == BTN_ADMIN)
async def cmd_admin(message: Message, state: FSMContext) -> None:
    if not message.from_user:
        return
    await state.clear()
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ Доступ запрещён. Админ-панель доступна только администраторам.")
        return
    await message.answer(ADMIN_PANEL_TEXT, reply_markup=admin_panel_kb())


# ---------------------------- ОПЛАТА TELEGRAM STARS ----------------------------

@user_router.pre_checkout_query()
async def on_pre_checkout(query: PreCheckoutQuery) -> None:
    payload = query.invoice_payload or ""
    valid = (
        payload.startswith("vip:")
        and query.currency == "XTR"
        and query.total_amount == VIP_PRICE_STARS
    )
    if not valid:
        await query.answer(
            ok=False,
            error_message="Счёт устарел или повреждён. Создайте новый счёт в разделе VIP.",
        )
        return
    await query.answer(ok=True)


@user_router.message(F.successful_payment)
async def on_successful_payment(message: Message, bot: Bot) -> None:
    if not message.from_user:
        return
    payment = message.successful_payment
    if payment is None:
        return
    payload = payment.invoice_payload or ""
    parts = payload.split(":")
    if len(parts) < 2 or parts[0] != "vip":
        logger.warning("Неизвестный payload успешной оплаты: %s", payload)
        return
    if payment.currency != "XTR" or payment.total_amount < VIP_PRICE_STARS:
        logger.warning(
            "Неожиданные параметры оплаты: currency=%s amount=%s",
            payment.currency,
            payment.total_amount,
        )
        return
    try:
        target_id = int(parts[1])
    except ValueError:
        target_id = message.from_user.id
    if not await get_user(target_id):
        target_id = message.from_user.id
    new_until = await extend_vip(target_id, VIP_DAYS)
    await log_payment(
        target_id,
        payment.total_amount,
        payment.currency,
        VIP_DAYS,
        payment.telegram_payment_charge_id or "",
    )
    await message.answer(
        "✅ <b>Оплата получена!</b>\n\n"
        f"💎 VIP-подписка активна до <b>{fmt_dt(new_until)}</b>.\n"
        "Спасибо за поддержку! 🎉\n\n"
        "Отправьте ссылку на медиа — теперь доступны безлимит и максимальное качество 1080p+.",
        reply_markup=main_menu_kb(message.from_user.id),
    )
    for admin_id in ADMIN_IDS:
        if int(admin_id) == int(message.from_user.id):
            continue
        await notify_user(
            bot,
            admin_id,
            "💰 <b>Новая оплата!</b>\n\n"
            f"👤 Пользователь: <code>{target_id}</code>\n"
            f"⭐️ Сумма: <b>{payment.total_amount} ⭐️</b>\n"
            f"💎 VIP до: <b>{fmt_dt(new_until)}</b>",
        )


# ---------------------------- ССЫЛКИ И СКАЧИВАНИЕ ----------------------------

async def process_link(message: Message, state: FSMContext, bot: Bot, url: str, platform: str) -> None:
    if not message.from_user:
        return
    user_id = message.from_user.id
    user = await get_user(user_id)
    if not user:
        await message.answer("Профиль не найден. Нажмите /start.")
        return

    vip = has_vip(user)
    if not vip:
        used, _ = free_limit_state(user)
        if used >= FREE_DAILY_LIMIT:
            await message.answer(limit_exhausted_text(user), reply_markup=limit_kb())
            return
        channels = await get_channels()
        if channels:
            missing = await get_missing_channels(bot, user_id, channels)
            if missing:
                await state.set_state(DownloadStates.waiting_subscription)
                await state.update_data(url=url, platform=platform)
                await message.answer(subscription_text(missing), reply_markup=subscription_kb(missing))
                return

    await state.set_state(DownloadStates.choose_format)
    await state.update_data(url=url, platform=platform)
    await message.answer(
        format_text(platform, user),
        reply_markup=format_kb(platform, vip),
        link_preview_options=NO_PREVIEW,
    )


@user_router.message(F.text.regexp(URL_RE, mode="search"))
async def on_link_message(message: Message, state: FSMContext, bot: Bot) -> None:
    if not message.from_user or not message.text:
        return
    url = extract_url(message.text)
    if not url:
        return
    platform = detect_platform(url)
    await process_link(message, state, bot, url, platform)


@user_router.callback_query(F.data == "sub:check")
async def cb_subscription_check(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    user_id = callback.from_user.id
    data = await state.get_data()
    url = data.get("url")
    platform = data.get("platform")
    if not url or not platform:
        await answer_callback(callback, "⌛ Ссылка устарела. Отправьте её заново.", show_alert=True)
        return

    user = await get_user(user_id)
    if not user:
        await answer_callback(callback, "Профиль не найден. Нажмите /start.", show_alert=True)
        return

    if not has_vip(user):
        channels = await get_channels()
        if channels:
            missing = await get_missing_channels(bot, user_id, channels)
            if missing:
                await state.set_state(DownloadStates.waiting_subscription)
                await edit_callback_message(callback, subscription_text(missing), subscription_kb(missing))
                await answer_callback(callback, "Вы ещё не подписались на все каналы!", show_alert=True)
                return
        used, _ = free_limit_state(user)
        if used >= FREE_DAILY_LIMIT:
            await state.clear()
            await edit_callback_message(callback, limit_exhausted_text(user), limit_kb())
            await answer_callback(callback, "❌ Лимит бесплатных скачиваний исчерпан.", show_alert=True)
            return

    await state.set_state(DownloadStates.choose_format)
    await state.update_data(url=url, platform=platform)
    await edit_callback_message(
        callback,
        format_text(platform, user),
        format_kb(platform, has_vip(user)),
    )
    await answer_callback(callback, "✅ Подписка подтверждена!")


@user_router.callback_query(F.data == "dl:menu")
async def cb_download_menu(callback: CallbackQuery, state: FSMContext) -> None:
    user_id = callback.from_user.id
    data = await state.get_data()
    url = data.get("url")
    platform = data.get("platform")
    if not url or not platform:
        await answer_callback(callback, "⌛ Ссылка устарела. Отправьте её заново.", show_alert=True)
        return
    user = await get_user(user_id)
    if not user:
        await answer_callback(callback, "Профиль не найден. Нажмите /start.", show_alert=True)
        return
    await answer_callback(callback)
    await state.set_state(DownloadStates.choose_format)
    await edit_callback_message(
        callback,
        format_text(platform, user),
        format_kb(platform, has_vip(user)),
    )


@user_router.callback_query(F.data.startswith("fmt:"))
async def cb_format_chosen(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    user_id = callback.from_user.id
    fmt = (callback.data or "").split(":", 1)[1] if callback.data else ""
    if fmt not in ("video_max", "video_720", "audio", "pinterest_original"):
        await answer_callback(callback, "Неизвестный формат.", show_alert=True)
        return
    if user_id in ACTIVE_DOWNLOADS:
        await answer_callback(callback, "⏳ Подождите, предыдущее скачивание ещё не завершено.", show_alert=True)
        return

    data = await state.get_data()
    url = data.get("url")
    platform = data.get("platform")
    if not platform and url:
        platform = detect_platform(str(url))
    if not url or not platform:
        await answer_callback(callback, "⌛ Ссылка устарела. Отправьте её заново.", show_alert=True)
        await edit_callback_message(callback, "⌛ Ссылка устарела. Отправьте ссылку заново.")
        return

    user = await get_user(user_id)
    if not user:
        await answer_callback(callback, "Профиль не найден. Нажмите /start.", show_alert=True)
        return

    vip = has_vip(user)
    if platform == "Pinterest" and fmt != "pinterest_original":
        await answer_callback(callback, "Для Pinterest доступно только оригинальное качество.", show_alert=True)
        return
    if platform != "Pinterest" and fmt == "pinterest_original":
        await answer_callback(callback, "Этот формат доступен только для Pinterest.", show_alert=True)
        return
    if fmt == "video_max" and not vip:
        await answer_callback(callback, "💎 Максимальное качество доступно только VIP-пользователям.", show_alert=True)
        return

    if not vip:
        channels = await get_channels()
        if channels:
            missing = await get_missing_channels(bot, user_id, channels)
            if missing:
                await state.set_state(DownloadStates.waiting_subscription)
                await state.update_data(url=url, platform=platform)
                await answer_callback(callback, "🔒 Сначала подпишитесь на каналы.", show_alert=True)
                await edit_callback_message(callback, subscription_text(missing), subscription_kb(missing))
                return
        used, _ = free_limit_state(user)
        if used >= FREE_DAILY_LIMIT:
            await state.clear()
            await answer_callback(callback, "❌ Лимит бесплатных скачиваний исчерпан.", show_alert=True)
            await edit_callback_message(callback, limit_exhausted_text(user), limit_kb())
            return

    await answer_callback(callback)
    ACTIVE_DOWNLOADS.add(user_id)
    status_msg = callback.message if isinstance(callback.message, Message) else None
    if status_msg is not None:
        try:
            await status_msg.edit_text(
                f"⏳ Скачиваю: <b>{html.escape(format_label(fmt))}</b>\n"
                f"Платформа: <b>{html.escape(str(platform))}</b>\n\n"
                "Пожалуйста, подождите…",
                link_preview_options=NO_PREVIEW,
            )
        except TelegramBadRequest:
            pass

    tmp_dir = tempfile.mkdtemp(prefix="tg_media_")
    try:
        try:
            if platform == "Pinterest" and fmt == "pinterest_original":
                result = await download_pinterest(str(url), tmp_dir)
            else:
                result = await download_with_ytdlp(str(url), fmt, tmp_dir)
        except Exception as exc:
            logger.exception("Ошибка скачивания %s (%s, %s)", url, platform, fmt)
            text = (
                "❌ <b>Не удалось скачать медиа</b>\n\n"
                f"{friendly_download_error(exc)}\n\n"
                "Попробуйте другую ссылку или выберите другой формат."
            )
            kb = retry_kb(fmt)
            if status_msg is not None:
                try:
                    await status_msg.edit_text(text, reply_markup=kb, link_preview_options=NO_PREVIEW)
                except TelegramBadRequest:
                    await safe_send_message(bot, user_id, text, kb)
            else:
                await safe_send_message(bot, user_id, text, kb)
            return

        path = result["path"]
        size = os.path.getsize(path)

        if size > max_file_size_bytes():
            text = (
                "⚠️ <b>Файл получился слишком большим</b>\n\n"
                f"Размер: <b>{size / (1024 * 1024):.1f} МБ</b>. Telegram Bot API разрешает "
                f"отправлять файлы не больше <b>{max_file_size_mb()} МБ</b>.\n\n"
                "Выберите качество пониже или только аудио:"
            )
            kb = too_big_kb(vip, fmt, platform)
            if status_msg is not None:
                try:
                    await status_msg.edit_text(text, reply_markup=kb, link_preview_options=NO_PREVIEW)
                except TelegramBadRequest:
                    await safe_send_message(bot, user_id, text, kb)
            else:
                await safe_send_message(bot, user_id, text, kb)
            return

        caption = f"Скачано с помощью @{BOT_USERNAME}"
        try:
            await send_downloaded_media(bot, user_id, result, caption)
        except TelegramBadRequest as exc:
            logger.warning("Не удалось отправить медиа пользователю %s: %s", user_id, exc)
            if looks_like_too_big(exc):
                text = (
                    "⚠️ <b>Файл слишком большой для отправки через Telegram</b>\n\n"
                    f"Telegram Bot API разрешает отправлять файлы не больше "
                    f"<b>{max_file_size_mb()} МБ</b>.\n\n"
                    "Выберите качество пониже или только аудио:"
                )
                kb = too_big_kb(vip, fmt, platform)
            else:
                text = "❌ Не удалось отправить файл в Telegram. Попробуйте ещё раз."
                kb = retry_kb(fmt)
            if status_msg is not None:
                try:
                    await status_msg.edit_text(text, reply_markup=kb, link_preview_options=NO_PREVIEW)
                except TelegramBadRequest:
                    await safe_send_message(bot, user_id, text, kb)
            else:
                await safe_send_message(bot, user_id, text, kb)
            return
        except TelegramForbiddenError:
            logger.info("Пользователь %s заблокировал бота", user_id)
            return

        await register_download(user_id, str(platform), fmt)
        if status_msg is not None:
            try:
                await status_msg.delete()
            except TelegramAPIError:
                pass
    except TelegramRetryAfter as exc:
        logger.warning("TelegramRetryAfter при скачивании у %s: %s", user_id, exc)
        text = "⚠️ Telegram временно ограничил отправку. Попробуйте ещё раз через несколько секунд."
        kb = retry_kb(fmt)
        if status_msg is not None:
            try:
                await status_msg.edit_text(text, reply_markup=kb, link_preview_options=NO_PREVIEW)
            except TelegramAPIError:
                await safe_send_message(bot, user_id, text, kb)
        else:
            await safe_send_message(bot, user_id, text, kb)
    except Exception as exc:
        logger.exception("Непредвиденная ошибка при скачивании у %s: %s", user_id, exc)
        text = "❌ Произошла непредвиденная ошибка. Попробуйте ещё раз позже."
        kb = retry_kb(fmt)
        if status_msg is not None:
            try:
                await status_msg.edit_text(text, reply_markup=kb, link_preview_options=NO_PREVIEW)
            except TelegramAPIError:
                await safe_send_message(bot, user_id, text, kb)
        else:
            await safe_send_message(bot, user_id, text, kb)
    finally:
        ACTIVE_DOWNLOADS.discard(user_id)
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------- VIP-РАЗДЕЛ (КНОПКИ) ----------------------------

@user_router.callback_query(F.data == "vip:open")
async def cb_vip_open(callback: CallbackQuery) -> None:
    user = await get_user(callback.from_user.id)
    if not user:
        await answer_callback(callback, "Профиль не найден. Нажмите /start.", show_alert=True)
        return
    await answer_callback(callback)
    await edit_callback_message(callback, vip_text(user), vip_kb())


@user_router.callback_query(F.data == "vip:stars")
async def cb_vip_stars(callback: CallbackQuery, bot: Bot) -> None:
    user_id = callback.from_user.id
    await answer_callback(callback)
    payload = f"vip:{user_id}:{uuid.uuid4().hex[:12]}"
    try:
        await bot.send_invoice(
            chat_id=user_id,
            title=f"VIP-подписка на {VIP_DAYS} дней",
            description=(
                "Безлимитные скачивания, видео в максимальном качестве 1080p/2K/4K, "
                f"отключение обязательных подписок и рекламы. Срок действия: {VIP_DAYS} дней."
            ),
            payload=payload,
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=f"VIP на {VIP_DAYS} дней", amount=VIP_PRICE_STARS)],
        )
    except TelegramAPIError as exc:
        logger.exception("Не удалось выставить счёт пользователю %s: %s", user_id, exc)
        await safe_send_message(bot, user_id, "❌ Не удалось создать счёт на оплату. Попробуйте позже.")


@user_router.callback_query(F.data == "vip:manager")
async def cb_vip_manager(callback: CallbackQuery) -> None:
    await answer_callback(callback)
    user_id = callback.from_user.id
    manager = MANAGER_USERNAME.lstrip("@").strip()
    lines = ["💵 <b>Покупка VIP за рубли / крипту</b>", ""]
    if manager:
        lines.append(f"Напишите менеджеру: <b>@{html.escape(manager)}</b>")
    else:
        lines.append("Свяжитесь с менеджером для оформления VIP.")
    lines += [
        "",
        "Отправьте ему ваш Telegram ID (нажмите на число, чтобы скопировать):",
        f"<code>{user_id}</code>",
        "",
        f"💰 Стоимость VIP на {VIP_DAYS} дней — {VIP_PRICE_STARS} ⭐️ "
        "(эквивалент в рублях или крипте уточняйте у менеджера).",
    ]
    kb = InlineKeyboardBuilder()
    if manager:
        kb.button(text="💬 Написать менеджеру", url=f"https://t.me/{manager}")
    kb.button(text="⬅️ Назад", callback_data="vip:open")
    kb.adjust(1)
    await edit_callback_message(callback, "\n".join(lines), kb.as_markup())


# ---------------------------- ЗАГЛУШКИ / ОШИБКИ ВВОДА ----------------------------

@user_router.message(F.text.startswith("/"))
async def unknown_command(message: Message) -> None:
    await message.answer(
        "❓ Неизвестная команда.\n"
        "Доступные команды: /start, /help, /vip, /profile, /cancel."
    )


@user_router.message(F.text)
async def text_fallback(message: Message) -> None:
    if not message.from_user:
        return
    await message.answer(
        "📎 Отправьте ссылку на видео, фото или аудио (начиная с <code>https://</code>), "
        "и я предложу выбрать формат.\n\n"
        "Например:\n"
        "<code>https://youtu.be/...</code>\n"
        "<code>https://vm.tiktok.com/...</code>\n"
        "<code>https://pin.it/...</code>",
        reply_markup=main_menu_kb(message.from_user.id),
    )


@user_router.message()
async def other_fallback(message: Message) -> None:
    await message.answer("📎 Я работаю со ссылками. Отправьте ссылку на медиа текстовым сообщением.")


# ============================================================================
#                           АДМИН-ПАНЕЛЬ
# ============================================================================

@admin_router.callback_query(F.data == "adm:panel")
async def adm_panel(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_callback(callback)
    await state.clear()
    await edit_callback_message(callback, ADMIN_PANEL_TEXT, admin_panel_kb())


@admin_router.callback_query(F.data == "adm:close")
async def adm_close(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_callback(callback)
    await state.clear()
    msg = callback.message
    if isinstance(msg, Message):
        try:
            await msg.delete()
        except TelegramAPIError:
            pass


@admin_router.callback_query(F.data == "adm:cancel")
async def adm_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_callback(callback, "Отменено")
    await state.clear()
    await edit_callback_message(callback, "❌ Действие отменено.", back_to_panel_kb())


@admin_router.callback_query(F.data == "adm:stats")
async def adm_stats(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_callback(callback)
    await state.clear()
    stats = await get_stats()
    text = (
        "📊 <b>Статистика</b>\n\n"
        f"👥 Всего пользователей: <b>{stats['total_users']}</b>\n"
        f"💎 Активных VIP: <b>{stats['active_vip']}</b>\n"
        f"⛔ Заблокировано: <b>{stats['banned']}</b>\n"
        f"📥 Скачиваний за сегодня: <b>{stats['downloads_today']}</b>\n"
        f"📈 Скачиваний за всё время: <b>{stats['downloads_total']}</b>"
    )
    await edit_callback_message(callback, text, back_to_panel_kb())


@admin_router.callback_query(F.data == "adm:give_vip")
async def adm_give_vip_start(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_callback(callback)
    await state.clear()
    await state.set_state(AdminStates.give_vip_id)
    await edit_callback_message(
        callback,
        "🎁 <b>Выдать VIP</b>\n\nОтправьте Telegram ID пользователя (число):",
        cancel_kb(),
    )


@admin_router.callback_query(F.data == "adm:take_vip")
async def adm_take_vip_start(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_callback(callback)
    await state.clear()
    await state.set_state(AdminStates.take_vip_id)
    await edit_callback_message(
        callback,
        "🚫 <b>Забрать VIP</b>\n\nОтправьте Telegram ID пользователя (число):",
        cancel_kb(),
    )


@admin_router.callback_query(F.data == "adm:ban")
async def adm_ban_start(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_callback(callback)
    await state.clear()
    await state.set_state(AdminStates.ban_id)
    await edit_callback_message(
        callback,
        "⛔ <b>Забанить пользователя</b>\n\nОтправьте Telegram ID пользователя (число):",
        cancel_kb(),
    )


@admin_router.callback_query(F.data == "adm:unban")
async def adm_unban_start(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_callback(callback)
    await state.clear()
    await state.set_state(AdminStates.unban_id)
    await edit_callback_message(
        callback,
        "✅ <b>Разбанить пользователя</b>\n\nОтправьте Telegram ID пользователя (число):",
        cancel_kb(),
    )


@admin_router.message(AdminStates.give_vip_id, F.text, ~F.text.startswith("/"), ~F.text.in_(ALL_MENU_TEXTS))
async def adm_give_vip_id(message: Message, state: FSMContext) -> None:
    target_id = parse_telegram_id(message.text)
    if target_id is None:
        await message.answer(
            "❌ Некорректный ID. Отправьте числовой Telegram ID, например <code>123456789</code>:",
            reply_markup=cancel_kb(),
        )
        return
    target = await get_user(target_id)
    if not target:
        await message.answer(
            "❌ Пользователь с таким ID не найден в базе (он ещё не запускал бота).\n"
            "Отправьте другой ID или /cancel:",
            reply_markup=cancel_kb(),
        )
        return
    await state.update_data(target_id=target_id)
    await state.set_state(AdminStates.give_vip_days)
    name = html.escape(str(target.get("first_name") or "без имени"))
    username_text = f" (@{html.escape(str(target['username']))})" if target.get("username") else ""
    await message.answer(
        f"👤 Пользователь: <b>{name}</b>{username_text}\n"
        f"🆔 ID: <code>{target_id}</code>\n\n"
        "Введите количество дней VIP (целое число, например: <code>7</code>, <code>30</code>, <code>90</code>):",
        reply_markup=cancel_kb(),
    )


@admin_router.message(AdminStates.give_vip_days, F.text, ~F.text.startswith("/"), ~F.text.in_(ALL_MENU_TEXTS))
async def adm_give_vip_days(message: Message, state: FSMContext, bot: Bot) -> None:
    raw = (message.text or "").strip()
    if not re.fullmatch(r"\d{1,5}", raw):
        await message.answer(
            "❌ Введите целое число дней (например, <code>7</code>, <code>30</code>, <code>90</code>):",
            reply_markup=cancel_kb(),
        )
        return
    days = int(raw)
    if days < 1 or days > 3650:
        await message.answer(
            "❌ Количество дней должно быть от 1 до 3650. Попробуйте снова:",
            reply_markup=cancel_kb(),
        )
        return
    data = await state.get_data()
    target_id = to_int(data.get("target_id"))
    target = await get_user(target_id) if target_id else None
    if not target:
        await state.clear()
        await message.answer("❌ Пользователь не найден. Действие отменено.", reply_markup=back_to_panel_kb())
        return

    new_until = await extend_vip(target_id, days)
    await state.clear()
    await message.answer(
        f"✅ Пользователю <code>{target_id}</code> выдан VIP на <b>{days}</b> дн.\n"
        f"💎 VIP активен до: <b>{fmt_dt(new_until)}</b>",
        reply_markup=back_to_panel_kb(),
    )
    notified = await notify_user(
        bot,
        target_id,
        f"🎉 Вам выдана <b>VIP-подписка</b> на <b>{days}</b> дн.!\n"
        f"💎 VIP активен до: <b>{fmt_dt(new_until)}</b>\n\n"
        "Теперь доступны безлимит, максимальное качество 1080p+ и скачивание без обязательных подписок.",
    )
    if not notified:
        await message.answer("ℹ️ Не удалось отправить уведомление пользователю (возможно, он заблокировал бота).")


@admin_router.message(AdminStates.take_vip_id, F.text, ~F.text.startswith("/"), ~F.text.in_(ALL_MENU_TEXTS))
async def adm_take_vip_id(message: Message, state: FSMContext, bot: Bot) -> None:
    target_id = parse_telegram_id(message.text)
    if target_id is None:
        await message.answer(
            "❌ Некорректный ID. Отправьте числовой Telegram ID, например <code>123456789</code>:",
            reply_markup=cancel_kb(),
        )
        return
    if target_id in ADMIN_IDS:
        await message.answer(
            "ℹ️ У администратора нельзя забрать доступ — он и так без ограничений. Отправьте другой ID или /cancel:",
            reply_markup=cancel_kb(),
        )
        return
    target = await get_user(target_id)
    if not target:
        await message.answer(
            "❌ Пользователь с таким ID не найден в базе. Отправьте другой ID или /cancel:",
            reply_markup=cancel_kb(),
        )
        return
    await set_vip_until(target_id, 0)
    await state.clear()
    await message.answer(
        f"✅ VIP-подписка пользователя <code>{target_id}</code> снята.",
        reply_markup=back_to_panel_kb(),
    )
    await notify_user(bot, target_id, "ℹ️ Ваша VIP-подписка была отозвана администратором.")


@admin_router.message(AdminStates.ban_id, F.text, ~F.text.startswith("/"), ~F.text.in_(ALL_MENU_TEXTS))
async def adm_ban_id(message: Message, state: FSMContext, bot: Bot) -> None:
    target_id = parse_telegram_id(message.text)
    if target_id is None:
        await message.answer(
            "❌ Некорректный ID. Отправьте числовой Telegram ID, например <code>123456789</code>:",
            reply_markup=cancel_kb(),
        )
        return
    if target_id in ADMIN_IDS:
        await message.answer(
            "❌ Администратора нельзя забанить. Отправьте другой ID или /cancel:",
            reply_markup=cancel_kb(),
        )
        return
    target = await get_user(target_id)
    if not target:
        await message.answer(
            "❌ Пользователь с таким ID не найден в базе. Отправьте другой ID или /cancel:",
            reply_markup=cancel_kb(),
        )
        return
    await set_banned(target_id, True)
    await state.clear()
    await message.answer(
        f"⛔ Пользователь <code>{target_id}</code> забанен.",
        reply_markup=back_to_panel_kb(),
    )
    await notify_user(bot, target_id, "🚫 Вы были заблокированы в боте администратором.")


@admin_router.message(AdminStates.unban_id, F.text, ~F.text.startswith("/"), ~F.text.in_(ALL_MENU_TEXTS))
async def adm_unban_id(message: Message, state: FSMContext, bot: Bot) -> None:
    target_id = parse_telegram_id(message.text)
    if target_id is None:
        await message.answer(
            "❌ Некорректный ID. Отправьте числовой Telegram ID, например <code>123456789</code>:",
            reply_markup=cancel_kb(),
        )
        return
    if target_id in ADMIN_IDS:
        await message.answer(
            "ℹ️ Администратор не может быть забанен. Отправьте другой ID или /cancel:",
            reply_markup=cancel_kb(),
        )
        return
    target = await get_user(target_id)
    if not target:
        await message.answer(
            "❌ Пользователь с таким ID не найден в базе. Отправьте другой ID или /cancel:",
            reply_markup=cancel_kb(),
        )
        return
    await set_banned(target_id, False)
    await state.clear()
    await message.answer(
        f"✅ Пользователь <code>{target_id}</code> разбанен.",
        reply_markup=back_to_panel_kb(),
    )
    await notify_user(bot, target_id, "✅ Доступ к боту восстановлен. Вы снова можете пользоваться ботом.")


# ---------------------------- ОБЯЗАТЕЛЬНЫЕ ПОДПИСКИ ----------------------------

@admin_router.callback_query(F.data == "adm:channels")
async def adm_channels(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_callback(callback)
    await state.clear()
    text, kb = await channels_view()
    await edit_callback_message(callback, text, kb)


@admin_router.callback_query(F.data == "adm:chadd")
async def adm_chadd(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_callback(callback)
    await state.clear()
    await state.set_state(AdminStates.channel_id)
    await edit_callback_message(
        callback,
        "➕ <b>Добавить канал</b>\n\n"
        "Отправьте ID канала (например, <code>-1001234567890</code>) или <code>@username</code> канала:",
        cancel_kb(),
    )


@admin_router.message(AdminStates.channel_id, F.text, ~F.text.startswith("/"), ~F.text.in_(ALL_MENU_TEXTS))
async def adm_channel_id(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if re.fullmatch(r"-?\d{5,20}", raw):
        channel_id = raw
    elif re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", raw):
        channel_id = raw if raw.startswith("@") else "@" + raw
    else:
        await message.answer(
            "❌ Некорректный ID канала. Отправьте числовой ID (например, <code>-1001234567890</code>) "
            "или <code>@username</code>:",
            reply_markup=cancel_kb(),
        )
        return
    await state.update_data(channel_id=channel_id)
    await state.set_state(AdminStates.channel_link)
    await message.answer(
        f"📢 ID канала: <code>{html.escape(channel_id)}</code>\n\n"
        "Теперь отправьте пригласительную ссылку на канал "
        "(например, <code>https://t.me/+abcdef</code> или <code>https://t.me/mychannel</code>):",
        reply_markup=cancel_kb(),
    )


@admin_router.message(AdminStates.channel_link, F.text, ~F.text.startswith("/"), ~F.text.in_(ALL_MENU_TEXTS))
async def adm_channel_link(message: Message, state: FSMContext, bot: Bot) -> None:
    raw = (message.text or "").strip()
    if raw.lower().startswith(("t.me/", "telegram.me/", "telegram.dog/")):
        raw = "https://" + raw
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if parsed.scheme not in ("http", "https") or host not in ("t.me", "telegram.me", "telegram.dog"):
        await message.answer(
            "❌ Некорректная ссылка. Отправьте пригласительную ссылку вида <code>https://t.me/...</code>:",
            reply_markup=cancel_kb(),
        )
        return
    invite_link = raw
    data = await state.get_data()
    channel_id = str(data.get("channel_id") or "").strip()
    if not channel_id:
        await state.clear()
        await message.answer("❌ Данные потеряны. Начните добавление канала заново.", reply_markup=back_to_panel_kb())
        return

    title: Optional[str] = None
    warning = ""
    try:
        chat = await bot.get_chat(normalize_channel_ref(channel_id))
        title = chat.title or (f"@{chat.username}" if chat.username else None) or channel_id
    except TelegramAPIError as exc:
        warning = (
            "\n\n⚠️ Не удалось проверить канал через бота: "
            f"<code>{html.escape(str(exc)[:150])}</code>\n"
            "Убедитесь, что бот добавлен в канал как администратор, иначе проверка подписки "
            "для этого канала может работать некорректно."
        )

    await add_or_update_channel(channel_id, invite_link, title)
    await state.clear()
    text, kb = await channels_view()
    await message.answer(text + warning, reply_markup=kb)


@admin_router.callback_query(F.data.startswith("adm:chdel:"))
async def adm_channel_delete(callback: CallbackQuery, state: FSMContext) -> None:
    raw = (callback.data or "").split(":")[-1]
    if not raw.isdigit():
        await answer_callback(callback, "Некорректный ID канала.", show_alert=True)
        return
    await delete_channel_by_row_id(int(raw))
    await state.clear()
    await answer_callback(callback, "🗑 Канал удалён")
    text, kb = await channels_view()
    await edit_callback_message(callback, text, kb)


# ---------------------------- РАССЫЛКА ----------------------------

@admin_router.callback_query(F.data == "adm:broadcast")
async def adm_broadcast_start(callback: CallbackQuery, state: FSMContext) -> None:
    await answer_callback(callback)
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="👥 Всем пользователям (кроме забаненных)", callback_data="adm:bc:all")
    kb.button(text="🆓 Только пользователям без VIP", callback_data="adm:bc:free")
    kb.button(text="⬅️ Назад", callback_data="adm:panel")
    kb.adjust(1)
    await edit_callback_message(
        callback,
        "📨 <b>Рассылка</b>\n\nВыберите получателей:",
        kb.as_markup(),
    )


@admin_router.callback_query(F.data.in_({"adm:bc:all", "adm:bc:free"}))
async def adm_broadcast_audience(callback: CallbackQuery, state: FSMContext) -> None:
    if BROADCAST_IN_PROGRESS:
        await answer_callback(callback, "⚠️ Рассылка уже выполняется. Дождитесь её завершения.", show_alert=True)
        return
    audience = "all" if (callback.data or "").endswith(":all") else "free"
    await answer_callback(callback)
    await state.clear()
    await state.update_data(audience=audience)
    await state.set_state(AdminStates.broadcast_content)
    label = "всем пользователям" if audience == "all" else "пользователям без VIP"
    await edit_callback_message(
        callback,
        "📨 <b>Рассылка</b>\n\n"
        f"Аудитория: <b>{label}</b>\n\n"
        "Отправьте сообщение для рассылки: <b>текст, фото или видео</b>.\n"
        "Забаненные пользователи будут исключены автоматически.",
        cancel_kb(),
    )


async def start_broadcast_from_message(message: Message, state: FSMContext, bot: Bot) -> None:
    global BROADCAST_IN_PROGRESS
    if BROADCAST_IN_PROGRESS:
        await message.answer("⚠️ Рассылка уже выполняется. Дождитесь её завершения.")
        return
    data = await state.get_data()
    audience = str(data.get("audience") or "all")
    await state.clear()
    BROADCAST_IN_PROGRESS = True
    try:
        status_msg = await message.answer("⏳ Рассылка запущена. Подготавливаю список получателей…")
    except TelegramAPIError as exc:
        BROADCAST_IN_PROGRESS = False
        logger.warning("Не удалось отправить статус рассылки: %s", exc)
        return
    spawn_background(
        run_broadcast(
            bot=bot,
            admin_chat_id=message.chat.id,
            from_chat_id=message.chat.id,
            message_id=message.message_id,
            audience=audience,
            status_message_id=status_msg.message_id,
        )
    )


@admin_router.message(AdminStates.broadcast_content, F.content_type.in_({ContentType.PHOTO, ContentType.VIDEO}))
async def adm_broadcast_media(message: Message, state: FSMContext, bot: Bot) -> None:
    await start_broadcast_from_message(message, state, bot)


@admin_router.message(
    AdminStates.broadcast_content,
    F.content_type == ContentType.TEXT,
    F.text,
    ~F.text.startswith("/"),
    ~F.text.in_(ALL_MENU_TEXTS),
)
async def adm_broadcast_text(message: Message, state: FSMContext, bot: Bot) -> None:
    await start_broadcast_from_message(message, state, bot)


@admin_router.message(StateFilter(AdminStates), ~F.text.startswith("/"), ~F.text.in_(ALL_MENU_TEXTS))
async def adm_wrong_input(message: Message) -> None:
    await message.answer(
        "⚠️ Неподдерживаемый формат ввода. Отправьте текстовое сообщение "
        "или нажмите «Отмена» / /cancel."
    )


# ============================================================================
#                                  ЗАПУСК
# ============================================================================

async def main() -> None:
    global BOT_USERNAME

    if not BOT_TOKEN or BOT_TOKEN.startswith("PUT_") or ":" not in BOT_TOKEN:
        print("Ошибка: укажите реальный токен бота в переменной BOT_TOKEN в начале файла bot.py")
        return

    try:
        ADMIN_IDS[:] = [int(item) for item in ADMIN_IDS]
    except (TypeError, ValueError):
        print("Ошибка: ADMIN_IDS должен быть списком числовых Telegram ID")
        return

    if shutil.which("ffmpeg") is None:
        logger.warning(
            "FFmpeg не найден в PATH: конвертация в MP3, склейка видео и remux работать не будут!"
        )

    await db_init()

    default_properties = DefaultBotProperties(parse_mode=ParseMode.HTML)
    local_api_url = str(LOCAL_API_URL or "").strip().rstrip("/")
    if local_api_url:
        api_server = TelegramAPIServer.from_base(local_api_url, is_local=True)
        session = AiohttpSession(api=api_server, timeout=LOCAL_API_TIMEOUT)
        bot = Bot(token=BOT_TOKEN, session=session, default=default_properties)
        logger.info(
            "Используется локальный Bot API сервер %s (лимит файла: %d МБ)",
            local_api_url,
            max_file_size_mb(),
        )
    else:
        session = AiohttpSession(timeout=CLOUD_API_TIMEOUT)
        bot = Bot(token=BOT_TOKEN, session=session, default=default_properties)
        logger.warning(
            "LOCAL_API_URL не задан: используется облачный Telegram Bot API, лимит файла — %d МБ. "
            "Для отправки файлов до 2 ГБ запустите локальный сервер telegram-bot-api с флагом --local "
            "и укажите LOCAL_API_URL (например, http://127.0.0.1:8081).",
            CLOUD_FILE_SIZE_LIMIT_MB,
        )
    dp = Dispatcher(storage=MemoryStorage())

    access_middleware = AccessMiddleware()
    dp.message.outer_middleware(access_middleware)
    dp.callback_query.outer_middleware(access_middleware)

    # Админский роутер подключается первым, чтобы его FSM-состояния имели приоритет
    dp.include_router(admin_router)
    dp.include_router(user_router)

    try:
        me = await bot.get_me()
        BOT_USERNAME = (me.username or BOT_USERNAME).lstrip("@")
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Запустить бота"),
                BotCommand(command="help", description="Помощь"),
                BotCommand(command="vip", description="VIP-подписка"),
                BotCommand(command="profile", description="Профиль"),
                BotCommand(command="admin", description="Админ-панель"),
            ],
            scope=BotCommandScopeDefault(),
        )
        await bot.delete_webhook(drop_pending_updates=True)
        logger.info("Бот @%s успешно запущен и начал polling", BOT_USERNAME)
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("Бот остановлен.")

