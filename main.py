import asyncio
import logging
import sqlite3
import json
import os
import ssl
import re
import sys
import time
import html
import io
import warnings
warnings.filterwarnings("ignore", message="Using async sessions support is an experimental feature")
from datetime import datetime, timedelta

from telethon import TelegramClient, functions, types
from telethon.tl.functions.users import GetFullUserRequest
import aiohttp
import certifi

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

PAID_DM_CACHE_TTL = 600

API_ID = int(os.getenv("API_ID", ""))
API_HASH = os.getenv("API_HASH", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
NOTIFY_CHAT_ID = int(os.getenv("NOTIFY_CHAT_ID", "0"))

NOTIFY_THREAD_ID = int(os.getenv("NOTIFY_THREAD_ID", "0"))

ALLOWED_CHAT_ID = NOTIFY_CHAT_ID

CREATOR = "@tonswiza"

STARS_PER_TON = 130

CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "60"))

MIN_PRICE_STARS = 0
MAX_PRICE_STARS = 0

TRACK_GIFTS = []

EXCLUDE_GIFTS = []

MAX_RARITY_PERCENT = 0

ONLY_FREE_DM = True

MAX_SELLER_LEVEL = 2

MAX_SELLER_GIFTS = 15

SESSION_NAME = os.getenv("SESSION_NAME", "gift_parser_session")
DB_PATH = os.getenv("DB_PATH", "gift_market.db")

logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s] %(levelname)s: %(message)s',
    datefmt='%H:%M:%S'
)
log = logging.getLogger("GiftParser")

ACTIVE_LISTINGS = {}

BOT_USERNAME = ""

DISABLE_SSL_VERIFY = os.getenv("DISABLE_SSL_VERIFY", "0") == "1"

def make_ssl_context():
    if DISABLE_SSL_VERIFY:
        log.warning("SSL verification отключён через DISABLE_SSL_VERIFY=1. Используй только временно.")
        return False
    return ssl.create_default_context(cafile=certifi.where())

SSL_CONTEXT = make_ssl_context()

def validate_config():
    missing = []
    if not API_ID:
        missing.append("API_ID")
    if not API_HASH:
        missing.append("API_HASH")
    if not BOT_TOKEN:
        missing.append("BOT_TOKEN")
    if not NOTIFY_CHAT_ID:
        missing.append("NOTIFY_CHAT_ID")
    if missing:
        raise RuntimeError(
            "Не хватает настроек: " + ", ".join(missing) +
            "\nСоздай .env рядом с файлом или задай переменные окружения."
        )
    if NOTIFY_THREAD_ID == 0:
        log.warning(
            "NOTIFY_THREAD_ID не задан (0) — сообщения уйдут в общий чат группы, "
            "а не в тему 'Tracker'. Смотри инструкцию в коде рядом с NOTIFY_THREAD_ID."
        )

def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS seen_listings (
            gift_unique_id TEXT PRIMARY KEY,
            gift_name TEXT,
            gift_num INTEGER,
            price_stars INTEGER,
            seller_id INTEGER,
            first_seen TEXT,
            notified INTEGER DEFAULT 0
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS base_gifts (
            gift_id INTEGER PRIMARY KEY,
            star_count INTEGER,
            total_count INTEGER,
            remaining_count INTEGER,
            title TEXT,
            last_updated TEXT
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS active_listings (
            token TEXT PRIMARY KEY,
            listing_json TEXT NOT NULL,
            message_id INTEGER,
            claimed_by INTEGER,
            claimed_by_display TEXT,
            created_at TEXT
        )
    ''')
    c.execute('''
        CREATE INDEX IF NOT EXISTS idx_seen_gift_name
        ON seen_listings(gift_name)
    ''')
    conn.commit()
    conn.close()
    log.info("БД инициализирована")

def is_listing_seen(gift_unique_id: str) -> bool:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT 1 FROM seen_listings WHERE gift_unique_id = ?", (gift_unique_id,))
    result = c.fetchone()
    conn.close()
    return result is not None

def save_listing(gift_unique_id: str, gift_name: str, gift_num: int,
                 price_stars: int, seller_id: int):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        INSERT OR IGNORE INTO seen_listings
        (gift_unique_id, gift_name, gift_num, price_stars, seller_id, first_seen, notified)
        VALUES (?, ?, ?, ?, ?, ?, 1)
    ''', (gift_unique_id, gift_name, gift_num, price_stars, seller_id,
          datetime.now().isoformat()))
    conn.commit()
    conn.close()

def save_active_listing(token: str, listing: dict, message_id: int = None):
    """Сохраняет активный лот, чтобы кнопка «Занять» работала даже после рестарта."""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        INSERT OR REPLACE INTO active_listings
        (token, listing_json, message_id, claimed_by, claimed_by_display, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', (
        token,
        json.dumps(listing, ensure_ascii=False),
        message_id,
        None,
        None,
        datetime.now().isoformat(),
    ))
    conn.commit()
    conn.close()

def update_active_claim(token: str, claimed_by=None, claimed_by_display=None):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "UPDATE active_listings SET claimed_by = ?, claimed_by_display = ? WHERE token = ?",
        (claimed_by, claimed_by_display, token),
    )
    conn.commit()
    conn.close()

def load_active_listing(token: str):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "SELECT listing_json, message_id, claimed_by, claimed_by_display FROM active_listings WHERE token = ?",
        (token,),
    )
    row = c.fetchone()
    conn.close()
    if not row:
        return None
    try:
        listing = json.loads(row[0])
    except Exception:
        return None
    return {
        "listing": listing,
        "message_id": row[1],
        "claimed_by": row[2],
        "claimed_by_display": row[3],
    }

def save_base_gift(gift_id: int, star_count: int, total_count: int,
                   remaining_count: int, title: str):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        INSERT OR REPLACE INTO base_gifts
        (gift_id, star_count, total_count, remaining_count, title, last_updated)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', (gift_id, star_count, total_count, remaining_count, title,
          datetime.now().isoformat()))
    conn.commit()
    conn.close()

def get_base_gifts():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT gift_id, star_count, total_count, remaining_count, title FROM base_gifts")
    rows = c.fetchall()
    conn.close()
    return rows

def cleanup_old_listings(days: int = 7):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    cutoff = (datetime.now() - timedelta(days=days)).isoformat()
    c.execute("DELETE FROM seen_listings WHERE first_seen < ?", (cutoff,))
    deleted = c.rowcount
    c.execute("DELETE FROM active_listings WHERE created_at < ?", (cutoff,))
    conn.commit()
    conn.close()
    if deleted > 0:
        log.info(f"Очищено {deleted} старых записей")

_E = {
    "confetti":     '<tg-emoji emoji-id="5258332798409783582">🚀</tg-emoji>',
    "gift":         '<tg-emoji emoji-id="5203977968644288289">🖼</tg-emoji>',
    "money":        '<tg-emoji emoji-id="5388774339623540025">🪙</tg-emoji>',
    "star":         '<tg-emoji emoji-id="5402104393396931859">⭐️</tg-emoji>',
    "diamond":      '<tg-emoji emoji-id="5296742257146241213">💎</tg-emoji>',
    "person":       '<tg-emoji emoji-id="5246734896356936944">📱</tg-emoji>',
    "chart":        '<tg-emoji emoji-id="5260343246831237239">⚙️</tg-emoji>',
    "megaphone":    '<tg-emoji emoji-id="5257952710983955418">📰</tg-emoji>',
    "arrow":        '<tg-emoji emoji-id="5240428351063081133">🌉</tg-emoji>',
    "clock":        '<tg-emoji emoji-id="5303400229549135579">🌅</tg-emoji>',
    "lock":         '<tg-emoji emoji-id="5386534612962915793">🥷</tg-emoji>',
    "no_entry":     '<tg-emoji emoji-id="5397982951369622729">🏴‍☠️</tg-emoji>',
    "search":       '<tg-emoji emoji-id="5411558372329667998">🌐</tg-emoji>',
    "bell":         '<tg-emoji emoji-id="5424912684078348533">❤️</tg-emoji>',
    "top":          '<tg-emoji emoji-id="5390997973041701983">🔝</tg-emoji>',
    "robot":        '<tg-emoji emoji-id="5197252827247841976">🤖</tg-emoji>',
    "wallet":       '<tg-emoji emoji-id="5424976816530014958">👛</tg-emoji>',
    "snow":         '<tg-emoji emoji-id="5201741854051156616">❄️</tg-emoji>',
    "block":        '<tg-emoji emoji-id="5303242028723753471">⬛️</tg-emoji>',
    "bolt":         '<tg-emoji emoji-id="5260249805522744465">🔩</tg-emoji>',



    "check":        '✅',
    "cross":        '❌',
    "cancel":       '✗',
    "take":         '✓',
}

e = _E

def strip_custom_emoji(text: str) -> str:
    """Убирает теги <tg-emoji ...>X</tg-emoji>, оставляя обычный эмодзи X.
    Используется как фоллбэк, если Telegram отклонил кастомные эмодзи."""
    return re.sub(r'<tg-emoji[^>]*>(.*?)</tg-emoji>', r'\1', text, flags=re.DOTALL)

def topic_id(thread_id: int = None):
    """Возвращает message_thread_id для отправки в топик группы или None для общего чата."""
    if thread_id is None:
        thread_id = NOTIFY_THREAD_ID
    try:
        thread_id = int(thread_id or 0)
    except (TypeError, ValueError):
        return None
    return thread_id if thread_id > 0 else None

def tg_emoji(emoji_id: str, fallback: str = "✨") -> str:
    """Безопасный fallback для emoji из атрибутов NFT.
    Важно: document.id из Telethon-атрибутов часто НЕ подходит для Bot API как custom_emoji_id.
    Если вставить его в <tg-emoji>, Telegram может вернуть DOCUMENT_INVALID.
    Поэтому для динамических emoji от модели возвращаем обычный fallback-emoji.
    """
    return fallback

def should_retry_without_custom_emoji(data: dict) -> bool:
    """Понимает, что Telegram отклонил HTML/custom emoji и надо повторить без <tg-emoji>."""
    if not data or data.get("ok"):
        return False
    desc = (data.get("description") or "").lower()
    bad_markers = (
        "emoji",
        "entity",
        "document_invalid",
        "document invalid",
        "can't parse",
        "bad request: document",
    )
    return any(x in desc for x in bad_markers)

async def _bot_request(method: str, payload: dict, timeout: int = 30):
    """Низкоуровневый вызов Bot API. Возвращает dict ответа или None."""
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    try:
        connector = aiohttp.TCPConnector(ssl=SSL_CONTEXT)
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.post(url, json=payload, timeout=timeout) as resp:
                data = await resp.json()
                if not data.get("ok"):
                    log.error(f"{method} -> {resp.status}: {data.get('description')}")
                return data
    except Exception as ex:
        log.error(f"{method} ошибка запроса: {ex}")
        return None

async def send_notification(text: str, buttons: list = None, thread_id: int = None):
    """Отправка сообщения через Bot API. Возвращает message_id или None.
    Если NOTIFY_THREAD_ID > 0 — сообщение уйдёт в нужный топик группы.
    При ошибке кастомных эмодзи повторяет отправку без них."""
    payload = {
        "chat_id": NOTIFY_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    t_id = topic_id(thread_id)
    if t_id:
        payload["message_thread_id"] = t_id
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}

    data = await _bot_request("sendMessage", payload)


    if should_retry_without_custom_emoji(data):
        payload["text"] = strip_custom_emoji(text)
        data = await _bot_request("sendMessage", payload)

    if data and data.get("ok"):
        log.info("Уведомление отправлено")
        return data["result"]["message_id"]
    return None

async def send_notification_with_media(media_bytes: bytes, filename: str, mime_type: str,
                                         caption: str, buttons: list = None,
                                         thread_id: int = None) -> int:
    """Отправляет пост с прикреплённой картинкой/анимацией самого NFT-подарка.
    Использует sendDocument (принимает любой mime-тип — webp/png/tgs/mp4 —
    и Telegram сам рисует превью, где это возможно). При любой ошибке
    (например Telegram не смог отрисовать конкретный формат) — тихо
    откатывается на обычный текстовый пост, чтобы лог в любом случае ушёл."""
    t_id = topic_id(thread_id)
    is_photo_type = mime_type in ("image/jpeg", "image/png", "image/webp")
    method = "sendPhoto" if is_photo_type else "sendDocument"
    field_name = "photo" if is_photo_type else "document"

    async def _try_send(as_photo: bool) -> dict:
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/{'sendPhoto' if as_photo else 'sendDocument'}"
        form = aiohttp.FormData()
        form.add_field("chat_id", str(NOTIFY_CHAT_ID))
        if t_id:
            form.add_field("message_thread_id", str(t_id))
        form.add_field("caption", caption)
        form.add_field("parse_mode", "HTML")
        if buttons:
            form.add_field("reply_markup", json.dumps({"inline_keyboard": buttons}))
        form.add_field(
            "photo" if as_photo else "document",
            media_bytes,
            filename=filename,
            content_type=mime_type or "application/octet-stream",
        )
        try:
            connector = aiohttp.TCPConnector(ssl=SSL_CONTEXT)
            async with aiohttp.ClientSession(connector=connector) as session:
                async with session.post(url, data=form, timeout=aiohttp.ClientTimeout(total=60)) as resp:
                    return await resp.json()
        except Exception as ex:
            log.warning(f"{'sendPhoto' if as_photo else 'sendDocument'} ошибка: {ex}")
            return {}

    data = await _try_send(is_photo_type)

    if not data.get("ok"):

        data = await _try_send(not is_photo_type)

    if data.get("ok"):
        return data["result"]["message_id"]

    log.warning("Не удалось прикрепить медиа к логу, отправляю обычным текстом")
    return await send_notification(caption, buttons, thread_id)

async def edit_message(message_id: int, text: str, buttons: list = None):
    payload = {
        "chat_id": NOTIFY_CHAT_ID,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if buttons is not None:
        payload["reply_markup"] = {"inline_keyboard": buttons}

    data = await _bot_request("editMessageText", payload)
    if should_retry_without_custom_emoji(data):
        payload["text"] = strip_custom_emoji(text)
        await _bot_request("editMessageText", payload)

async def delete_message(message_id: int) -> bool:
    """Удаляет сообщение с логом из группы/топика после занятия."""
    if not message_id:
        return False

    data = await _bot_request("deleteMessage", {
        "chat_id": NOTIFY_CHAT_ID,
        "message_id": message_id,
    })
    return bool(data and data.get("ok"))

async def answer_callback(callback_id: str, text: str = "", alert: bool = False):
    await _bot_request("answerCallbackQuery", {
        "callback_query_id": callback_id,
        "text": text,
        "show_alert": alert,
    })

async def send_dm(user_id: int, text: str, buttons: list = None) -> bool:
    """Личное сообщение пользователю. True — успех, False — бот не может писать первым."""
    payload = {
        "chat_id": user_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}

    data = await _bot_request("sendMessage", payload)

    if should_retry_without_custom_emoji(data):
        payload["text"] = strip_custom_emoji(text)
        data = await _bot_request("sendMessage", payload)

    return bool(data and data.get("ok"))

def build_buttons(token: str, gift_link: str, seller_url: str) -> list:




    return [
        [{"text": "🟢 Занять", "callback_data": f"claim:{token}"}],
        [
            {"text": "🔵 Открыть лот", "url": gift_link},
            {"text": "🔴 Продавец", "url": seller_url},
        ],
    ]

def format_notification(listing: dict) -> tuple:
    """Возвращает (текст, кнопки) для нового листинга."""
    title = listing.get("title") or listing.get("gift_name") or "Unknown"
    slug = listing.get("slug") or ""
    gift_num = listing.get("gift_num", 0)
    stars = listing.get("price", 0)
    ton = listing.get("price_ton", 0)
    model = listing.get("model", "")
    level = listing.get("seller_level", 0)
    premium = listing.get("seller_premium", False)
    is_paid_dm = listing.get("seller_paid_dm", False)
    paid_stars = listing.get("seller_paid_stars", 0)
    seller_username = listing.get("seller_username", "")
    seller_id = listing.get("seller_id", 0)
    token = listing.get("listing_key") or listing.get("unique_id", "")

    if not slug:
        slug = f"{title.replace(' ', '')}-{gift_num}"
    gift_link = f"https://t.me/nft/{slug}"

    if seller_username:
        seller_disp = f"@{seller_username} ({seller_id})"
        seller_url = f"https://t.me/{seller_username}"
    else:
        seller_disp = f"{listing.get('seller_name') or 'скрыт'} ({seller_id})"
        seller_url = f"tg://user?id={seller_id}"

    msg_status = "бесплатно" if not is_paid_dm else f"платно ({paid_stars} ⭐)"
    prem_status = "Premium" if premium else "Обычный"
    date_str = datetime.now().strftime("%d.%m.%Y %H:%M:%S")

    text = f"{e['confetti']} <b>НОВЫЙ ЛИСТИНГ</b>\n\n"
    text += f"{e['gift']} <b>Гифт:</b> {title}\n"
    text += f"{e['money']} <b>Цена:</b> {stars} {e['star']} / {ton} TON\n"
    model_emoji = tg_emoji(listing.get("model_emoji_id", ""), "🎨")
    if model:
        text += f"{model_emoji} <b>Модель:</b> {model}\n"
    if listing.get("model_rarity"):
        text += f"{e['diamond']} <b>Редкость модели:</b> {listing['model_rarity']}%\n"
    text += f"{e['person']} <b>Продавец:</b> {seller_disp}\n"
    text += f"{e['chart']} <b>Level:</b> {level}\n"
    text += f"{e['megaphone']} <b>Сообщения:</b> {msg_status}\n"
    text += f"{e['star']} <b>Статус:</b> {prem_status}\n"
    text += f"{e['arrow']} <a href=\"{gift_link}\">{slug}</a>\n"
    text += f"{e['clock']} {date_str}\n\n"
    text += f"<i>Creator By {CREATOR}</i>"

    buttons = build_buttons(token, gift_link, seller_url)
    return text, buttons

def format_claimed(listing: dict, claimer_display: str) -> tuple:
    """Текст и кнопки для занятого лота."""
    base_text, _ = format_notification(listing)
    text = base_text + f"\n\n{e['lock']} <b>Данный лог занят</b>\n"
    text += f"{e['person']} Взято: {claimer_display}"
    token = listing.get("listing_key") or listing.get("unique_id", "")
    buttons = [[{"text": "🔴 Отменить", "callback_data": f"cancel:{token}"}]]
    return text, buttons

def format_claim_dm(listing: dict) -> str:
    """Сообщение в ЛС тому, кто занял лот."""
    title = listing.get("title") or listing.get("gift_name") or "Unknown"
    slug = listing.get("slug") or ""
    gift_num = listing.get("gift_num", 0)
    stars = listing.get("price", 0)
    ton = listing.get("price_ton", 0)
    seller_username = listing.get("seller_username", "")
    seller_id = listing.get("seller_id", 0)
    if not slug:
        slug = f"{title.replace(' ', '')}-{gift_num}"
    gift_link = f"https://t.me/nft/{slug}"
    seller_disp = f"@{seller_username}" if seller_username else f"ID {seller_id}"

    text = f"{e['check']} <b>Вы заняли лот!</b>\n\n"
    text += f"{e['gift']} <b>Гифт:</b> {title}\n"
    text += f"{e['money']} <b>Цена:</b> {stars} {e['star']} / {ton} TON\n"
    text += f"{e['person']} <b>Продавец:</b> {seller_disp} ({seller_id})\n"
    text += f"{e['arrow']} <a href=\"{gift_link}\">{slug}</a>\n\n"
    return text

def build_claim_dm_buttons(listing: dict) -> list:
    """Кнопки в ЛС после занятия лота: открыть NFT и написать продавцу."""
    title = listing.get("title") or listing.get("gift_name") or "Unknown"
    slug = listing.get("slug") or ""
    gift_num = listing.get("gift_num", 0)
    seller_username = listing.get("seller_username", "")
    seller_id = listing.get("seller_id", 0)

    if not slug:
        slug = f"{title.replace(' ', '')}-{gift_num}"

    gift_link = f"https://t.me/nft/{slug}"
    if seller_username:
        seller_url = f"https://t.me/{seller_username}"
    elif seller_id:
        seller_url = f"tg://user?id={seller_id}"
    else:
        seller_url = gift_link

    return [[
        {"text": "🔵 Открыть NFT", "url": gift_link},
        {"text": "🔴 Написать продавцу", "url": seller_url},
    ]]

def _claimer_display(from_user: dict) -> str:
    username = from_user.get("username")
    if username:
        return f"@{username}"
    name = from_user.get("first_name", "")
    if from_user.get("last_name"):
        name += f" {from_user['last_name']}"
    return name or f"ID {from_user.get('id')}"

async def handle_callback(cq: dict):
    data = cq.get("data", "")
    callback_id = cq["id"]
    from_user = cq.get("from", {})
    message = cq.get("message", {})
    message_id = message.get("message_id")

    chat_id = message.get("chat", {}).get("id")
    if chat_id != ALLOWED_CHAT_ID:

        await answer_callback(callback_id, "Бот работает только в закреплённой группе.", alert=True)
        return

    if ":" not in data:
        await answer_callback(callback_id)
        return

    action, token = data.split(":", 1)
    entry = ACTIVE_LISTINGS.get(token) or load_active_listing(token)
    if entry:
        ACTIVE_LISTINGS[token] = entry

    if not entry:
        await answer_callback(callback_id, "Лот не найден или устарел.", alert=True)
        return

    listing = entry["listing"]

    if action == "claim":
        if entry.get("claimed_by"):
            who = entry.get("claimed_by_display", "кто-то")
            await answer_callback(callback_id, f"Лот уже занят: {who}", alert=True)
            return

        claimer_id = from_user.get("id")
        claimer_display = _claimer_display(from_user)
        entry["claimed_by"] = claimer_id
        entry["claimed_by_display"] = claimer_display
        update_active_claim(token, claimer_id, claimer_display)


        dm_ok = await send_dm(claimer_id, format_claim_dm(listing), build_claim_dm_buttons(listing))



        deleted = await delete_message(message_id)
        if not deleted:
            log.warning("Не удалось удалить сообщение с логом, пробую отредактировать как занятое")
            text, buttons = format_claimed(listing, claimer_display)
            await edit_message(message_id, text, buttons)

        if dm_ok:
            await answer_callback(callback_id, "Вы заняли лот ✅ Детали — в личке у бота.")
        else:
            hint = f"@{BOT_USERNAME}" if BOT_USERNAME else "бота"
            await answer_callback(
                callback_id,
                f"Лот занят за вами ✅\nЧтобы получать детали в ЛС — откройте {hint} и нажмите Start.",
                alert=True,
            )

    elif action == "cancel":

        if entry.get("claimed_by") and from_user.get("id") != entry["claimed_by"]:
            await answer_callback(callback_id, "Отменить может только тот, кто занял лот.", alert=True)
            return

        entry["claimed_by"] = None
        entry["claimed_by_display"] = None
        update_active_claim(token, None, None)
        text, buttons = format_notification(listing)
        await edit_message(message_id, text, buttons)
        await answer_callback(callback_id, "Лот снова свободен.")
    else:
        await answer_callback(callback_id)

async def bot_callback_loop():
    """Long polling getUpdates — принимает нажатия inline-кнопок."""
    log.info("Запущен обработчик кнопок (getUpdates)")
    offset = 0
    while True:
        try:
            data = await _bot_request("getUpdates", {
                "offset": offset,
                "timeout": 25,
                "allowed_updates": ["callback_query"],
            }, timeout=35)

            if not data or not data.get("ok"):
                await asyncio.sleep(3)
                continue

            for upd in data["result"]:
                offset = upd["update_id"] + 1
                if "callback_query" in upd:
                    try:
                        await handle_callback(upd["callback_query"])
                    except Exception as ex:
                        log.error(f"Ошибка обработки callback: {ex}")
        except Exception as ex:
            log.error(f"Ошибка getUpdates: {ex}")
            await asyncio.sleep(3)

def extract_gift_attributes(gift) -> dict:
    """Извлекает атрибуты коллекционного гифта (модель, бэкдроп, паттерн) + emoji ID"""
    attrs = {
        "model": "",
        "model_rarity": "",
        "model_emoji_id": "",
        "model_document": None,
        "backdrop": "",
        "backdrop_rarity": "",
        "pattern": "",
        "pattern_rarity": "",
        "pattern_emoji_id": "",
    }

    if not hasattr(gift, 'attributes'):
        return attrs

    for attr in gift.attributes:
        attr_type = type(attr).__name__

        if 'Model' in attr_type and 'Id' not in attr_type:
            if hasattr(attr, 'name'):
                attrs["model"] = attr.name
            if hasattr(attr, 'document') and attr.document:
                attrs["model_emoji_id"] = str(attr.document.id)
                attrs["model_document"] = attr.document
            if hasattr(attr, 'rarity') and attr.rarity:
                rarity_obj = attr.rarity
                if hasattr(rarity_obj, 'permille'):
                    attrs["model_rarity"] = str(round(rarity_obj.permille / 10, 1))

        if 'Backdrop' in attr_type and 'Id' not in attr_type:
            if hasattr(attr, 'name'):
                attrs["backdrop"] = attr.name
            if hasattr(attr, 'rarity') and attr.rarity:
                rarity_obj = attr.rarity
                if hasattr(rarity_obj, 'permille'):
                    attrs["backdrop_rarity"] = str(round(rarity_obj.permille / 10, 1))

        if 'Pattern' in attr_type and 'Id' not in attr_type:
            if hasattr(attr, 'name'):
                attrs["pattern"] = attr.name
            if hasattr(attr, 'document') and attr.document:
                attrs["pattern_emoji_id"] = str(attr.document.id)
            if hasattr(attr, 'rarity') and attr.rarity:
                rarity_obj = attr.rarity
                if hasattr(rarity_obj, 'permille'):
                    attrs["pattern_rarity"] = str(round(rarity_obj.permille / 10, 1))

        if 'Original' in attr_type:
            if hasattr(attr, 'name') and not attrs["model"]:
                attrs["model"] = attr.name

    return attrs

def extract_resell_price(gift) -> tuple:
    """Возвращает (цена_в_звёздах, цена_в_TON). TON берётся из маркета,
    иначе считается по курсу STARS_PER_TON."""
    stars = 0
    ton = 0.0
    if hasattr(gift, 'resell_amount') and gift.resell_amount:
        for sa in gift.resell_amount:
            sa_type = type(sa).__name__
            amount = getattr(sa, 'amount', 0) or 0
            nanos = getattr(sa, 'nanos', 0) or 0
            if 'Ton' in sa_type:

                ton = round(amount / 1_000_000_000, 2)
            else:
                stars = int(amount + nanos / 1_000_000_000)

    if stars == 0:
        if getattr(gift, 'resale_stars', 0):
            stars = gift.resale_stars
        elif getattr(gift, 'convert_stars', 0):
            stars = gift.convert_stars

    if ton == 0 and stars and STARS_PER_TON > 0:
        ton = round(stars / STARS_PER_TON, 2)

    return stars, ton

class GiftMarketParser:
    def __init__(self):
        self.client: TelegramClient = None
        self.running = False
        self.base_gift_ids = {}
        self.paid_dm_cache = {}
        self.pending_media = {}
        self.stats = {
            "checks": 0,
            "new_listings": 0,
            "notifications_sent": 0,
            "skipped_paid_dm": 0,
            "errors": 0,
            "started_at": None
        }

    async def start(self):
        global BOT_USERNAME
        log.info("=" * 50)
        log.info("  GIFT MARKET PARSER v2.2 - SESSION MARKET ONLY")
        log.info("=" * 50)

        validate_config()
        init_db()


        me_data = await _bot_request("getMe", {})
        if me_data and me_data.get("ok"):
            BOT_USERNAME = me_data["result"].get("username", "")
            log.info(f"Бот: @{BOT_USERNAME}")

        self.client = TelegramClient(SESSION_NAME, API_ID, API_HASH)
        await self.client.start()

        me = await self.client.get_me()
        log.info(f"Авторизован как: {me.first_name} (ID: {me.id})")

        await self.load_base_gifts()

        gift_filter_text = ", ".join(TRACK_GIFTS) if TRACK_GIFTS else "ВСЕ"
        dm_info = f"\n{e['no_entry']} Фильтр: только бесплатные ЛС" if ONLY_FREE_DM else ""
        topic_info = f"{e['megaphone']} Топик логов: {NOTIFY_THREAD_ID}\n" if topic_id() else ""

        await send_notification(
            f"{e['confetti']} <b>Parser запущен!</b>\n\n"
            f"{e['gift']} Отслеживание: {gift_filter_text}\n"
            f"{e['clock']} Интервал: {CHECK_INTERVAL} сек"
            f"{dm_info}\n"
            f"{topic_info}"
            f"{e['chart']} Базовых гифтов: {len(self.base_gift_ids)}\n\n"
            f"<i>Creator By {CREATOR}</i>"
        )

        self.running = True
        self.stats["started_at"] = datetime.now()

        try:

            await asyncio.gather(
                self.monitor_loop(),
                bot_callback_loop(),
            )
        except KeyboardInterrupt:
            log.info("Остановка по Ctrl+C...")
        finally:
            await self.stop()

    async def stop(self):
        self.running = False
        if self.client:
            await self.client.disconnect()

        uptime = ""
        if self.stats["started_at"]:
            delta = datetime.now() - self.stats["started_at"]
            hours, remainder = divmod(int(delta.total_seconds()), 3600)
            minutes, seconds = divmod(remainder, 60)
            uptime = f"{hours}ч {minutes}м {seconds}с"

        await send_notification(
            f"{e['cross']} <b>Parser остановлен</b>\n\n"
            f"{e['clock']} Аптайм: {uptime}\n"
            f"{e['search']} Проверок: {self.stats['checks']}\n"
            f"{e['bell']} Новых: {self.stats['new_listings']}\n"
            f"{e['megaphone']} Уведомлений: {self.stats['notifications_sent']}\n"
            f"{e['no_entry']} Пропущено (платный ЛС): {self.stats['skipped_paid_dm']}\n"
            f"{e['cross']} Ошибок: {self.stats['errors']}\n\n"
            f"<i>Creator By {CREATOR}</i>"
        )
        log.info("Парсер остановлен")

    async def load_base_gifts(self):
        log.info("Загрузка базовых гифтов...")
        try:
            result = await self.client(functions.payments.GetStarGiftsRequest(hash=0))

            if hasattr(result, 'gifts'):
                for gift in result.gifts:
                    gift_id = gift.id
                    star_count = getattr(gift, 'stars', 0) or getattr(gift, 'star_count', 0)
                    total = getattr(gift, 'availability_total', 0) or getattr(gift, 'total_count', 0)
                    remaining = getattr(gift, 'availability_remains', 0) or getattr(gift, 'remaining_count', 0)

                    title = ""
                    if hasattr(gift, 'title') and gift.title:
                        title = gift.title
                    elif hasattr(gift, 'slug') and gift.slug:
                        title = gift.slug

                    if not title and hasattr(gift, 'sticker') and gift.sticker:
                        for attr in gift.sticker.attributes:
                            if hasattr(attr, 'alt'):
                                title = attr.alt
                                break

                    self.base_gift_ids[gift_id] = title or f"Gift_{gift_id}"
                    save_base_gift(gift_id, star_count, total, remaining, title)

                log.info(f"Загружено {len(self.base_gift_ids)} базовых гифтов")
            else:
                self._load_from_cache()

        except Exception as ex:
            log.error(f"Ошибка загрузки базовых гифтов: {ex}")
            self._load_from_cache()

    def _load_from_cache(self):
        cached = get_base_gifts()
        for row in cached:
            self.base_gift_ids[row[0]] = row[4] or f"Gift_{row[0]}"
        log.info(f"Загружено {len(self.base_gift_ids)} гифтов из кэша")

    async def get_seller_info(self, seller_id: int) -> dict:
        """Платный ЛС, уровень, кол-во гифтов. Кэш на PAID_DM_CACHE_TTL сек."""
        now = time.time()

        if seller_id in self.paid_dm_cache:
            info, cached_at = self.paid_dm_cache[seller_id]
            if now - cached_at < PAID_DM_CACHE_TTL:
                return info

        info = {"is_paid_dm": False, "paid_stars": 0, "level": 0, "gifts_count": 0}

        try:
            full = await self.client(GetFullUserRequest(id=seller_id))
            full_user = full.full_user

            stars = getattr(full_user, 'send_paid_messages_stars', None)
            info["is_paid_dm"] = stars is not None and stars > 0
            info["paid_stars"] = stars or 0

            gifts_count = getattr(full_user, 'stargifts_count', None)
            if gifts_count:
                info["gifts_count"] = gifts_count

            rating = getattr(full_user, 'stars_rating', None)
            if rating:
                level = getattr(rating, 'level', 0)
                if level:
                    info["level"] = level

            self.paid_dm_cache[seller_id] = (info, now)
        except Exception as ex:
            log.warning(f"Не удалось проверить пользователя {seller_id}: {ex}")
            self.paid_dm_cache[seller_id] = (info, now)

        return info

    async def check_resale_gifts(self, gift_id: int, gift_title: str):
        new_listings = []

        try:
            result = await self.client(functions.payments.GetResaleStarGiftsRequest(
                gift_id=gift_id,
                offset='',
                limit=50,
                sort_by_price=True
            ))

            if not hasattr(result, 'gifts'):
                return new_listings

            users_map = {}
            if hasattr(result, 'users'):
                for user in result.users:
                    users_map[user.id] = user

            for gift in result.gifts:
                unique_id = str(getattr(gift, 'id', 0))
                gift_num = 0
                seller_id = 0
                slug = ""

                price, price_ton = extract_resell_price(gift)

                if hasattr(gift, 'num'):
                    gift_num = gift.num

                if hasattr(gift, 'owner_id'):
                    owner = gift.owner_id
                    if hasattr(owner, 'user_id'):
                        seller_id = owner.user_id
                    elif isinstance(owner, int):
                        seller_id = owner

                seller_name = ""
                seller_username = ""
                seller_premium = False
                if seller_id and seller_id in users_map:
                    user = users_map[seller_id]
                    seller_name = user.first_name or ""
                    if hasattr(user, 'last_name') and user.last_name:
                        seller_name += f" {user.last_name}"
                    seller_username = user.username or ""
                    seller_premium = bool(getattr(user, 'premium', False))

                if hasattr(gift, 'slug') and gift.slug:
                    slug = gift.slug


                filter_name = slug or gift_title
                if EXCLUDE_GIFTS:
                    if any(x.lower() in filter_name.lower() for x in EXCLUDE_GIFTS):
                        continue

                attrs = extract_gift_attributes(gift)

                if MIN_PRICE_STARS > 0 and price < MIN_PRICE_STARS:
                    continue
                if MAX_PRICE_STARS > 0 and price > MAX_PRICE_STARS:
                    continue

                if MAX_RARITY_PERCENT > 0 and attrs["model_rarity"]:
                    try:
                        rarity = float(attrs["model_rarity"])
                        if rarity > MAX_RARITY_PERCENT:
                            continue
                    except ValueError:
                        pass


                seller_info = {"is_paid_dm": False, "paid_stars": 0, "level": 0, "gifts_count": 0}
                if seller_id:
                    seller_info = await self.get_seller_info(seller_id)

                    if ONLY_FREE_DM and seller_info["is_paid_dm"]:
                        self.stats["skipped_paid_dm"] += 1
                        log.debug(f"Пропущен {filter_name} #{gift_num} — платный ЛС")
                        continue

                    if MAX_SELLER_LEVEL > 0 and seller_info["level"] > MAX_SELLER_LEVEL:
                        self.stats.setdefault("skipped_high_level", 0)
                        self.stats["skipped_high_level"] += 1
                        continue

                    if MAX_SELLER_GIFTS > 0 and seller_info["gifts_count"] > MAX_SELLER_GIFTS:
                        self.stats.setdefault("skipped_many_gifts", 0)
                        self.stats["skipped_many_gifts"] += 1
                        continue

                listing_key = f"{gift_id}_{unique_id}_{gift_num}"
                if not is_listing_seen(listing_key):
                    save_listing(listing_key, gift_title, gift_num, price, seller_id)
                    if attrs.get("model_document"):
                        self.pending_media[listing_key] = attrs["model_document"]
                    new_listings.append({
                        "title": gift_title,
                        "gift_name": gift_title,
                        "slug": slug,
                        "gift_num": gift_num,
                        "price": price,
                        "price_ton": price_ton,
                        "seller_id": seller_id,
                        "seller_name": seller_name,
                        "seller_username": seller_username,
                        "seller_premium": seller_premium,
                        "seller_level": seller_info["level"],
                        "seller_paid_dm": seller_info["is_paid_dm"],
                        "seller_paid_stars": seller_info["paid_stars"],
                        "unique_id": unique_id,
                        "listing_key": listing_key,
                        "model": attrs["model"],
                        "model_rarity": attrs["model_rarity"],
                        "model_emoji_id": attrs["model_emoji_id"],
                    })

        except Exception as ex:
            err_str = str(ex)
            if "STARGIFT_INVALID" not in err_str:
                log.error(f"Ошибка проверки {gift_title} (ID:{gift_id}): {ex}")
                self.stats["errors"] += 1

        return new_listings

    async def send_listing(self, listing: dict):
        """Форматирует, скачивает фото подарка (если есть) и отправляет лот в тему Tracker,
        сохраняя его как активный (для кнопки «Занять»)."""
        text, buttons = format_notification(listing)
        token = listing.get("listing_key") or listing["unique_id"]

        document = self.pending_media.pop(token, None)
        message_id = None

        if document is not None:
            try:
                buf = io.BytesIO()
                await self.client.download_media(document, file=buf)
                media_bytes = buf.getvalue()
                mime_type = getattr(document, 'mime_type', '') or 'application/octet-stream'
                ext = mime_type.split('/')[-1] if '/' in mime_type else 'bin'
                filename = f"gift_{token}.{ext}"
                if media_bytes:
                    message_id = await send_notification_with_media(
                        media_bytes, filename, mime_type, text, buttons
                    )
            except Exception as ex:
                log.warning(f"Не удалось скачать/прикрепить фото гифта {token}: {ex}")

        if not message_id:

            message_id = await send_notification(text, buttons)

        if message_id:
            ACTIVE_LISTINGS[token] = {
                "listing": listing,
                "message_id": message_id,
                "claimed_by": None,
                "claimed_by_display": None,
            }
            save_active_listing(token, listing, message_id)
            self.stats["notifications_sent"] += 1

    async def monitor_loop(self):
        log.info(f"Мониторинг запущен (интервал: {CHECK_INTERVAL}с)")

        cleanup_counter = 0

        while self.running:
            try:
                self.stats["checks"] += 1
                total_new = 0

                for gift_id, gift_title in list(self.base_gift_ids.items()):
                    if EXCLUDE_GIFTS:
                        if any(x.lower() in gift_title.lower() for x in EXCLUDE_GIFTS):
                            continue

                    if TRACK_GIFTS:
                        if not any(t.lower() in gift_title.lower() for t in TRACK_GIFTS):
                            continue

                    new_listings = await self.check_resale_gifts(gift_id, gift_title)

                    for listing in new_listings:
                        total_new += 1
                        self.stats["new_listings"] += 1
                        await self.send_listing(listing)
                        await asyncio.sleep(0.3)

                    await asyncio.sleep(0.5)

                if total_new > 0:
                    log.info(f"Найдено {total_new} новых листингов")

                cleanup_counter += 1
                if cleanup_counter >= 100:
                    cleanup_old_listings()
                    cleanup_counter = 0

                if self.stats["checks"] % 50 == 0:
                    await self.load_base_gifts()

                check_num = self.stats["checks"]
                if check_num % 10 == 0:
                    log.info(
                        f"Проверка #{check_num} | "
                        f"Новых: {self.stats['new_listings']} | "
                        f"Ошибок: {self.stats['errors']}"
                    )

            except Exception as ex:
                log.error(f"Ошибка в цикле мониторинга: {ex}")
                self.stats["errors"] += 1
                await asyncio.sleep(5)

            await asyncio.sleep(CHECK_INTERVAL)

async def main():
    parser = GiftMarketParser()
    await parser.start()

if __name__ == "__main__":
    print("""
╔══════════════════════════════════════════════════╗
║      TELEGRAM GIFT MARKET PARSER v2.2 SESSION            ║
║                                                  ║
║  Мониторинг маркета через Telegram-сессию    ║
║  Фильтр: только бесплатные ЛС                   ║
║  «Занять» + ЛС + удаление лога из группы        ║
╚══════════════════════════════════════════════════╝
    """)

    asyncio.run(main())
