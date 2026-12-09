import os
import re
import json
import time
import asyncio
import html
import io
import zipfile
import logging
from datetime import datetime, timedelta, timezone
from contextlib import suppress

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from fpdf import FPDF
from gtts import gTTS
from PIL import Image

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode, ChatAction, ChatType
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message,
    CallbackQuery,
    BufferedInputFile,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from google import genai
from google.genai import types

# Переменные окружения BotHost
TELEGRAM_TOKEN = os.getenv("BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
ADMIN_ID = os.getenv("ADMIN_ID")

# Настройки защиты API (можно менять в переменных окружения BotHost без правки кода)
DAILY_TEXT_LIMIT = int(os.getenv("DAILY_TEXT_LIMIT", "30"))   # Запросов к ИИ в день на юзера
DAILY_IMG_LIMIT = int(os.getenv("DAILY_IMG_LIMIT", "3"))      # Генераций картинок в день на юзера
COOLDOWN_SECONDS = float(os.getenv("COOLDOWN_SECONDS", "4"))  # Минимальная пауза между запросами (сек)

# Часовой пояс (по умолчанию UTC+8)
TZ_OFFSET = int(os.getenv("TZ_OFFSET", "8"))
LOCAL_TZ = timezone(timedelta(hours=TZ_OFFSET))

# Постоянное хранилище BotHost
DATA_DIR = os.getenv("DATA_DIR", "/app/data")
os.makedirs(DATA_DIR, exist_ok=True)

USERS_FILE = os.path.join(DATA_DIR, "users.json")
NOTES_FILE = os.path.join(DATA_DIR, "notes.json")
REMINDERS_FILE = os.path.join(DATA_DIR, "reminders.json")
STATS_FILE = os.path.join(DATA_DIR, "stats.json")
LIMITS_FILE = os.path.join(DATA_DIR, "limits.json")
VERSION_FILE = os.path.join(DATA_DIR, "last_version.txt")

# --- БЛОК ОБНОВЛЕНИЙ ---
BOT_VERSION = "2.5"
CHANGELOG = (
    "• <b>🎨 Генерация фотографий и схем:</b> новая кнопка «Генерация фото» или команда «нарисуй ...» создаёт картинки и учебные схемы.\n"
    "• <b>📸 Альбомы фото:</b> можно скидывать сразу несколько страниц задачи одним сообщением.\n"
    "• <b>📄 Генератор PDF-шпаргалок:</b> кнопка «В PDF» под ответом создаёт готовый файл для печати.\n"
    "• <b>✍️ Проверка сочинений:</b> новый режим с разбором орфографии, пунктуации и примерной оценкой.\n"
    "• <b>🏆 Ударный режим и прогресс:</b> отслеживай серию дней подряд, статистику и лимиты на сегодня.\n"
    "• <b>🛡 Защита от спама:</b> добавлен антифлуд и справедливые дневные лимиты для стабильной работы бота."
)
# -----------------------

client = genai.Client(api_key=GEMINI_API_KEY)
bot = Bot(
    token=TELEGRAM_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher()

BOT_USERNAME = ""

# Состояния в памяти
user_chats = {}
user_modes = {}
user_flashcards = {}
user_exam_state = {}
user_input_state = {}
media_group_buffer = {}     # media_group_id -> {"messages": [...]}

# Антиспам-трекеры в памяти
user_last_request_ts = {}   # user_id -> timestamp последнего API-запроса
user_active_lock = set()    # user_id пользователей, для которых прямо сейчас идёт генерация

MODES = {
    "detailed": {
        "title": "📚 Подробный разбор",
        "desc": "Пошаговое решение с понятными объяснениями",
        "prompt": (
            "Режим ПОДРОБНОГО РАЗБОРА: объясняй решение шаг за шагом простым и понятным языком, "
            "раскрывай логику действий и в конце четко выделяй итоговый ответ в тег <blockquote>."
        ),
    },
    "short": {
        "title": "⚡ Только ответ",
        "desc": "Краткий итог или формула без лишней теории",
        "prompt": (
            "Режим КРАТКОГО ОТВЕТА: дай максимально сжатый и точный ответ без длинных вступлений — "
            "только суть, ключевая формула или итоговое число внутри тега <blockquote>."
        ),
    },
    "check": {
        "title": "📝 Проверь решение",
        "desc": "Поиск ошибок в твоём черновике с подсказками",
        "prompt": (
            "Режим ПРОВЕРКИ: пользователь прислал свое решение или черновик. Не просто выдавай готовый ответ, "
            "а внимательно проверь каждый шаг, похвали за верные действия, укажи на конкретную ошибку (если она есть) "
            "и подскажи, как довести решение до правильного результата."
        ),
    },
    "essay": {
        "title": "✍️ Проверка сочинения",
        "desc": "Разбор по школьным критериям, ошибки и оценка",
        "prompt": (
            "Режим ПРОВЕРКИ СОЧИНЕНИЯ / ЭССЕ: проверь текст (или фото рукописного текста) по школьным критериям "
            "(русский язык, литература или английский). Разбери: 1) Орфографические ошибки, 2) Пунктуационные ошибки, "
            "3) Грамматические и речевые недочёты, 4) Логику и раскрытие темы. Выстави примерную школьную оценку "
            "(за грамотность и содержание) внутри тега <blockquote> и покажи исправленный вариант слабых предложений."
        ),
    },
    "quiz": {
        "title": "🎯 Мини-тест",
        "desc": "4 вопроса по теме со скрытыми ответами",
        "prompt": (
            "Режим ПРОВЕРКИ ЗНАНИЙ: на основе текущей темы или присланного материала составь короткий тест "
            "из 4 вопросов. В конце сообщения добавь блок с правильными ответами, полностью спрятав их внутрь "
            "тега <tg-spoiler>...</tg-spoiler>, чтобы ученик мог нажать и проверить себя сам."
        ),
    },
}

EXAM_SUBJECTS = {
    "math": "📐 Математика",
    "rus": "✍️ Русский язык",
    "bio": "🧬 Биология",
    "phys": "⚡ Физика",
    "chem": "🧪 Химия",
    "inf": "💻 Информатика",
    "hist": "🏛 История",
    "soc": "⚖️ Обществознание",
    "geo": "🌍 География",
    "eng": "🇬🇧 Английский язык",
}

DEFAULT_MODE = "detailed"

BASE_SYSTEM_PROMPT = (
    "Ты — современный, дружелюбный и понятный репетитор для ученика 8 класса по всем школьным предметам: "
    "алгебре, геометрии, биологии, физике, химии, русскому и английскому языкам, истории, "
    "обществознанию, географии и информатике. "
    "1. Помни контекст предыдущих сообщений в рамках текущей темы, чтобы отвечать на уточняющие вопросы. "
    "2. Не используй сложную разметку LaTeX со знаками доллара ($), пиши формулы обычными "
    "читаемыми символами (x^2, sqrt(25), H2O, 1/2). "
    "3. Для красивого оформления используй ТОЛЬКО разрешённые HTML-теги Telegram:\n"
    "   - <b>текст</b> для заголовков шагов, важных терминов и формул;\n"
    "   - <i>текст</i> для коротких пояснений и подсказок;\n"
    "   - <blockquote><b>Ответ:</b> ...</blockquote> для выделения итогового ответа или главного правила в рамку;\n"
    "   - <tg-spoiler>текст</tg-spoiler> для скрытия ответов в тестах и самопроверках;\n"
    "   - <pre>код</pre> для программ по информатике.\n"
    "Никогда не используй Markdown (** или ##) и не используй теги <br>, <p>, <ul>, <li> — делай списки обычными точками (•) или цифрами."
)

main_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(text="🎛 Режим работы"),
            KeyboardButton(text="🎨 Генерация фото"),
        ],
        [
            KeyboardButton(text="📈 Тренажёр ВПР/ОГЭ"),
            KeyboardButton(text="🧠 Карточки"),
        ],
        [
            KeyboardButton(text="📚 Мой блокнот"),
            KeyboardButton(text="🏆 Мой прогресс"),
        ],
        [
            KeyboardButton(text="⏰ Напоминания"),
            KeyboardButton(text="🔄 Новая тема"),
        ],
    ],
    resize_keyboard=True,
)


# --- РАБОТА С JSON-БАЗАМИ, ЛИМИТАМИ И СТАТИСТИКОЙ ---


def read_json(path: str, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logging.error(f"Ошибка чтения {path}: {e}")
    return default


def write_json(path: str, data):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"Ошибка записи {path}: {e}")


def register_user(user_id: int):
    users = set(read_json(USERS_FILE, []))
    if user_id not in users:
        users.add(user_id)
        write_json(USERS_FILE, list(users))


def is_admin(user_id: int) -> bool:
    return bool(ADMIN_ID and str(user_id) == str(ADMIN_ID))


def get_today_str() -> str:
    return datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")


def get_user_daily_usage(user_id: int) -> dict:
    """Возвращает текущее использование лимитов пользователя за сегодня."""
    all_limits = read_json(LIMITS_FILE, {})
    uid = str(user_id)
    today = get_today_str()
    record = all_limits.get(uid)
    if not record or record.get("date") != today:
        return {"date": today, "text": 0, "img": 0}
    return record


def check_and_consume_quota(user_id: int, quota_type: str = "text") -> tuple[bool, str]:
    """
    Проверяет антиспам-паузу, параллельную блокировку и дневной лимит.
    Для ADMIN_ID всегда возвращает (True, "").
    """
    if is_admin(user_id):
        return True, ""

    if user_id in user_active_lock:
        return False, "⏳ <b>Подожди немного!</b> Я ещё готовлю ответ на твой предыдущий запрос."

    now_mono = time.monotonic()
    last_ts = user_last_request_ts.get(user_id, 0.0)
    elapsed = now_mono - last_ts
    if elapsed < COOLDOWN_SECONDS:
        wait_sec = max(1, int(round(COOLDOWN_SECONDS - elapsed)))
        return False, f"🛡 <b>Слишком быстро!</b> Подожди <b>{wait_sec} сек.</b> перед следующим запросом."

    all_limits = read_json(LIMITS_FILE, {})
    uid = str(user_id)
    today = get_today_str()
    record = all_limits.get(uid)

    if not record or record.get("date") != today:
        record = {"date": today, "text": 0, "img": 0}

    if quota_type == "img":
        if record["img"] >= DAILY_IMG_LIMIT:
            return (
                False,
                f"🎨 <b>Дневной лимит генерации фото исчерпан ({DAILY_IMG_LIMIT}/{DAILY_IMG_LIMIT}).</b>\n"
                "<i>Лимит обновится завтра в 00:00.</i>",
            )
        record["img"] += 1
    else:
        if record["text"] >= DAILY_TEXT_LIMIT:
            return (
                False,
                f"🛡 <b>Дневной лимит запросов к репетитору исчерпан ({DAILY_TEXT_LIMIT}/{DAILY_TEXT_LIMIT}).</b>\n"
                "<i>Лимит обновится завтра в 00:00.</i>",
            )
        record["text"] += 1

    all_limits[uid] = record
    write_json(LIMITS_FILE, all_limits)
    user_last_request_ts[user_id] = now_mono
    return True, ""


def update_user_stats(user_id: int, field: str = "questions", inc: int = 1):
    """Обновляет статистику ученика и ударный режим (streak)."""
    all_stats = read_json(STATS_FILE, {})
    uid = str(user_id)
    now_dt = datetime.now(LOCAL_TZ)
    today_str = now_dt.strftime("%Y-%m-%d")
    yesterday_str = (now_dt - timedelta(days=1)).strftime("%Y-%m-%d")

    st = all_stats.setdefault(
        uid,
        {
            "questions": 0,
            "cards": 0,
            "exams": 0,
            "images": 0,
            "streak": 0,
            "last_active": "",
        },
    )

    last_day = st.get("last_active", "")
    if last_day != today_str:
        if last_day == yesterday_str:
            st["streak"] = st.get("streak", 0) + 1
        else:
            st["streak"] = 1
        st["last_active"] = today_str

    st[field] = st.get(field, 0) + inc
    write_json(STATS_FILE, all_stats)


def should_respond_in_group(message: Message) -> bool:
    if message.chat.type == ChatType.PRIVATE:
        return True

    text = (message.text or message.caption or "").lower()
    if BOT_USERNAME and f"@{BOT_USERNAME.lower()}" in text:
        return True
    if text.startswith("/ask"):
        return True
    if message.reply_to_message and message.reply_to_message.from_user:
        if message.reply_to_message.from_user.id == bot.id:
            return True
    return False


def strip_bot_mention(text: str) -> str:
    if not text:
        return ""
    if BOT_USERNAME:
        text = re.sub(rf"@{re.escape(BOT_USERNAME)}\b", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^/ask\b", "", text, flags=re.IGNORECASE)
    return text.strip()


# --- КЛАВИАТУРЫ ---


def get_mode_inline_keyboard(current_key: str) -> InlineKeyboardMarkup:
    buttons = []
    for key, info in MODES.items():
        prefix = "✅ " if key == current_key else ""
        buttons.append(
            [InlineKeyboardButton(text=f"{prefix}{info['title']}", callback_data=f"mode:{key}")]
        )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_answer_actions_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="💡 Объясни проще", callback_data="act:simpler"),
                InlineKeyboardButton(text="🎯 Похожая задача", callback_data="act:similar"),
            ],
            [
                InlineKeyboardButton(text="📌 В блокнот", callback_data="act:save_note"),
                InlineKeyboardButton(text="📄 В PDF", callback_data="act:pdf"),
                InlineKeyboardButton(text="🔊 Озвучить", callback_data="act:tts"),
            ],
            [
                InlineKeyboardButton(text="✅ Проверить себя (мини-тест)", callback_data="act:quiz"),
            ],
        ]
    )


def get_exam_subjects_keyboard() -> InlineKeyboardMarkup:
    items = list(EXAM_SUBJECTS.items())
    rows = []
    for i in range(0, len(items), 2):
        row = [
            InlineKeyboardButton(text=title, callback_data=f"exam_sub:{key}")
            for key, title in items[i : i + 2]
        ]
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_flashcard_keyboard(show_answer: bool) -> InlineKeyboardMarkup:
    if not show_answer:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="👁 Показать ответ", callback_data="fc:reveal")],
                [InlineKeyboardButton(text="🛑 Завершить карточки", callback_data="fc:stop")],
            ]
        )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Знаю", callback_data="fc:know"),
                InlineKeyboardButton(text="🔁 Повторить позже", callback_data="fc:repeat"),
            ],
            [InlineKeyboardButton(text="🛑 Завершить карточки", callback_data="fc:stop")],
        ]
    )


def get_admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📢 Сделать рассылку", callback_data="adm:broadcast"),
                InlineKeyboardButton(text="💾 Скачать бэкап", callback_data="adm:backup"),
            ],
            [
                InlineKeyboardButton(text="🧹 Сбросить лимиты сегодня", callback_data="adm:reset_limits"),
                InlineKeyboardButton(text="🔄 Обновить", callback_data="adm:refresh"),
            ],
        ]
    )


# --- GEMINI, ГЕНЕРАЦИЯ КАРТИНОК, PDF И ГРАФИКИ ---


def get_user_chat(session_key: int):
    if session_key not in user_chats:
        user_chats[session_key] = client.chats.create(
            model="gemini-3.5-flash-lite",
            config=types.GenerateContentConfig(
                system_instruction=BASE_SYSTEM_PROMPT,
            ),
        )
    return user_chats[session_key]


def build_prompt_with_mode(user_id: int, text: str) -> str:
    mode_key = user_modes.get(user_id, DEFAULT_MODE)
    mode_instruction = MODES[mode_key]["prompt"]
    return f"[{mode_instruction}]\n\nЗапрос ученика: {text}"


async def keep_typing(chat_id: int, stop_event: asyncio.Event, action=ChatAction.TYPING):
    while not stop_event.is_set():
        with suppress(Exception):
            await bot.send_chat_action(chat_id=chat_id, action=action)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=4.0)
        except asyncio.TimeoutError:
            continue


async def generate_with_typing(chat_id: int, user_id: int, chat, content):
    """Выполняет запрос к Gemini с индикатором 'печатает...' и блокировкой параллельного спама."""
    user_active_lock.add(user_id)
    stop_event = asyncio.Event()
    typing_task = asyncio.create_task(keep_typing(chat_id, stop_event))
    try:
        response = await asyncio.to_thread(chat.send_message, content)
        return response.text or "Не удалось сформировать ответ."
    finally:
        stop_event.set()
        await typing_task
        user_active_lock.discard(user_id)


async def generate_and_send_image(chat_id: int, user_id: int, prompt_ru: str):
    """Генерирует изображение через Imagen 3 с защитой от спама."""
    allowed, reason = check_and_consume_quota(user_id, "img")
    if not allowed:
        await bot.send_message(chat_id, reason)
        return

    user_active_lock.add(user_id)
    stop_event = asyncio.Event()
    photo_task = asyncio.create_task(
        keep_typing(chat_id, stop_event, action=ChatAction.UPLOAD_PHOTO)
    )
    try:
        translate_resp = await asyncio.to_thread(
            client.models.generate_content,
            model="gemini-3.5-flash-lite",
            contents=(
                "Translate and expand this image generation prompt into detailed English for an AI image generator. "
                "Keep it clean, high quality, and safe. Return ONLY the English prompt without quotes or explanations:\n"
                f"{prompt_ru}"
            ),
        )
        en_prompt = (translate_resp.text or prompt_ru).strip()

        def call_imagen():
            result = client.models.generate_images(
                model="imagen-3.0-generate-002",
                prompt=en_prompt,
                config=types.GenerateImagesConfig(
                    number_of_images=1,
                    output_mime_type="image/jpeg",
                ),
            )
            if result.generated_images:
                return result.generated_images[0].image.image_bytes
            return None

        img_bytes = await asyncio.to_thread(call_imagen)
        if not img_bytes:
            await bot.send_message(
                chat_id,
                "⚠️ Не удалось сгенерировать изображение по этому запросу. Попробуй описать его иначе.",
            )
            return

        update_user_stats(user_id, "images", 1)
        photo_file = BufferedInputFile(img_bytes, filename="generated.jpg")
        await bot.send_photo(
            chat_id=chat_id,
            photo=photo_file,
            caption=f"🎨 <b>Готово!</b>\n<i>Запрос: {html.escape(prompt_ru)}</i>",
        )
    except Exception as e:
        logging.error(f"Ошибка при генерации изображения: {e}")
        await bot.send_message(
            chat_id,
            "⚠️ Не получилось сгенерировать фото. Возможно, запрос нарушает фильтры безопасности или API временно недоступен.",
        )
    finally:
        stop_event.set()
        await photo_task
        user_active_lock.discard(user_id)


async def send_formatted_answer(
    chat_id: int,
    text: str,
    with_actions: bool = True,
    custom_markup: InlineKeyboardMarkup | None = None,
):
    markup = custom_markup if custom_markup is not None else (
        get_answer_actions_keyboard() if with_actions else None
    )

    if len(text) <= 4000:
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except Exception:
            await bot.send_message(
                chat_id=chat_id,
                text=html.unescape(text),
                parse_mode=None,
                reply_markup=markup,
            )
    else:
        chunks = [text[i : i + 4000] for i in range(0, len(text), 4000)]
        for idx, chunk in enumerate(chunks):
            is_last = idx == len(chunks) - 1
            current_markup = markup if is_last else None
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=chunk,
                    parse_mode=ParseMode.HTML,
                    reply_markup=current_markup,
                )
            except Exception:
                await bot.send_message(
                    chat_id=chat_id,
                    text=html.unescape(chunk),
                    parse_mode=None,
                    reply_markup=current_markup,
                )


def generate_pdf_bytes(plain_text: str) -> bytes:
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    font_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans.ttf",
        "C:\\Windows\\Fonts\\arial.ttf",
    ]
    font_path = next((p for p in font_candidates if os.path.exists(p)), None)

    if font_path:
        pdf.add_font("CustomFont", "", font_path)
        pdf.set_font("CustomFont", size=14)
    else:
        pdf.set_font("Helvetica", size=14)

    date_str = datetime.now(LOCAL_TZ).strftime("%d.%m.%Y %H:%M")
    pdf.cell(0, 10, f"Шпаргалка • ИИ-Репетитор ({date_str})", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)

    if font_path:
        pdf.set_font("CustomFont", size=11)
    else:
        pdf.set_font("Helvetica", size=11)

    clean_text = re.sub(r"[^\w\s.,!?;:()\[\]{}\-+*/=<>«»\"'№%@#&—–\n]", "", plain_text)
    for line in clean_text.split("\n"):
        if line.strip():
            pdf.multi_cell(0, 6.5, line.strip())
        else:
            pdf.ln(3)

    return bytes(pdf.output())


def render_function_plot(expr_str: str) -> bytes | None:
    cleaned = expr_str.strip().lower()
    if "=" in cleaned:
        cleaned = cleaned.split("=", 1)[1].strip()

    expr = cleaned.replace("^", "**").replace(",", ".")
    expr = re.sub(r"(\d)(x)", r"\1*\2", expr)
    expr = re.sub(r"\)(x|\()", r")*\1", expr)
    expr = expr.replace("tg(", "tan(").replace("ctg(", "1/tan(")

    allowed_env = {
        "x": None,
        "sin": np.sin,
        "cos": np.cos,
        "tan": np.tan,
        "sqrt": np.sqrt,
        "abs": np.abs,
        "log": np.log,
        "log10": np.log10,
        "exp": np.exp,
        "pi": np.pi,
        "e": np.e,
    }

    x_vals = np.linspace(-10, 10, 1000)
    allowed_env["x"] = x_vals

    try:
        y_vals = eval(expr, {"__builtins__": {}}, allowed_env)
        if isinstance(y_vals, (int, float)):
            y_vals = np.full_like(x_vals, float(y_vals))
        y_vals = np.array(y_vals, dtype=float)
        y_vals[np.abs(y_vals) > 50] = np.nan
    except Exception as e:
        logging.warning(f"Не удалось построить график для '{expr_str}': {e}")
        return None

    fig, ax = plt.subplots(figsize=(6.5, 5), dpi=140)
    fig.patch.set_facecolor("#111622")
    ax.set_facecolor("#161d2e")

    ax.axhline(0, color="#94a3b8", linewidth=1.2)
    ax.axvline(0, color="#94a3b8", linewidth=1.2)
    ax.grid(True, which="both", color="#27324a", linestyle="--", linewidth=0.7)

    ax.plot(x_vals, y_vals, color="#38bdf8", linewidth=2.4, label=f"y = {cleaned}")
    ax.set_xlim(-10, 10)
    ax.set_ylim(-10, 10)
    ax.tick_params(colors="#cbd5e1", labelsize=9)
    for spine in ax.spines.values():
        spine.set_color("#334155")

    ax.set_title(f"График функции: y = {cleaned}", color="#f8fafc", fontsize=12, pad=10)
    ax.legend(facecolor="#1e293b", edgecolor="#38bdf8", labelcolor="#f8fafc")

    buf = io.BytesIO()
    plt.tight_layout()
    plt.savefig(buf, format="png")
    plt.close(fig)
    buf.seek(0)
    return buf.read()


# --- ФОНОВЫЕ ЗАДАЧИ ---


async def reminders_worker():
    while True:
        try:
            reminders = read_json(REMINDERS_FILE, [])
            now_ts = int(time.time())
            remaining = []
            changed = False

            for item in reminders:
                if item.get("due_ts", 0) <= now_ts:
                    changed = True
                    with suppress(Exception):
                        await bot.send_message(
                            chat_id=item["user_id"],
                            text=(
                                "⏰ <b>Напоминание об учёбе!</b>\n\n"
                                f"<blockquote>{html.escape(item['text'])}</blockquote>"
                            ),
                            reply_markup=main_keyboard,
                        )
                else:
                    remaining.append(item)

            if changed:
                write_json(REMINDERS_FILE, remaining)
        except Exception as e:
            logging.error(f"Ошибка в воркере напоминаний: {e}")

        await asyncio.sleep(20)


async def notify_all_on_update():
    saved_version = ""
    if os.path.exists(VERSION_FILE):
        with open(VERSION_FILE, "r", encoding="utf-8") as f:
            saved_version = f.read().strip()

    if saved_version == BOT_VERSION:
        return

    users = set(read_json(USERS_FILE, []))
    if ADMIN_ID:
        users.add(int(ADMIN_ID))
        write_json(USERS_FILE, list(users))

    text = (
        f"✨ <b>Бот обновился до версии {BOT_VERSION}!</b>\n\n"
        f"<blockquote><b>Что нового:</b>\n{CHANGELOG}</blockquote>\n\n"
        "<i>Нажми /start, чтобы открыть обновлённое меню.</i>"
    )

    active_users = set()
    for uid in users:
        try:
            await bot.send_message(chat_id=uid, text=text, reply_markup=main_keyboard)
            active_users.add(uid)
            await asyncio.sleep(0.05)
        except Exception as e:
            logging.warning(f"Не удалось отправить пользователю {uid}: {e}")

    write_json(USERS_FILE, list(active_users))
    with open(VERSION_FILE, "w", encoding="utf-8") as f:
        f.write(BOT_VERSION)


# --- АДМИН-ПАНЕЛЬ (/admin) ---


def build_admin_dashboard_text() -> str:
    users = read_json(USERS_FILE, [])
    stats = read_json(STATS_FILE, {})
    notes = read_json(NOTES_FILE, {})
    limits = read_json(LIMITS_FILE, {})
    today_str = get_today_str()

    active_today = sum(1 for v in stats.values() if v.get("last_active") == today_str)
    total_questions = sum(v.get("questions", 0) for v in stats.values())
    total_images = sum(v.get("images", 0) for v in stats.values())
    total_notes = sum(len(v) for v in notes.values())

    today_text_calls = sum(
        v.get("text", 0) for v in limits.values() if v.get("date") == today_str
    )
    today_img_calls = sum(
        v.get("img", 0) for v in limits.values() if v.get("date") == today_str
    )

    return (
        f"🛡 <b>Панель администратора</b> <i>(v{BOT_VERSION})</i>\n\n"
        f"• 👥 Всего пользователей: <b>{len(users)}</b>\n"
        f"• 🔥 Активных сегодня: <b>{active_today}</b>\n"
        f"• 💬 Всего решено задач: <b>{total_questions}</b>\n"
        f"• 🎨 Всего создано фото: <b>{total_images}</b>\n"
        f"• 📌 Записей в блокнотах: <b>{total_notes}</b>\n\n"
        f"<b>Расход API за сегодня (без админа):</b>\n"
        f"• Запросов к ИИ: <b>{today_text_calls}</b> (лимит {DAILY_TEXT_LIMIT}/юзер)\n"
        f"• Генераций фото: <b>{today_img_calls}</b> (лимит {DAILY_IMG_LIMIT}/юзер)"
    )


@dp.message(Command("admin"))
async def cmd_admin(message: Message):
    if not is_admin(message.from_user.id):
        return
    user_input_state.pop(message.from_user.id, None)
    await message.answer(build_admin_dashboard_text(), reply_markup=get_admin_keyboard())


@dp.callback_query(F.data.startswith("adm:"))
async def handle_admin_callbacks(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    action = callback.data.split(":", 1)[1]

    if action == "refresh":
        with suppress(Exception):
            await callback.message.edit_text(
                build_admin_dashboard_text(), reply_markup=get_admin_keyboard()
            )
        await callback.answer("Статистика обновлена")
        return

    if action == "reset_limits":
        write_json(LIMITS_FILE, {})
        with suppress(Exception):
            await callback.message.edit_text(
                build_admin_dashboard_text(), reply_markup=get_admin_keyboard()
            )
        await callback.answer("🧹 Дневные лимиты всех пользователей обнулены!", show_alert=True)
        return

    if action == "broadcast":
        user_input_state[callback.from_user.id] = "awaiting_broadcast"
        await callback.message.answer(
            "📢 <b>Режим рассылки</b>\n\n"
            "Отправь текст объявления (или фото с подписью), которое получат все пользователи бота.\n"
            "<i>Для отмены нажми «🔄 Новая тема».</i>"
        )
        await callback.answer()
        return

    if action == "backup":
        await callback.answer("Собираю архив...")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for fname in ("users.json", "notes.json", "reminders.json", "stats.json", "limits.json"):
                fpath = os.path.join(DATA_DIR, fname)
                if os.path.exists(fpath):
                    zf.write(fpath, arcname=fname)
        buf.seek(0)
        date_tag = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d_%H-%M")
        doc = BufferedInputFile(buf.read(), filename=f"backup_{date_tag}.zip")
        await bot.send_document(
            chat_id=callback.from_user.id,
            document=doc,
            caption="💾 Резервная копия баз данных бота.",
        )


async def execute_broadcast(message: Message):
    users = read_json(USERS_FILE, [])
    sent = 0
    failed = 0
    status = await message.answer(f"⏳ Начинаю рассылку для {len(users)} пользователей...")

    for uid in users:
        try:
            await message.copy_to(chat_id=uid)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1

    await status.edit_text(
        f"✅ <b>Рассылка завершена!</b>\n\n"
        f"• Доставлено: <b>{sent}</b>\n"
        f"• Не доставлено (заблокировали бота): <b>{failed}</b>"
    )


# --- ОСНОВНЫЕ КОМАНДЫ, ГЕНЕРАЦИЯ ФОТО И ПРОГРЕСС ---


@dp.message(CommandStart())
async def cmd_start(message: Message):
    user_id = message.from_user.id
    register_user(user_id)
    user_chats.pop(message.chat.id, None)
    user_input_state.pop(user_id, None)
    user_exam_state.pop(user_id, None)

    current_key = user_modes.setdefault(user_id, DEFAULT_MODE)
    mode_title = MODES[current_key]["title"]

    welcome_text = (
        f"👋 <b>Привет! Я твой ИИ-репетитор 24/7</b> <i>(v{BOT_VERSION})</i>\n\n"
        "Помогу с домашкой, сочинениями, подготовкой к ВПР/ОГЭ, карточками и созданием картинок.\n\n"
        "<b>Возможности:</b>\n"
        "📸 <b>Фото, альбомы и PDF</b> — кидай сразу несколько страниц задачи или учебник\n"
        "🎨 <b>Генерация фото</b> — нарисую схему, иллюстрацию или картинку по описанию\n"
        "✍️ <b>Проверка сочинений</b> — разбор ошибок и примерная оценка\n"
        "📈 <b>Тренажёр ВПР/ОГЭ</b> — практика по всем предметам\n"
        "🧠 <b>Карточки, блокнот и PDF</b> — сохраняй разборы и скачивай шпаргалки\n"
        "📊 <b>Графики функций</b> — напиши <code>график y = x^2 - 4</code>\n\n"
        f"<blockquote>Активный режим: <b>{mode_title}</b></blockquote>"
    )
    markup = main_keyboard if message.chat.type == ChatType.PRIVATE else None
    await message.answer(welcome_text, reply_markup=markup)


@dp.message(Command("updates"))
async def cmd_updates(message: Message):
    register_user(message.from_user.id)
    await message.answer(
        f"🆕 <b>Обновление {BOT_VERSION}</b>\n\n<blockquote>{CHANGELOG}</blockquote>"
    )


@dp.message(Command("clear"))
@dp.message(F.text == "🔄 Новая тема")
async def cmd_clear(message: Message):
    user_id = message.from_user.id
    register_user(user_id)
    user_chats.pop(message.chat.id, None)
    user_input_state.pop(user_id, None)
    user_exam_state.pop(user_id, None)
    markup = main_keyboard if message.chat.type == ChatType.PRIVATE else None
    await message.answer(
        "🧹 <b>Контекст очищен.</b> Готов к новой задаче или предмету!",
        reply_markup=markup,
    )


@dp.message(F.text == "🎨 Генерация фото")
async def open_image_generator(message: Message):
    user_id = message.from_user.id
    register_user(user_id)
    user_input_state[user_id] = "awaiting_image_prompt"

    limit_hint = (
        "<i>У тебя безлимит администратора.</i>"
        if is_admin(user_id)
        else f"<i>Осталось генераций сегодня: <b>{max(0, DAILY_IMG_LIMIT - get_user_daily_usage(user_id)['img'])}</b> из {DAILY_IMG_LIMIT}.</i>"
    )

    await message.answer(
        "🎨 <b>Генерация изображений</b>\n\n"
        "Опиши, какую картинку, иллюстрацию или учебную схему нужно создать.\n"
        "<i>Например: «строение клетки растения», «древний Рим на закате» или «футуристичный спорткар».</i>\n\n"
        f"{limit_hint}"
    )


@dp.message(F.text == "🏆 Мой прогресс")
async def show_progress(message: Message):
    user_id = message.from_user.id
    register_user(user_id)
    all_stats = read_json(STATS_FILE, {})
    st = all_stats.get(
        str(user_id),
        {"questions": 0, "cards": 0, "exams": 0, "images": 0, "streak": 0, "last_active": "—"},
    )

    streak = st.get("streak", 0)
    fire = "🔥" * min(streak, 5) if streak > 0 else "❄️"

    if is_admin(user_id):
        quota_block = "👑 <b>Статус:</b> Администратор (безлимит)"
    else:
        usage = get_user_daily_usage(user_id)
        rem_text = max(0, DAILY_TEXT_LIMIT - usage["text"])
        rem_img = max(0, DAILY_IMG_LIMIT - usage["img"])
        quota_block = (
            f"🛡 <b>Лимиты на сегодня:</b>\n"
            f"• Запросов к ИИ: <b>{rem_text}</b> из {DAILY_TEXT_LIMIT}\n"
            f"• Генераций фото: <b>{rem_img}</b> из {DAILY_IMG_LIMIT}"
        )

    await message.answer(
        "🏆 <b>Твой учебный прогресс</b>\n\n"
        f"<blockquote>{fire} <b>Ударный режим:</b> {streak} дн. подряд</blockquote>\n\n"
        f"• 💬 Решено задач и вопросов: <b>{st.get('questions', 0)}</b>\n"
        f"• 📈 Заданий в тренажёре ВПР/ОГЭ: <b>{st.get('exams', 0)}</b>\n"
        f"• 🧠 Повторено карточек: <b>{st.get('cards', 0)}</b>\n"
        f"• 🎨 Создано изображений: <b>{st.get('images', 0)}</b>\n\n"
        f"{quota_block}"
    )


@dp.message(F.text == "🎛 Режим работы")
async def open_modes_menu(message: Message):
    user_id = message.from_user.id
    register_user(user_id)
    user_input_state.pop(user_id, None)
    current_key = user_modes.get(user_id, DEFAULT_MODE)

    modes_description = "\n".join(
        [f"• <b>{v['title']}</b> — <i>{v['desc']}</i>" for v in MODES.values()]
    )
    await message.answer(
        f"🎛 <b>Выбери режим работы бота:</b>\n\n{modes_description}",
        reply_markup=get_mode_inline_keyboard(current_key),
    )


# --- ТРЕНАЖЁР ВПР / ОГЭ ---


@dp.message(F.text == "📈 Тренажёр ВПР/ОГЭ")
async def open_exam_trainer(message: Message):
    user_id = message.from_user.id
    register_user(user_id)
    user_input_state.pop(user_id, None)
    await message.answer(
        "📈 <b>Тренажёр ВПР и ОГЭ (8–9 класс)</b>\n\n"
        "Выбери предмет — я выдам типовое задание, дождусь твоего ответа и разберу решение:",
        reply_markup=get_exam_subjects_keyboard(),
    )


@dp.callback_query(F.data.startswith("exam_sub:"))
async def start_exam_task(callback: CallbackQuery):
    user_id = callback.from_user.id
    allowed, reason = check_and_consume_quota(user_id, "text")
    if not allowed:
        await callback.answer("Лимит или пауза", show_alert=False)
        await callback.message.answer(reason)
        return

    sub_key = callback.data.split(":", 1)[1]
    subject_name = EXAM_SUBJECTS.get(sub_key, "Математика")

    user_exam_state[user_id] = {"subject": subject_name, "waiting_answer": True}
    await callback.answer(f"Генерирую задание: {subject_name}")

    prompt = (
        f"Ты — экзаменатор ВПР/ОГЭ по предмету «{subject_name}» для 8–9 класса. "
        "Составь ОДНО реальное типовое экзаменационное задание средней сложности. "
        "Оформи условие чётко с помощью <b> и <blockquote>, и попроси ученика написать свой ответ. "
        "Не пиши правильный ответ сейчас — дождись ответа ученика!"
    )
    chat = get_user_chat(callback.message.chat.id)
    task_text = await generate_with_typing(callback.message.chat.id, user_id, chat, prompt)
    await send_formatted_answer(
        callback.message.chat.id,
        f"📈 <b>Тренажёр • {subject_name}</b>\n\n{task_text}",
        with_actions=False,
    )


# --- КАРТОЧКИ ДЛЯ ЗАПОМИНАНИЯ ---


@dp.message(F.text == "🧠 Карточки")
async def open_flashcards_menu(message: Message):
    user_id = message.from_user.id
    register_user(user_id)
    user_input_state[user_id] = "awaiting_flashcards_topic"

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✨ Сделать по текущей теме чата", callback_data="fc:from_chat")]
        ]
    )
    await message.answer(
        "🧠 <b>Карточки для запоминания</b>\n\n"
        "Напиши тему, по которой нужно сделать карточки (например: <i>«Формулы сокращённого умножения»</i>, "
        "<i>«Даты правления Петра I»</i> или <i>«Неправильные глаголы английского»</i>), "
        "либо нажми кнопку ниже:",
        reply_markup=kb,
    )


async def generate_flashcards(chat_id: int, user_id: int, topic_prompt: str):
    allowed, reason = check_and_consume_quota(user_id, "text")
    if not allowed:
        await bot.send_message(chat_id, reason)
        return

    user_active_lock.add(user_id)
    stop_event = asyncio.Event()
    typing_task = asyncio.create_task(keep_typing(chat_id, stop_event))
    try:
        system_json_prompt = (
            "Создай набор из 5 учебных карточек для запоминания (вопрос/термин -> краткий точный ответ/определение). "
            "Верни ответ СТРОГО в формате JSON-массива без markdown-обёртки: "
            '[{"q": "вопрос или термин", "a": "ответ или определение"}]'
        )
        chat = get_user_chat(chat_id)
        response = await asyncio.to_thread(
            chat.send_message, f"{system_json_prompt}\n\nТема: {topic_prompt}"
        )
        raw = (response.text or "").strip()
        raw = re.sub(r"^```json\s*|\s*```$", "", raw).strip()
        cards = json.loads(raw)
        if not isinstance(cards, list) or not cards:
            raise ValueError("Пустой список карточек")
    except Exception as e:
        logging.error(f"Ошибка генерации карточек: {e}")
        await bot.send_message(
            chat_id,
            "⚠️ Не получилось собрать карточки по этой теме. Попробуй сформулировать тему короче.",
        )
        return
    finally:
        stop_event.set()
        await typing_task
        user_active_lock.discard(user_id)

    user_flashcards[user_id] = {"cards": cards, "index": 0}
    first = cards[0]
    await bot.send_message(
        chat_id,
        f"🧠 <b>Карточка 1 из {len(cards)}</b>\n\n"
        f"<blockquote><b>Вопрос:</b>\n{html.escape(first['q'])}</blockquote>",
        reply_markup=get_flashcard_keyboard(show_answer=False),
    )


@dp.callback_query(F.data == "fc:from_chat")
async def fc_from_current_chat(callback: CallbackQuery):
    user_id = callback.from_user.id
    user_input_state.pop(user_id, None)
    await callback.answer("Создаю карточки по теме чата...")
    await generate_flashcards(
        callback.message.chat.id,
        user_id,
        "Сделай карточки по теме, которую мы только что обсуждали в этом диалоге.",
    )


@dp.callback_query(F.data.startswith("fc:"))
async def handle_flashcard_callbacks(callback: CallbackQuery):
    user_id = callback.from_user.id
    action = callback.data.split(":", 1)[1]
    state = user_flashcards.get(user_id)

    if action == "stop" or not state:
        user_flashcards.pop(user_id, None)
        with suppress(Exception):
            await callback.message.edit_text("🧠 <b>Тренировка по карточкам завершена.</b>")
        await callback.answer()
        return

    cards = state["cards"]
    idx = state["index"]
    current_card = cards[idx]

    if action == "reveal":
        with suppress(Exception):
            await callback.message.edit_text(
                f"🧠 <b>Карточка {idx + 1} из {len(cards)}</b>\n\n"
                f"<b>Вопрос:</b> {html.escape(current_card['q'])}\n\n"
                f"<blockquote><b>Ответ:</b>\n{html.escape(current_card['a'])}</blockquote>",
                reply_markup=get_flashcard_keyboard(show_answer=True),
            )
        await callback.answer()
        return

    if action in ("know", "repeat"):
        update_user_stats(user_id, "cards", 1)
        if action == "repeat":
            cards.append(current_card)
        idx += 1
        if idx >= len(cards):
            user_flashcards.pop(user_id, None)
            with suppress(Exception):
                await callback.message.edit_text(
                    "🎉 <b>Отлично! Все карточки пройдены!</b>\n"
                    "Можешь запустить новую тему через кнопку «🧠 Карточки»."
                )
            await callback.answer("Готово!")
            return

        state["index"] = idx
        next_card = cards[idx]
        with suppress(Exception):
            await callback.message.edit_text(
                f"🧠 <b>Карточка {idx + 1} из {len(cards)}</b>\n\n"
                f"<blockquote><b>Вопрос:</b>\n{html.escape(next_card['q'])}</blockquote>",
                reply_markup=get_flashcard_keyboard(show_answer=False),
            )
        await callback.answer()


# --- БЛОКНОТ / ИЗБРАННОЕ ---


@dp.message(F.text == "📚 Мой блокнот")
async def open_notebook(message: Message):
    user_id = str(message.from_user.id)
    register_user(message.from_user.id)
    all_notes = read_json(NOTES_FILE, {})
    notes = all_notes.get(user_id, [])

    if not notes:
        await message.answer(
            "📚 <b>Твой блокнот пока пуст.</b>\n\n"
            "Нажимай кнопку <b>«📌 В блокнот»</b> под любым важным ответом бота, чтобы сохранять шпаргалки и разборы."
        )
        return

    lines = [f"📚 <b>Сохранённые записи ({len(notes)}):</b>\n"]
    buttons = []
    for i, note in enumerate(notes[-10:], start=1):
        preview = re.sub(r"<[^>]+>", "", note["text"]).replace("\n", " ")[:45]
        lines.append(f"{i}. <b>[{note['date']}]</b> {html.escape(preview)}...")
        buttons.append(
            [
                InlineKeyboardButton(text=f"📖 Открыть #{i}", callback_data=f"note_view:{i - 1}"),
                InlineKeyboardButton(text="🗑", callback_data=f"note_del:{i - 1}"),
            ]
        )

    await message.answer(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(F.data.startswith("note_view:"))
async def view_note(callback: CallbackQuery):
    user_id = str(callback.from_user.id)
    idx = int(callback.data.split(":", 1)[1])
    notes = read_json(NOTES_FILE, {}).get(user_id, [])[-10:]

    if 0 <= idx < len(notes):
        note = notes[idx]
        await callback.message.answer(
            f"📌 <b>Запись от {note['date']}</b>\n\n{note['text'][:3900]}"
        )
    await callback.answer()


@dp.callback_query(F.data.startswith("note_del:"))
async def delete_note(callback: CallbackQuery):
    user_id = str(callback.from_user.id)
    idx = int(callback.data.split(":", 1)[1])
    all_notes = read_json(NOTES_FILE, {})
    notes = all_notes.get(user_id, [])

    if 0 <= idx < len(notes):
        notes.pop(idx)
        all_notes[user_id] = notes
        write_json(NOTES_FILE, all_notes)
        await callback.answer("Запись удалена")
        with suppress(Exception):
            await callback.message.edit_text("🗑 <b>Запись удалена.</b> Нажми «📚 Мой блокнот», чтобы обновить список.")
    else:
        await callback.answer()


# --- НАПОМИНАНИЯ ---


@dp.message(F.text == "⏰ Напоминания")
async def open_reminders_menu(message: Message):
    user_id = message.from_user.id
    register_user(user_id)
    user_input_state[user_id] = "awaiting_reminder"

    reminders = [r for r in read_json(REMINDERS_FILE, []) if r["user_id"] == user_id]
    active_block = ""
    if reminders:
        items = []
        for r in reminders:
            dt_str = datetime.fromtimestamp(r["due_ts"], tz=LOCAL_TZ).strftime("%d.%m в %H:%M")
            items.append(f"• <b>{dt_str}</b> — {html.escape(r['text'])}")
        active_block = "\n\n<b>Активные напоминания:</b>\n" + "\n".join(items)

    await message.answer(
        "⏰ <b>Напоминания об учёбе</b>\n\n"
        "Напиши, о чём и когда напомнить, обычными словами.\n"
        "<i>Примеры: «через 45 минут сделать геометрию» или «завтра в 16:30 повторить параграф по биологии».</i>"
        f"{active_block}"
    )


async def parse_and_save_reminder(message: Message):
    user_id = message.from_user.id
    allowed, reason = check_and_consume_quota(user_id, "text")
    if not allowed:
        await message.answer(reason)
        return

    now_local = datetime.now(LOCAL_TZ)
    now_str = now_local.strftime("%Y-%m-%d %H:%M:%S")

    prompt = (
        f"Текущее локальное время пользователя: {now_str} (часовой пояс UTC+{TZ_OFFSET}). "
        f"Пользователь написал запрос на напоминание: «{message.text}». "
        "Вычисли точное время срабатывания и суть задачи. "
        'Верни ответ СТРОГО в JSON без markdown: {"datetime": "YYYY-MM-DD HH:MM", "task": "текст задачи"}'
    )
    try:
        response = await asyncio.to_thread(
            client.models.generate_content,
            model="gemini-3.5-flash-lite",
            contents=prompt,
        )
        raw = re.sub(r"^```json\s*|\s*```$", "", (response.text or "").strip()).strip()
        parsed = json.loads(raw)
        target_dt = datetime.strptime(parsed["datetime"], "%Y-%m-%d %H:%M").replace(tzinfo=LOCAL_TZ)
        due_ts = int(target_dt.timestamp())

        if due_ts <= int(time.time()):
            await message.answer("⚠️ Это время уже прошло. Укажи время в будущем!")
            return

        reminders = read_json(REMINDERS_FILE, [])
        reminders.append(
            {
                "user_id": user_id,
                "due_ts": due_ts,
                "text": parsed["task"],
            }
        )
        write_json(REMINDERS_FILE, reminders)
        user_input_state.pop(user_id, None)

        pretty_time = target_dt.strftime("%d.%m.%Y в %H:%M")
        await message.answer(
            f"✅ <b>Напоминание установлено!</b>\n\n"
            f"<blockquote>🕒 <b>Когда:</b> {pretty_time}\n📝 <b>Задача:</b> {html.escape(parsed['task'])}</blockquote>",
            reply_markup=main_keyboard,
        )
    except Exception as e:
        logging.error(f"Ошибка разбора напоминания: {e}")
        await message.answer(
            "⚠️ Не получилось распознать время. Попробуй написать точнее, например: <i>«через 1 час сделать русский»</i>."
        )


# --- ИНЛАЙН-КНОПКИ ПОД ОТВЕТАМИ И ВЫБОР РЕЖИМА ---


@dp.callback_query(F.data.startswith("mode:"))
async def callback_switch_mode(callback: CallbackQuery):
    user_id = callback.from_user.id
    mode_key = callback.data.split(":", 1)[1]

    if mode_key not in MODES:
        await callback.answer("Неизвестный режим")
        return

    user_modes[user_id] = mode_key
    mode_info = MODES[mode_key]

    with suppress(Exception):
        await callback.message.edit_text(
            f"✅ <b>Режим переключён!</b>\n\n"
            f"<blockquote><b>{mode_info['title']}</b>\n<i>{mode_info['desc']}</i></blockquote>",
            reply_markup=get_mode_inline_keyboard(mode_key),
        )
    await callback.answer(f"Выбрано: {mode_info['title']}")


@dp.callback_query(F.data.startswith("act:"))
async def callback_quick_action(callback: CallbackQuery):
    user_id = callback.from_user.id
    chat_id = callback.message.chat.id
    register_user(user_id)
    action = callback.data.split(":", 1)[1]

    if action == "save_note":
        raw_html = callback.message.html_text or callback.message.text or ""
        all_notes = read_json(NOTES_FILE, {})
        user_notes = all_notes.setdefault(str(user_id), [])
        user_notes.append(
            {
                "date": datetime.now(LOCAL_TZ).strftime("%d.%m %H:%M"),
                "text": raw_html,
            }
        )
        write_json(NOTES_FILE, all_notes)
        await callback.answer("📌 Сохранено в «Мой блокнот»!", show_alert=False)
        return

    if action == "pdf":
        plain_text = callback.message.text or ""
        if not plain_text:
            await callback.answer("Нет текста для PDF")
            return
        await callback.answer("📄 Собираю PDF-файл...")
        try:
            pdf_bytes = await asyncio.to_thread(generate_pdf_bytes, plain_text)
            date_tag = datetime.now(LOCAL_TZ).strftime("%d-%m_%H-%M")
            pdf_file = BufferedInputFile(pdf_bytes, filename=f"shpargalka_{date_tag}.pdf")
            await bot.send_document(
                chat_id=chat_id,
                document=pdf_file,
                caption="📄 <b>Готовая PDF-шпаргалка</b> — удобно сохранить или распечатать.",
            )
        except Exception as e:
            logging.error(f"Ошибка генерации PDF: {e}")
            await bot.send_message(chat_id, "⚠️ Не удалось создать PDF-файл.")
        return

    if action == "tts":
        plain_text = callback.message.text or ""
        if not plain_text:
            await callback.answer("Нечего озвучивать")
            return
        await callback.answer("🎙 Записываю голосовое...")

        stop_event = asyncio.Event()
        voice_task = asyncio.create_task(
            keep_typing(chat_id, stop_event, action=ChatAction.RECORD_VOICE)
        )
        try:
            clean_for_speech = re.sub(r"[•#*_`<>]", " ", plain_text)[:1500]
            cyrillic_count = len(re.findall(r"[а-яА-ЯёЁ]", clean_for_speech))
            lang = "ru" if cyrillic_count > 10 else "en"

            def synthesize():
                buf = io.BytesIO()
                tts = gTTS(text=clean_for_speech, lang=lang)
                tts.write_to_fp(buf)
                buf.seek(0)
                return buf.read()

            audio_bytes = await asyncio.to_thread(synthesize)
            voice_file = BufferedInputFile(audio_bytes, filename="answer.mp3")
            await bot.send_voice(chat_id=chat_id, voice=voice_file, caption="🔊 Озвучка ответа")
        except Exception as e:
            logging.error(f"Ошибка TTS: {e}")
            await bot.send_message(chat_id, "⚠️ Не удалось озвучить этот текст.")
        finally:
            stop_event.set()
            await voice_task
        return

    allowed, reason = check_and_consume_quota(user_id, "text")
    if not allowed:
        await callback.answer("Лимит или пауза", show_alert=False)
        await bot.send_message(chat_id, reason)
        return

    action_prompts = {
        "simpler": (
            "Объясни свой предыдущий ответ ещё проще — как для друга, на пальцах и с коротким примером из жизни, "
            "без сложных терминов."
        ),
        "similar": (
            "Придумай одну похожую задачу по этой же теме с другими числами/условием и сразу разбери её "
            "по шагам, выделив ответ в <blockquote>."
        ),
        "quiz": (
            "Составь небольшой тест из 3 вопросов по теме нашего разговора для самопроверки. "
            "Правильные ответы спрячь в самом конце под спойлер <tg-spoiler>...</tg-spoiler>."
        ),
    }

    prompt_text = action_prompts.get(action)
    if not prompt_text:
        await callback.answer()
        return

    await callback.answer("Готовлю ответ...")
    try:
        chat = get_user_chat(chat_id)
        answer_text = await generate_with_typing(chat_id, user_id, chat, prompt_text)
        await send_formatted_answer(chat_id, answer_text, with_actions=True)
    except Exception as e:
        logging.error(f"Ошибка в быстром действии {action}: {e}")
        await callback.message.answer(
            "⚠️ Не получилось выполнить действие. Нажми «🔄 Новая тема» и повторить."
        )


# --- ОБРАБОТЧИКИ КОНТЕНТА (АЛЬБОМЫ ФОТО, ОДИНОЧНЫЕ ФОТО, PDF, ГОЛОС, ТЕКСТ) ---


async def process_media_group(group_id: str):
    await asyncio.sleep(1.5)
    entry = media_group_buffer.pop(group_id, None)
    if not entry:
        return

    messages: list[Message] = sorted(entry["messages"], key=lambda m: m.message_id)
    first_msg = messages[0]
    user_id = first_msg.from_user.id
    chat_id = first_msg.chat.id

    if not any(should_respond_in_group(m) for m in messages):
        return

    register_user(user_id)
    allowed, reason = check_and_consume_quota(user_id, "text")
    if not allowed:
        await first_msg.answer(reason)
        return

    update_user_stats(user_id, "questions", 1)

    try:
        images = []
        raw_caption = ""
        for msg in messages:
            if msg.caption and not raw_caption:
                raw_caption = strip_bot_mention(msg.caption)
            photo = msg.photo[-1]
            file_info = await bot.get_file(photo.file_id)
            photo_bytes = await bot.download_file(file_info.file_path)
            images.append(Image.open(io.BytesIO(photo_bytes.read())))

        caption_text = raw_caption or f"Разбери все задания на этих {len(images)} фотографиях по порядку."
        prompt = build_prompt_with_mode(user_id, caption_text)
        chat = get_user_chat(chat_id)

        answer_text = await generate_with_typing(chat_id, user_id, chat, [*images, prompt])
        await send_formatted_answer(chat_id, answer_text)
    except Exception as e:
        logging.error(f"Ошибка при обработке альбома фото: {e}")
        await first_msg.answer(
            "⚠️ Не получилось разобрать альбом фотографий. Попробуй отправить по 1–2 снимка."
        )


@dp.message(F.photo)
async def handle_photo(message: Message):
    if is_admin(message.from_user.id) and user_input_state.get(message.from_user.id) == "awaiting_broadcast":
        user_input_state.pop(message.from_user.id, None)
        await execute_broadcast(message)
        return

    if message.media_group_id:
        gid = str(message.media_group_id)
        if gid not in media_group_buffer:
            media_group_buffer[gid] = {"messages": [message]}
            asyncio.create_task(process_media_group(gid))
        else:
            media_group_buffer[gid]["messages"].append(message)
        return

    if not should_respond_in_group(message):
        return

    user_id = message.from_user.id
    register_user(user_id)
    allowed, reason = check_and_consume_quota(user_id, "text")
    if not allowed:
        await message.answer(reason)
        return

    update_user_stats(user_id, "questions", 1)

    try:
        photo = message.photo[-1]
        file_info = await bot.get_file(photo.file_id)
        photo_bytes = await bot.download_file(file_info.file_path)
        image = Image.open(io.BytesIO(photo_bytes.read()))

        raw_caption = strip_bot_mention(message.caption or "") or "Разбери задание на этом фото."
        prompt = build_prompt_with_mode(user_id, raw_caption)
        chat = get_user_chat(message.chat.id)

        answer_text = await generate_with_typing(message.chat.id, user_id, chat, [image, prompt])
        await send_formatted_answer(message.chat.id, answer_text)
    except Exception as e:
        logging.error(f"Ошибка при обработке фото: {e}")
        await message.answer(
            "⚠️ Не получилось разобрать фото. Попробуй сделать снимок чётче или нажать «🔄 Новая тема»."
        )


@dp.message(F.document)
async def handle_document(message: Message):
    if not should_respond_in_group(message):
        return

    user_id = message.from_user.id
    register_user(user_id)
    doc = message.document
    mime_type = doc.mime_type or ""

    if not (mime_type == "application/pdf" or mime_type.startswith("image/")):
        await message.answer(
            "Пока я умею читать только <b>PDF-файлы</b> и <b>изображения</b> (JPG, PNG)."
        )
        return

    allowed, reason = check_and_consume_quota(user_id, "text")
    if not allowed:
        await message.answer(reason)
        return

    update_user_stats(user_id, "questions", 1)

    try:
        file_info = await bot.get_file(doc.file_id)
        downloaded = await bot.download_file(file_info.file_path)
        file_bytes = downloaded.read()

        file_part = types.Part.from_bytes(data=file_bytes, mime_type=mime_type)
        raw_caption = (
            strip_bot_mention(message.caption or "")
            or "Изучи этот документ и помоги разобраться с заданиями в нём."
        )
        prompt = build_prompt_with_mode(user_id, raw_caption)

        chat = get_user_chat(message.chat.id)
        answer_text = await generate_with_typing(message.chat.id, user_id, chat, [file_part, prompt])
        await send_formatted_answer(message.chat.id, answer_text)
    except Exception as e:
        logging.error(f"Ошибка при обработке документа: {e}")
        await message.answer(
            "⚠️ Не удалось обработать документ. Возможно, файл слишком большой или повреждён."
        )


@dp.message(F.voice)
async def handle_voice(message: Message):
    if not should_respond_in_group(message):
        return

    user_id = message.from_user.id
    register_user(user_id)
    allowed, reason = check_and_consume_quota(user_id, "text")
    if not allowed:
        await message.answer(reason)
        return

    update_user_stats(user_id, "questions", 1)

    try:
        file_info = await bot.get_file(message.voice.file_id)
        downloaded = await bot.download_file(file_info.file_path)
        audio_bytes = downloaded.read()

        audio_part = types.Part.from_bytes(data=audio_bytes, mime_type="audio/ogg")
        prompt = build_prompt_with_mode(
            user_id,
            "Прослушай голосовое сообщение ученика и ответь на его вопрос или помоги с задачей.",
        )

        chat = get_user_chat(message.chat.id)
        answer_text = await generate_with_typing(message.chat.id, user_id, chat, [audio_part, prompt])
        await send_formatted_answer(message.chat.id, answer_text)
    except Exception as e:
        logging.error(f"Ошибка при обработке голосового: {e}")
        await message.answer(
            "⚠️ Не получилось распознать голосовое сообщение. Попробуй записать ещё раз или написать текстом."
        )


@dp.message(F.text)
async def handle_text(message: Message):
    user_id = message.from_user.id
    register_user(user_id)

    # 1. Админская рассылка
    if is_admin(user_id) and user_input_state.get(user_id) == "awaiting_broadcast":
        user_input_state.pop(user_id, None)
        await execute_broadcast(message)
        return

    # 2. Фильтр групповых чатов
    if not should_respond_in_group(message):
        return

    text = strip_bot_mention(message.text)
    if not text:
        return

    # 3. Специальные состояния ввода
    input_mode = user_input_state.get(user_id)
    if input_mode == "awaiting_image_prompt":
        user_input_state.pop(user_id, None)
        await generate_and_send_image(message.chat.id, user_id, text)
        return

    if input_mode == "awaiting_flashcards_topic":
        user_input_state.pop(user_id, None)
        await generate_flashcards(message.chat.id, user_id, text)
        return

    if input_mode == "awaiting_reminder":
        await parse_and_save_reminder(message)
        return

    # 4. Быстрая команда генерации картинки текстом
    img_match = re.match(
        r"^(?:нарисуй|сгенерируй(?:\s+(?:фото|картинку|изображение))?|сделай\s+(?:фото|картинку))\s+(.+)$",
        text,
        flags=re.IGNORECASE,
    )
    if img_match:
        img_prompt = img_match.group(1).strip()
        await generate_and_send_image(message.chat.id, user_id, img_prompt)
        return

    # 5. Построение графика функции
    graph_match = re.match(r"^(?:построй\s+)?график\s+(?:функции\s+)?(.+)$", text, flags=re.IGNORECASE)
    if graph_match:
        formula = graph_match.group(1).strip()
        plot_bytes = await asyncio.to_thread(render_function_plot, formula)
        if plot_bytes:
            photo_file = BufferedInputFile(plot_bytes, filename="graph.png")
            await message.answer_photo(
                photo=photo_file,
                caption=f"📊 <b>График функции:</b> <code>{html.escape(formula)}</code>",
            )
            allowed, _ = check_and_consume_quota(user_id, "text")
            if allowed:
                update_user_stats(user_id, "questions", 1)
                chat = get_user_chat(message.chat.id)
                analysis = await generate_with_typing(
                    message.chat.id,
                    user_id,
                    chat,
                    f"Кратко опиши свойства функции {formula}: область определения, нули функции, вершину или асимптоты.",
                )
                await send_formatted_answer(message.chat.id, analysis)
            return

    # 6. Ответ на задание из тренажёра ВПР/ОГЭ
    exam_state = user_exam_state.get(user_id)
    if exam_state and exam_state.get("waiting_answer"):
        allowed, reason = check_and_consume_quota(user_id, "text")
        if not allowed:
            await message.answer(reason)
            return

        exam_state["waiting_answer"] = False
        update_user_stats(user_id, "exams", 1)
        sub_name = exam_state["subject"]
        chat = get_user_chat(message.chat.id)
        check_prompt = (
            f"Ученик прислал ответ на задание тренажёра ВПР/ОГЭ ({sub_name}): «{text}». "
            "Проверь его ответ, похвали если верно, или разбери решение по шагам и выдели правильный ответ в <blockquote>."
        )
        answer_text = await generate_with_typing(message.chat.id, user_id, chat, check_prompt)
        next_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="➡️ Следующее задание",
                        callback_data=f"exam_sub:{next((k for k, v in EXAM_SUBJECTS.items() if v == sub_name), 'math')}",
                    ),
                    InlineKeyboardButton(text="📌 В блокнот", callback_data="act:save_note"),
                ]
            ]
        )
        await send_formatted_answer(message.chat.id, answer_text, custom_markup=next_kb)
        return

    # 7. Обычный учебный запрос
    allowed, reason = check_and_consume_quota(user_id, "text")
    if not allowed:
        await message.answer(reason)
        return

    update_user_stats(user_id, "questions", 1)
    try:
        prompt = build_prompt_with_mode(user_id, text)
        chat = get_user_chat(message.chat.id)

        answer_text = await generate_with_typing(message.chat.id, user_id, chat, prompt)
        await send_formatted_answer(message.chat.id, answer_text)
    except Exception as e:
        logging.error(f"Ошибка при обработке текста: {e}")
        await message.answer(
            "⚠️ Произошла ошибка. Попробуй нажать «🔄 Новая тема» и повторить запрос."
        )


async def main():
    global BOT_USERNAME
    logging.basicConfig(level=logging.INFO)
    me = await bot.get_me()
    BOT_USERNAME = me.username or ""

    asyncio.create_task(reminders_worker())
    await notify_all_on_update()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
