import os
import subprocess
import sys

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
FLOWLY_API_KEY = os.environ.get("FLOWLY_API_KEY", "")
OFFERS_LIMIT = 5
TEXT_REWARD = "Готово! Доступ открыт 🎉"

try:
    import aiohttp
    import aiogram  # noqa: F401
except ImportError:
    subprocess.check_call([sys.executable, "-m", "pip", "install", "aiogram", "aiohttp"])
    import aiohttp
    import aiogram  # noqa: F401

import asyncio
import logging
import sqlite3

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

logging.basicConfig(level=logging.INFO)

if not BOT_TOKEN or not FLOWLY_API_KEY:
    raise SystemExit("Задайте BOT_TOKEN и FLOWLY_API_KEY в переменных окружения")

FLOWLY_URL = "https://flowly.guru/api/v1"

dp = Dispatcher()
http = None

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.db")
db = sqlite3.connect(DB_PATH)
db.execute("CREATE TABLE IF NOT EXISTS rewarded (tg_user_id INTEGER PRIMARY KEY)")
db.commit()


def already_rewarded(user_id):
    row = db.execute(
        "SELECT 1 FROM rewarded WHERE tg_user_id = ?", (user_id,)
    ).fetchone()
    return row is not None


def mark_rewarded(user_id):
    db.execute("INSERT OR IGNORE INTO rewarded VALUES (?)", (user_id,))
    db.commit()


async def get_offers(user):
    async with http.post(
        f"{FLOWLY_URL}/offers",
        headers={"Auth": FLOWLY_API_KEY},
        json={
            "tg_user_id": user.id,
            "lang": user.language_code or "ru",
            "is_premium": bool(user.is_premium),
            "offers_limit": OFFERS_LIMIT,
        },
    ) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Flowly status {resp.status}")
        return await resp.json()


def build_keyboard(result):
    rows = [
        [InlineKeyboardButton(text=o["name"], url=o["link"])]
        for o in result.get("offers", [])
        if not o.get("subscribed")
    ]
    rows.append(
        [InlineKeyboardButton(text="✅ Проверить выполнение", callback_data="check")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(CommandStart())
async def start(message: Message):
    user = message.from_user
    if already_rewarded(user.id):
        await message.answer("Вы уже получили доступ 🎉")
        return

    try:
        result = await get_offers(user)
    except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError):
        await message.answer("Не получилось получить задания. Попробуйте позже.")
        return

    status = result.get("status")
    if status == "ok":
        mark_rewarded(user.id)
        await message.answer(TEXT_REWARD)
    elif status == "no_offers":
        await message.answer("Сейчас заданий нет. Загляните позже.")
    else:
        await message.answer(
            "Выполните задания ниже, затем нажмите «Проверить выполнение».",
            reply_markup=build_keyboard(result),
        )


@dp.callback_query(F.data == "check")
async def check(callback: CallbackQuery):
    await callback.answer()
    user = callback.from_user

    try:
        result = await get_offers(user)
    except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError):
        await callback.message.answer("Не удалось проверить. Попробуйте ещё раз.")
        return

    status = result.get("status")
    if status == "ok":
        if not already_rewarded(user.id):
            mark_rewarded(user.id)
        await callback.message.edit_text(TEXT_REWARD)
    elif status == "no_offers":
        await callback.message.edit_text("Сейчас подходящих заданий нет.")
    else:
        await callback.message.answer(
            "Остались невыполненные задания 👇",
            reply_markup=build_keyboard(result),
        )


async def main():
    global http
    http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
    bot = Bot(BOT_TOKEN)
    try:
        await dp.start_polling(bot)
    finally:
        await http.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
            
