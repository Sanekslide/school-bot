import os
import json
import asyncio
import html
import io
import logging
from contextlib import suppress
from PIL import Image
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode, ChatAction
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message,
    CallbackQuery,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from google import genai
from google.genai import types

# Ключи из переменных окружения BotHost
TELEGRAM_TOKEN = os.getenv("BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
ADMIN_ID = os.getenv("ADMIN_ID")

# Постоянное хранилище BotHost (не стирается при перезапусках)
DATA_DIR = os.getenv("DATA_DIR", "/app/data")
os.makedirs(DATA_DIR, exist_ok=True)

USERS_FILE = os.path.join(DATA_DIR, "users.json")
VERSION_FILE = os.path.join(DATA_DIR, "last_version.txt")

# --- БЛОК ОБНОВЛЕНИЙ ---
BOT_VERSION = "2.1"
CHANGELOG = (
    "• <b>Новый интерфейс:</b> компактная панель внизу и быстрые кнопки под каждым ответом "
    "(«Объясни проще», «Похожая задача», «Проверить себя»).\n"
    "• <b>Карточки и спойлеры:</b> итоговые ответы выделяются в аккуратные рамки, а ответы "
    "в тестах скрыты под спойлером.\n"
    "• <b>Живой статус:</b> вместо лишних сообщений «Думаю...» бот показывает статус «печатает...» "
    "и сразу присылает готовый разбор."
)
# -----------------------

client = genai.Client(api_key=GEMINI_API_KEY)
bot = Bot(
    token=TELEGRAM_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher()

user_chats = {}
user_modes = {}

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

# Компактная нижняя клавиатура
main_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(text="🎛 Режим работы"),
            KeyboardButton(text="🔄 Новая тема"),
        ]
    ],
    resize_keyboard=True,
)


def get_mode_inline_keyboard(current_key: str) -> InlineKeyboardMarkup:
    """Инлайн-меню выбора режима работы."""
    buttons = []
    for key, info in MODES.items():
        prefix = "✅ " if key == current_key else ""
        buttons.append(
            [InlineKeyboardButton(text=f"{prefix}{info['title']}", callback_data=f"mode:{key}")]
        )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_answer_actions_keyboard() -> InlineKeyboardMarkup:
    """Инлайн-кнопки быстрых действий под каждым ответом бота."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="💡 Объясни проще", callback_data="act:simpler"),
                InlineKeyboardButton(text="🎯 Похожая задача", callback_data="act:similar"),
            ],
            [
                InlineKeyboardButton(text="✅ Проверить себя (мини-тест)", callback_data="act:quiz"),
            ],
        ]
    )


def load_users() -> set:
    if os.path.exists(USERS_FILE):
        try:
            with open(USERS_FILE, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except Exception as e:
            logging.error(f"Ошибка чтения users.json: {e}")
    return set()


def save_users(users: set):
    try:
        with open(USERS_FILE, "w", encoding="utf-8") as f:
            json.dump(list(users), f)
    except Exception as e:
        logging.error(f"Ошибка сохранения users.json: {e}")


def register_user(user_id: int):
    users = load_users()
    if user_id not in users:
        users.add(user_id)
        save_users(users)


def get_user_chat(user_id: int):
    if user_id not in user_chats:
        user_chats[user_id] = client.chats.create(
            model="gemini-3.5-flash-lite",
            config=types.GenerateContentConfig(
                system_instruction=BASE_SYSTEM_PROMPT,
            ),
        )
    return user_chats[user_id]


def build_prompt_with_mode(user_id: int, text: str) -> str:
    mode_key = user_modes.get(user_id, DEFAULT_MODE)
    mode_instruction = MODES[mode_key]["prompt"]
    return f"[{mode_instruction}]\n\nЗапрос ученика: {text}"


async def keep_typing(chat_id: int, stop_event: asyncio.Event):
    """Поддерживает статус 'печатает...' в шапке чата, пока нейросеть готовит ответ."""
    while not stop_event.is_set():
        with suppress(Exception):
            await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=4.0)
        except asyncio.TimeoutError:
            continue


async def generate_with_typing(chat_id: int, chat, content):
    """Выполняет запрос к Gemini с индикатором 'печатает...'."""
    stop_event = asyncio.Event()
    typing_task = asyncio.create_task(keep_typing(chat_id, stop_event))
    try:
        response = await asyncio.to_thread(chat.send_message, content)
        return response.text or "Не удалось сформировать ответ."
    finally:
        stop_event.set()
        await typing_task


async def send_formatted_answer(chat_id: int, text: str, with_actions: bool = True):
    """Отправляет красиво оформленный ответ с инлайн-кнопками."""
    markup = get_answer_actions_keyboard() if with_actions else None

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


async def notify_all_on_update():
    """Рассылает всем пользователям сообщение об обновлении при смене BOT_VERSION."""
    saved_version = ""
    if os.path.exists(VERSION_FILE):
        with open(VERSION_FILE, "r", encoding="utf-8") as f:
            saved_version = f.read().strip()

    if saved_version == BOT_VERSION:
        return

    users = load_users()
    if ADMIN_ID:
        users.add(int(ADMIN_ID))
        save_users(users)

    text = (
        f"✨ <b>Бот обновился до версии {BOT_VERSION}!</b>\n\n"
        f"<blockquote><b>Что нового:</b>\n{CHANGELOG}</blockquote>\n\n"
        "<i>Нажми /start, чтобы обновить панель управления внизу.</i>"
    )

    active_users = set()
    for uid in users:
        try:
            await bot.send_message(chat_id=uid, text=text, reply_markup=main_keyboard)
            active_users.add(uid)
            await asyncio.sleep(0.05)
        except Exception as e:
            logging.warning(f"Не удалось отправить пользователю {uid}: {e}")

    save_users(active_users)
    with open(VERSION_FILE, "w", encoding="utf-8") as f:
        f.write(BOT_VERSION)


# --- ОБРАБОТЧИКИ КОМАНД И МЕНЮ ---


@dp.message(CommandStart())
async def cmd_start(message: Message):
    user_id = message.from_user.id
    register_user(user_id)
    user_chats.pop(user_id, None)
    current_key = user_modes.setdefault(user_id, DEFAULT_MODE)
    mode_title = MODES[current_key]["title"]

    welcome_text = (
        f"👋 <b>Привет! Я твой ИИ-репетитор 24/7</b> <i>(v{BOT_VERSION})</i>\n\n"
        "Помогу разобраться с любой темой и домашкой по всем предметам 8 класса.\n\n"
        "<b>Что можно отправлять:</b>\n"
        "📸 <b>Фото и скриншоты</b> — задачи из учебника или фото тетради\n"
        "📄 <b>PDF и документы</b> — параграфы, конспекты и варианты тестов\n"
        "🎙 <b>Голосовые</b> — просто надиктуй вопрос в микрофон\n"
        "💬 <b>Текст</b> — условие примера, правило или код\n\n"
        f"<blockquote>Активный режим: <b>{mode_title}</b></blockquote>"
    )
    await message.answer(welcome_text, reply_markup=main_keyboard)


@dp.message(Command("updates"))
async def cmd_updates(message: Message):
    register_user(message.from_user.id)
    await message.answer(
        f"🆕 <b>Обновление {BOT_VERSION}</b>\n\n<blockquote>{CHANGELOG}</blockquote>",
        reply_markup=main_keyboard,
    )


@dp.message(Command("users"))
async def cmd_users(message: Message):
    if ADMIN_ID and str(message.from_user.id) == str(ADMIN_ID):
        users = load_users()
        await message.answer(f"👥 Пользователей в базе: <b>{len(users)}</b>")


@dp.message(Command("clear"))
@dp.message(F.text == "🔄 Новая тема")
async def cmd_clear(message: Message):
    register_user(message.from_user.id)
    user_chats.pop(message.from_user.id, None)
    await message.answer(
        "🧹 <b>Контекст очищен.</b> Можем переходить к новому предмету или задаче!",
        reply_markup=main_keyboard,
    )


@dp.message(F.text == "🎛 Режим работы")
async def open_modes_menu(message: Message):
    user_id = message.from_user.id
    register_user(user_id)
    current_key = user_modes.get(user_id, DEFAULT_MODE)

    modes_description = "\n".join(
        [f"• <b>{v['title']}</b> — <i>{v['desc']}</i>" for v in MODES.values()]
    )
    await message.answer(
        f"🎛 <b>Выбери режим работы бота:</b>\n\n{modes_description}",
        reply_markup=get_mode_inline_keyboard(current_key),
    )


# --- ОБРАБОТЧИКИ ИНЛАЙН-КНОПОК ---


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
    register_user(user_id)
    action = callback.data.split(":", 1)[1]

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
        chat = get_user_chat(user_id)
        answer_text = await generate_with_typing(callback.message.chat.id, chat, prompt_text)
        await send_formatted_answer(callback.message.chat.id, answer_text, with_actions=True)
    except Exception as e:
        logging.error(f"Ошибка в быстром действии {action}: {e}")
        await callback.message.answer(
            "Не получилось выполнить действие. Попробуй нажать «🔄 Новая тема» и повторить."
        )


# --- ОБРАБОТЧИКИ КОНТЕНТА (ФОТО, PDF, ГОЛОС, ТЕКСТ) ---


@dp.message(F.photo)
async def handle_photo(message: Message):
    user_id = message.from_user.id
    register_user(user_id)

    try:
        photo = message.photo[-1]
        file_info = await bot.get_file(photo.file_id)
        photo_bytes = await bot.download_file(file_info.file_path)
        image = Image.open(io.BytesIO(photo_bytes.read()))

        raw_caption = message.caption or "Разбери задание на этом фото."
        prompt = build_prompt_with_mode(user_id, raw_caption)
        chat = get_user_chat(user_id)

        answer_text = await generate_with_typing(message.chat.id, chat, [image, prompt])
        await send_formatted_answer(message.chat.id, answer_text)

    except Exception as e:
        logging.error(f"Ошибка при обработке фото: {e}")
        await message.answer(
            "⚠️ Не получилось разобрать фото. Попробуй сделать снимок чётче или нажать «🔄 Новая тема»."
        )


@dp.message(F.document)
async def handle_document(message: Message):
    user_id = message.from_user.id
    register_user(user_id)
    doc = message.document
    mime_type = doc.mime_type or ""

    if not (mime_type == "application/pdf" or mime_type.startswith("image/")):
        await message.answer(
            "Пока я умею читать только <b>PDF-файлы</b> и <b>изображения</b> (JPG, PNG)."
        )
        return

    try:
        file_info = await bot.get_file(doc.file_id)
        downloaded = await bot.download_file(file_info.file_path)
        file_bytes = downloaded.read()

        file_part = types.Part.from_bytes(data=file_bytes, mime_type=mime_type)
        raw_caption = message.caption or "Изучи этот документ и помоги разобраться с заданиями в нём."
        prompt = build_prompt_with_mode(user_id, raw_caption)

        chat = get_user_chat(user_id)
        answer_text = await generate_with_typing(message.chat.id, chat, [file_part, prompt])
        await send_formatted_answer(message.chat.id, answer_text)

    except Exception as e:
        logging.error(f"Ошибка при обработке документа: {e}")
        await message.answer(
            "⚠️ Не удалось обработать документ. Возможно, файл слишком большой или повреждён."
        )


@dp.message(F.voice)
async def handle_voice(message: Message):
    user_id = message.from_user.id
    register_user(user_id)

    try:
        file_info = await bot.get_file(message.voice.file_id)
        downloaded = await bot.download_file(file_info.file_path)
        audio_bytes = downloaded.read()

        audio_part = types.Part.from_bytes(data=audio_bytes, mime_type="audio/ogg")
        prompt = build_prompt_with_mode(
            user_id,
            "Прослушай голосовое сообщение ученика и ответь на его вопрос или помоги с задачей.",
        )

        chat = get_user_chat(user_id)
        answer_text = await generate_with_typing(message.chat.id, chat, [audio_part, prompt])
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

    try:
        prompt = build_prompt_with_mode(user_id, message.text)
        chat = get_user_chat(user_id)

        answer_text = await generate_with_typing(message.chat.id, chat, prompt)
        await send_formatted_answer(message.chat.id, answer_text)

    except Exception as e:
        logging.error(f"Ошибка при обработке текста: {e}")
        await message.answer(
            "⚠️ Произошла ошибка. Попробуй нажать «🔄 Новая тема» и повторить запрос."
        )


async def main():
    logging.basicConfig(level=logging.INFO)
    await notify_all_on_update()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
