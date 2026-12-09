import os
import json
import asyncio
import html
import io
import logging
from PIL import Image
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton
from google import genai
from google.genai import types

# Ключи из переменных окружения BotHost
TELEGRAM_TOKEN = os.getenv("BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
ADMIN_ID = os.getenv("ADMIN_ID")

# Папка на BotHost, которая сохраняется между перезапусками
DATA_DIR = os.getenv("DATA_DIR", "/app/data")
os.makedirs(DATA_DIR, exist_ok=True)

USERS_FILE = os.path.join(DATA_DIR, "users.json")
VERSION_FILE = os.path.join(DATA_DIR, "last_version.txt")

# --- БЛОК ОБНОВЛЕНИЙ (меняй версию и список при каждом апдейте) ---
BOT_VERSION = "2.0"
CHANGELOG = (
    "• <b>Голосовые сообщения:</b> теперь можно надиктовать вопрос в микрофон.\n"
    "• <b>PDF и документы:</b> бот читает учебники, конспекты и фото без сжатия.\n"
    "• <b>Режимы в меню:</b> «Подробный разбор», «Только ответ», «Проверь решение» и «Мини-тест».\n"
    "• <b>Красивое оформление:</b> формулы и термины выделяются жирным шрифтом и блоками кода."
)
# ------------------------------------------------------------------

client = genai.Client(api_key=GEMINI_API_KEY)
bot = Bot(
    token=TELEGRAM_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher()

user_chats = {}
user_modes = {}

MODES = {
    "📚 Подробный разбор": (
        "Режим ПОДРОБНОГО РАЗБОРА: объясняй решение шаг за шагом простым и понятным языком, "
        "раскрывай логику действий и в конце четко выделяй итоговый ответ."
    ),
    "⚡ Только ответ": (
        "Режим КРАТКОГО ОТВЕТА: дай максимально сжатый и точный ответ без длинных вступлений "
        "и лишней теории — только суть, ключевая формула или итоговое число."
    ),
    "📝 Проверь решение": (
        "Режим ПРОВЕРКИ: пользователь прислал свое решение или черновик. Не просто выдавай готовый ответ, "
        "а внимательно проверь каждый шаг, похвали за верные действия, укажи на конкретную ошибку (если она есть) "
        "и подскажи, как довести решение до правильного результата."
    ),
    "🎯 Мини-тест": (
        "Режим ПРОВЕРКИ ЗНАНИЙ: на основе текущей темы или присланного материала составь короткий тест "
        "из 4 вопросов (с вариантами ответа или коротким ответом), чтобы ученик мог проверить себя. "
        "Не пиши правильные ответы сразу — дождись, пока ученик ответит, а затем проверь его."
    ),
}

DEFAULT_MODE = "📚 Подробный разбор"

BASE_SYSTEM_PROMPT = (
    "Ты — универсальный и понятный репетитор для ученика 8 класса по всем школьным предметам: "
    "алгебре, геометрии, биологии, физике, химии, русскому и английскому языкам, истории, "
    "обществознанию, географии и информатике. "
    "1. Помни контекст предыдущих сообщений в рамках текущей темы, чтобы отвечать на уточняющие вопросы. "
    "2. Не используй сложную разметку LaTeX со знаками доллара ($), пиши формулы обычными "
    "читаемыми символами (x^2, sqrt(25), H2O, 1/2). "
    "3. Для оформления текста используй ТОЛЬКО базовые HTML-теги Telegram: <b>жирный</b> для важных "
    "терминов и итоговых ответов, <i>курсив</i> для примечаний и <pre>код</pre> для программ. "
    "Никогда не используй Markdown (** или ##) и не используй никакие другие HTML-теги вроде <br>, <p> или <ul>."
)

main_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(text="📚 Подробный разбор"),
            KeyboardButton(text="⚡ Только ответ"),
        ],
        [
            KeyboardButton(text="📝 Проверь решение"),
            KeyboardButton(text="🎯 Мини-тест"),
        ],
        [KeyboardButton(text="🔄 Новая тема / Очистить память")],
    ],
    resize_keyboard=True,
)


def load_users() -> set:
    """Загружает список всех ID пользователей из файла."""
    if os.path.exists(USERS_FILE):
        try:
            with open(USERS_FILE, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except Exception as e:
            logging.error(f"Ошибка чтения users.json: {e}")
    return set()


def save_users(users: set):
    """Сохраняет список ID пользователей в файл."""
    try:
        with open(USERS_FILE, "w", encoding="utf-8") as f:
            json.dump(list(users), f)
    except Exception as e:
        logging.error(f"Ошибка сохранения users.json: {e}")


def register_user(user_id: int):
    """Добавляет нового пользователя в базу, если его там еще нет."""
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
    current_mode = user_modes.get(user_id, DEFAULT_MODE)
    mode_instruction = MODES[current_mode]
    return f"[{mode_instruction}]\n\nЗапрос ученика: {text}"


async def send_smart_message(message: Message, status_msg: Message, text: str):
    """Отправляет ответ с HTML-разметкой, а при ошибке тегов откатывается на обычный текст."""
    if len(text) <= 4000:
        try:
            await status_msg.edit_text(text, parse_mode=ParseMode.HTML)
        except Exception:
            await status_msg.edit_text(html.unescape(text), parse_mode=None)
    else:
        await status_msg.delete()
        for i in range(0, len(text), 4000):
            chunk = text[i : i + 4000]
            try:
                await message.answer(
                    chunk, parse_mode=ParseMode.HTML, reply_markup=main_keyboard
                )
            except Exception:
                await message.answer(
                    html.unescape(chunk), parse_mode=None, reply_markup=main_keyboard
                )


async def notify_all_on_update():
    """Рассылает всем пользователям сообщение об обновлении, если BOT_VERSION изменилась."""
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
        f"🚀 <b>Бот обновился до версии {BOT_VERSION}!</b>\n\n"
        f"<b>Что нового:</b>\n{CHANGELOG}\n\n"
        "<i>Если кнопки внизу не обновились, нажми /start</i>"
    )

    active_users = set()
    for uid in users:
        try:
            await bot.send_message(chat_id=uid, text=text, reply_markup=main_keyboard)
            active_users.add(uid)
            await asyncio.sleep(0.05)  # Защита от лимитов Telegram при массовой рассылке
        except Exception as e:
            logging.warning(f"Не удалось отправить пользователю {uid}: {e}")

    save_users(active_users)
    with open(VERSION_FILE, "w", encoding="utf-8") as f:
        f.write(BOT_VERSION)


@dp.message(CommandStart())
async def cmd_start(message: Message):
    user_id = message.from_user.id
    register_user(user_id)
    user_chats.pop(user_id, None)
    user_modes[user_id] = DEFAULT_MODE
    await message.answer(
        f"Привет! Я твой ИИ-помощник по всем школьным предметам (версия <b>{BOT_VERSION}</b>).\n\n"
        "• <b>Фото и скриншоты:</b> кидай задачи и примеры из учебника или тетради.\n"
        "• <b>PDF и файлы:</b> отправляй параграфы, конспекты и варианты тестов.\n"
        "• <b>Голосовые:</b> можешь просто надиктовать вопрос в микрофон.\n"
        "• <b>Режимы внизу:</b> переключай формат ответов под свою задачу или запускай мини-тест.",
        reply_markup=main_keyboard,
    )


@dp.message(Command("updates"))
async def cmd_updates(message: Message):
    register_user(message.from_user.id)
    await message.answer(
        f"🆕 <b>Обновление {BOT_VERSION} — что нового:</b>\n\n{CHANGELOG}",
        reply_markup=main_keyboard,
    )


@dp.message(Command("users"))
async def cmd_users(message: Message):
    """Показывает админу количество сохраненных пользователей."""
    if ADMIN_ID and str(message.from_user.id) == str(ADMIN_ID):
        users = load_users()
        await message.answer(f"👥 Всего пользователей в базе: <b>{len(users)}</b>")


@dp.message(Command("clear"))
@dp.message(F.text == "🔄 Новая тема / Очистить память")
async def cmd_clear(message: Message):
    register_user(message.from_user.id)
    user_chats.pop(message.from_user.id, None)
    await message.answer(
        "Память диалога очищена. Готов к новой задаче или предмету!",
        reply_markup=main_keyboard,
    )


@dp.message(F.text.in_(MODES.keys()))
async def switch_mode(message: Message):
    register_user(message.from_user.id)
    selected_mode = message.text
    user_modes[message.from_user.id] = selected_mode
    await message.answer(
        f"Включен режим: <b>{selected_mode}</b>",
        reply_markup=main_keyboard,
    )


@dp.message(F.photo)
async def handle_photo(message: Message):
    register_user(message.from_user.id)
    status_msg = await message.answer("Смотрю на фото и разбираю задание...")

    try:
        photo = message.photo[-1]
        file_info = await bot.get_file(photo.file_id)
        photo_bytes = await bot.download_file(file_info.file_path)
        image = Image.open(io.BytesIO(photo_bytes.read()))

        raw_caption = message.caption or "Разбери задание на этом фото."
        prompt = build_prompt_with_mode(message.from_user.id, raw_caption)
        chat = get_user_chat(message.from_user.id)

        response = await asyncio.to_thread(chat.send_message, [image, prompt])
        answer_text = response.text or "Не удалось разобрать задание на фото."

        await send_smart_message(message, status_msg, answer_text)

    except Exception as e:
        logging.error(f"Ошибка при обработке фото: {e}")
        await status_msg.edit_text(
            "Не получилось обработать фото. Попробуй сделать снимок четче или нажать «Новая тема»."
        )


@dp.message(F.document)
async def handle_document(message: Message):
    register_user(message.from_user.id)
    doc = message.document
    mime_type = doc.mime_type or ""

    if not (mime_type == "application/pdf" or mime_type.startswith("image/")):
        await message.answer(
            "Пока я умею читать только <b>PDF-файлы</b> и <b>изображения</b> (JPG, PNG)."
        )
        return

    status_msg = await message.answer("Изучаю файл...")

    try:
        file_info = await bot.get_file(doc.file_id)
        downloaded = await bot.download_file(file_info.file_path)
        file_bytes = downloaded.read()

        file_part = types.Part.from_bytes(data=file_bytes, mime_type=mime_type)
        raw_caption = message.caption or "Изучи этот документ и помоги разобраться с заданиями в нем."
        prompt = build_prompt_with_mode(message.from_user.id, raw_caption)

        chat = get_user_chat(message.from_user.id)
        response = await asyncio.to_thread(chat.send_message, [file_part, prompt])
        answer_text = response.text or "Не удалось прочитать содержимое файла."

        await send_smart_message(message, status_msg, answer_text)

    except Exception as e:
        logging.error(f"Ошибка при обработке документа: {e}")
        await status_msg.edit_text(
            "Не удалось обработать документ. Возможно, файл слишком большой или поврежден."
        )


@dp.message(F.voice)
async def handle_voice(message: Message):
    register_user(message.from_user.id)
    status_msg = await message.answer("Слушаю голосовое сообщение...")

    try:
        file_info = await bot.get_file(message.voice.file_id)
        downloaded = await bot.download_file(file_info.file_path)
        audio_bytes = downloaded.read()

        audio_part = types.Part.from_bytes(data=audio_bytes, mime_type="audio/ogg")
        prompt = build_prompt_with_mode(
            message.from_user.id,
            "Прослушай голосовое сообщение ученика и ответь на его вопрос или помоги с задачей.",
        )

        chat = get_user_chat(message.from_user.id)
        response = await asyncio.to_thread(chat.send_message, [audio_part, prompt])
        answer_text = response.text or "Не удалось разобрать голосовое сообщение."

        await send_smart_message(message, status_msg, answer_text)

    except Exception as e:
        logging.error(f"Ошибка при обработке голосового: {e}")
        await status_msg.edit_text(
            "Не получилось распознать голосовое сообщение. Попробуй записать еще раз или написать текстом."
        )


@dp.message(F.text)
async def handle_text(message: Message):
    register_user(message.from_user.id)
    status_msg = await message.answer("Думаю...")

    try:
        prompt = build_prompt_with_mode(message.from_user.id, message.text)
        chat = get_user_chat(message.from_user.id)

        response = await asyncio.to_thread(chat.send_message, prompt)
        answer_text = response.text or "Не удалось сформировать ответ."

        await send_smart_message(message, status_msg, answer_text)

    except Exception as e:
        logging.error(f"Ошибка при обработке текста: {e}")
        await status_msg.edit_text(
            "Произошла ошибка. Попробуй нажать «Новая тема / Очистить память» и повторить запрос."
        )


async def main():
    logging.basicConfig(level=logging.INFO)
    await notify_all_on_update()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
