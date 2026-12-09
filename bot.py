import os
import asyncio
import io
import logging
from PIL import Image
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton
from google import genai
from google.genai import types

# Ключи автоматически берутся из настроек BotHost
TELEGRAM_TOKEN = os.getenv("BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

client = genai.Client(api_key=GEMINI_API_KEY)
bot = Bot(token=TELEGRAM_TOKEN)
dp = Dispatcher()

user_chats = {}

SYSTEM_PROMPT = (
    "Ты — универсальный и понятный репетитор для ученика 8 класса по всем школьным предметам: "
    "алгебре, геометрии, биологии, физике, химии, русскому и английскому языкам, истории, "
    "обществознанию, географии и информатике. "
    "1. Если прислали фото или текст по точным наукам (математика, физика, химия) — распознай условие, "
    "распиши решение по шагам простым языком и четко выдели итоговый ответ. "
    "2. Если вопрос по гуманитарным или естественным предметам (биология, история, русский) — "
    "дай структурированный, точный и понятный ответ, объясни правила или термины. "
    "3. Помни контекст предыдущих сообщений в рамках текущей задачи, чтобы отвечать на уточняющие вопросы. "
    "4. Не используй сложную разметку LaTeX со знаками доллара ($), пиши формулы обычными "
    "читаемыми символами (x^2, sqrt(25), H2O, 1/2), чтобы текст аккуратно отображался в Telegram."
)

main_keyboard = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="🔄 Новая тема / Очистить память")]],
    resize_keyboard=True,
)


def get_user_chat(user_id: int):
    if user_id not in user_chats:
        user_chats[user_id] = client.chats.create(
            model="gemini-3.5-flash-lite",
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
            ),
        )
    return user_chats[user_id]


async def send_long_message(message: Message, status_msg: Message, text: str):
    if len(text) <= 4000:
        await status_msg.edit_text(text)
    else:
        await status_msg.delete()
        for i in range(0, len(text), 4000):
            await message.answer(text[i : i + 4000], reply_markup=main_keyboard)


@dp.message(CommandStart())
async def cmd_start(message: Message):
    user_chats.pop(message.from_user.id, None)
    await message.answer(
        "Привет! Я твой ИИ-помощник по всем школьным предметам.\n\n"
        "• Кидай фото задач, примеров, таблиц или параграфов — разберу по шагам.\n"
        "• Задавай уточняющие вопросы прямо в чате — я помню контекст нашего разговора.\n"
        "• Когда перейдешь к другому предмету или новой теме, нажми кнопку «Новая тема» внизу.",
        reply_markup=main_keyboard,
    )


@dp.message(Command("clear"))
@dp.message(F.text == "🔄 Новая тема / Очистить память")
async def cmd_clear(message: Message):
    user_chats.pop(message.from_user.id, None)
    await message.answer(
        "Память диалога очищена. Готов к новой задаче или предмету!",
        reply_markup=main_keyboard,
    )


@dp.message(F.photo)
async def handle_photo(message: Message):
    status_msg = await message.answer("Смотрю на фото и разбираю задание...")

    try:
        photo = message.photo[-1]
        file_info = await bot.get_file(photo.file_id)
        photo_bytes = await bot.download_file(file_info.file_path)
        image = Image.open(io.BytesIO(photo_bytes.read()))

        user_caption = message.caption or "Разбери и реши задание на этом фото."
        chat = get_user_chat(message.from_user.id)

        response = await asyncio.to_thread(chat.send_message, [image, user_caption])
        answer_text = response.text or "Не удалось разобрать задание на фото."

        await send_long_message(message, status_msg, answer_text)

    except Exception as e:
        logging.error(f"Ошибка при обработке фото: {e}")
        await status_msg.edit_text(
            "Не получилось обработать фото. Попробуй сделать снимок четче или нажать «Новая тема»."
        )


@dp.message(F.text)
async def handle_text(message: Message):
    status_msg = await message.answer("Думаю...")

    try:
        chat = get_user_chat(message.from_user.id)
        response = await asyncio.to_thread(chat.send_message, message.text)
        answer_text = response.text or "Не удалось сформировать ответ."

        await send_long_message(message, status_msg, answer_text)

    except Exception as e:
        logging.error(f"Ошибка при обработке текста: {e}")
        await status_msg.edit_text(
            "Произошла ошибка. Попробуй нажать «Новая тема / Очистить память» и повторить запрос."
        )


async def main():
    logging.basicConfig(level=logging.INFO)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())