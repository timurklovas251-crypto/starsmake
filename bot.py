import os
import subprocess
import sys

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
FLOWLY_API_KEY = os.environ.get("FLOWLY_API_KEY", "")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0") or 0)

# ====== ЭКОНОМИКА (от реального дохода с Flowly) ======
STAR_RUB = 1.3        # сколько рублей вам стоит 1 звезда при выводе (проверьте курс!)
USER_SHARE = 0.5      # доля дохода пользователю
REF_SHARE = 0.1       # доля дохода пригласившему
HOLD_DAYS = 3         # дней до доступности награды (проверка отписок Flowly)
MIN_PAYOUT = 50       # минимум звёзд для вывода
OFFERS_LIMIT = 5      # заданий в одном наборе (1-10)

try:
    import aiohttp
    import aiogram  # noqa: F401
except ImportError:
    subprocess.check_call([sys.executable, "-m", "pip", "install", "aiogram", "aiohttp"])
    import aiohttp
    import aiogram  # noqa: F401

import asyncio
import html
import json
import logging
import sqlite3
import tempfile
import time

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton as Btn,
    InlineKeyboardMarkup as Kb,
    Message,
)

# Совместимость с разными версиями aiogram
try:
    from aiogram.client.default import DefaultBotProperties
    BOT_KWARGS = {"default": DefaultBotProperties(parse_mode=ParseMode.HTML)}
except ImportError:
    BOT_KWARGS = {"parse_mode": ParseMode.HTML}

logging.basicConfig(level=logging.INFO)

if not BOT_TOKEN or not FLOWLY_API_KEY:
    raise SystemExit("Задайте BOT_TOKEN и FLOWLY_API_KEY в переменных окружения")

FLOWLY_URL = "https://flowly.guru/api/v1"
NET_ERRORS = (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError)

dp = Dispatcher()
http = None
awaiting_promo = set()

# ====================== БАЗА ДАННЫХ ======================
_base_dir = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(_base_dir, "bot3.db")
if not os.access(_base_dir, os.W_OK):
    DB_PATH = os.path.join(tempfile.gettempdir(), "bot3.db")

db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS users (
        tg_user_id INTEGER PRIMARY KEY,
        name TEXT,
        referrer INTEGER,
        awaiting_reset INTEGER NOT NULL DEFAULT 0,
        last_offers TEXT NOT NULL DEFAULT '{}',
        completed_sets INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER
    );
    CREATE TABLE IF NOT EXISTS earnings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tg_user_id INTEGER NOT NULL,
        stars REAL NOT NULL,
        available_at INTEGER NOT NULL,
        kind TEXT NOT NULL,
        note TEXT
    );
    CREATE TABLE IF NOT EXISTS payouts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tg_user_id INTEGER NOT NULL,
        stars REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
    );
    CREATE TABLE IF NOT EXISTS promos (
        code TEXT PRIMARY KEY,
        stars REAL NOT NULL,
        uses_left INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS promo_used (
        code TEXT NOT NULL,
        tg_user_id INTEGER NOT NULL,
        PRIMARY KEY (code, tg_user_id)
    );
    """
)
db.commit()


def touch(user, referrer=None):
    """Создаёт пользователя при первом заходе и обновляет имя."""
    if referrer == user.id:
        referrer = None
    if referrer is not None:
        ok = db.execute(
            "SELECT 1 FROM users WHERE tg_user_id = ?", (referrer,)
        ).fetchone()
        if not ok:
            referrer = None
    db.execute(
        "INSERT OR IGNORE INTO users (tg_user_id, name, referrer, created_at)"
        " VALUES (?, ?, ?, ?)",
        (user.id, user.first_name or "", referrer, int(time.time())),
    )
    db.execute(
        "UPDATE users SET name = ? WHERE tg_user_id = ?",
        (user.first_name or "", user.id),
    )
    db.commit()


def get_user(user_id):
    return db.execute(
        "SELECT * FROM users WHERE tg_user_id = ?", (user_id,)
    ).fetchone()


def add_earning(user_id, stars, hold, kind, note=""):
    available_at = int(time.time()) + (HOLD_DAYS * 86400 if hold else 0)
    db.execute(
        "INSERT INTO earnings (tg_user_id, stars, available_at, kind, note)"
        " VALUES (?, ?, ?, ?, ?)",
        (user_id, stars, available_at, kind, note),
    )
    db.commit()


def _q(sql, *args):
    return db.execute(sql, args).fetchone()[0]


def stats(uid):
    now = int(time.time())
    s = {
        "available": _q(
            "SELECT COALESCE(SUM(stars),0) FROM earnings"
            " WHERE tg_user_id=? AND available_at<=?", uid, now),
        "pending": _q(
            "SELECT COALESCE(SUM(stars),0) FROM earnings"
            " WHERE tg_user_id=? AND available_at>?", uid, now),
        "earned": _q(
            "SELECT COALESCE(SUM(stars),0) FROM earnings"
            " WHERE tg_user_id=? AND kind IN ('tasks','ref','promo')", uid),
        "withdrawn": _q(
            "SELECT COALESCE(SUM(stars),0) FROM payouts"
            " WHERE tg_user_id=? AND status='paid'", uid),
        "ref_earned": _q(
            "SELECT COALESCE(SUM(stars),0) FROM earnings"
            " WHERE tg_user_id=? AND kind='ref'", uid),
        "invited": _q("SELECT COUNT(*) FROM users WHERE referrer=?", uid),
        "active": _q(
            "SELECT COUNT(*) FROM users WHERE referrer=? AND completed_sets>0", uid),
    }
    for k in ("available", "pending", "earned", "withdrawn", "ref_earned"):
        s[k] = round(s[k], 2)
    return s


# ====================== FLOWLY API ======================
async def flowly_post(path, payload):
    async with http.post(
        f"{FLOWLY_URL}/{path}",
        headers={"Auth": FLOWLY_API_KEY},
        json=payload,
    ) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Flowly status {resp.status}")
        return await resp.json()


async def get_offers(user):
    return await flowly_post(
        "offers",
        {
            "tg_user_id": user.id,
            "lang": user.language_code or "ru",
            "is_premium": bool(user.is_premium),
            "offers_limit": OFFERS_LIMIT,
        },
    )


async def reset_offers(user_id):
    await flowly_post("reset_offers", {"tg_user_id": user_id})
    db.execute("UPDATE users SET awaiting_reset = 0 WHERE tg_user_id = ?", (user_id,))
    db.commit()


def remember_offers(user_id, offers):
    """Запоминаем цены текущего набора, чтобы честно посчитать доход."""
    prices = {}
    for o in offers:
        try:
            prices[str(o["offer_id"])] = float(o.get("price") or 0)
        except (KeyError, ValueError, TypeError):
            continue
    db.execute(
        "UPDATE users SET last_offers = ? WHERE tg_user_id = ?",
        (json.dumps(prices), user_id),
    )
    db.commit()


async def grant(user_id, bot):
    """Начисляет награду от реального дохода. None, если задания не показывались."""
    row = get_user(user_id)
    try:
        prices = json.loads(row["last_offers"])
    except Exception:
        prices = {}
    if not prices:
        return None

    income = sum(prices.values())
    user_stars = round(income * USER_SHARE / STAR_RUB, 2)
    ref_stars = round(income * REF_SHARE / STAR_RUB, 2)

    if user_stars > 0:
        add_earning(user_id, user_stars, True, "tasks")
    ref = row["referrer"]
    if ref and ref_stars > 0:
        add_earning(ref, ref_stars, True, "ref", str(user_id))
        try:
            await bot.send_message(
                ref,
                f"🎉 Ваш друг выполнил задания! <b>+{ref_stars:.2f} ⭐</b>\n"
                f"Станет доступно через {HOLD_DAYS} дн.",
            )
        except Exception:
            pass

    db.execute(
        "UPDATE users SET awaiting_reset = 1, last_offers = '{}',"
        " completed_sets = completed_sets + 1 WHERE tg_user_id = ?",
        (user_id,),
    )
    db.commit()
    return user_stars


# ====================== ВСПОМОГАТЕЛЬНОЕ ======================
async def show(event, text, kb=None):
    if isinstance(event, CallbackQuery):
        try:
            await event.message.edit_text(
                text, reply_markup=kb, disable_web_page_preview=True
            )
        except TelegramBadRequest:
            pass
    else:
        await event.answer(text, reply_markup=kb, disable_web_page_preview=True)


def back_kb():
    return Kb(inline_keyboard=[[Btn(text="⬅️ В меню", callback_data="menu")]])


def menu_kb():
    return Kb(
        inline_keyboard=[
            [Btn(text=f"👥 Пригласить друга (+{int(REF_SHARE * 100)}% ⭐)", callback_data="invite")],
            [Btn(text="📋 Задания", callback_data="tasks")],
            [
                Btn(text="👤 Мой профиль", callback_data="profile"),
                Btn(text="💸 Вывести звёзды", callback_data="payout"),
            ],
            [
                Btn(text="🏆 Топ рефоводов", callback_data="top"),
                Btn(text="🎟 Промокод", callback_data="promo"),
            ],
        ]
    )


def tasks_kb(result):
    rows = [
        [Btn(text=f"⭐ {o['name']}", url=o["link"])]
        for o in result.get("offers", [])
        if not o.get("subscribed")
    ]
    rows.append([Btn(text="✅ Проверить выполнение", callback_data="check")])
    rows.append([Btn(text="⬅️ В меню", callback_data="menu")])
    return Kb(inline_keyboard=rows)


# ====================== ЭКРАНЫ ======================
async def screen_menu(event):
    touch(event.from_user)
    s = stats(event.from_user.id)
    text = (
        "🌟 <b>Добро пожаловать в бота!</b>\n\n"
        "<i>Приглашай друзей и зарабатывай звёзды за простые задания!</i>\n\n"
        f"💰 <b>Всего заработано:</b> {s['earned']:.2f} ⭐\n"
        f"💸 <b>Всего выведено:</b> {s['withdrawn']:.2f} ⭐"
    )
    await show(event, text, menu_kb())


async def screen_tasks(event, bot):
    user = event.from_user
    touch(user)
    row = get_user(user.id)

    if row["awaiting_reset"]:
        try:
            await reset_offers(user.id)
        except NET_ERRORS:
            await show(event, "⏳ Задания обновляются, попробуйте через минуту.", back_kb())
            return

    try:
        result = await get_offers(user)
    except NET_ERRORS:
        await show(event, "⚠️ Не получилось получить задания. Попробуйте позже.", back_kb())
        return

    status = result.get("status")
    prefix = ""

    if status == "ok":
        reward = await grant(user.id, bot)
        if reward is None:
            await show(event, "📭 Новых заданий пока нет. Загляните позже.", back_kb())
            return
        prefix = (
            f"✅ <b>Задания выполнены!</b> +{reward:.2f} ⭐\n"
            f"⏳ Награда станет доступной через {HOLD_DAYS} дн. "
            "(идёт проверка подписок).\n\n"
        )
        # автоматически выдаём новые задания
        try:
            await reset_offers(user.id)
            result = await get_offers(user)
            status = result.get("status")
        except NET_ERRORS:
            await show(
                event,
                prefix + "Новые задания появятся чуть позже. Нажмите «Задания».",
                back_kb(),
            )
            return

    if status in ("no_offers", "ok"):
        await show(event, prefix + "📭 Сейчас новых заданий нет. Загляните позже.", back_kb())
        return

    remember_offers(user.id, result.get("offers", []))
    await show(
        event,
        prefix + "📋 <b>Выполните задания ниже</b>, затем нажмите "
        "«Проверить выполнение».\nПосле проверки новые задания придут автоматически.",
        tasks_kb(result),
    )


async def screen_profile(event):
    user = event.from_user
    touch(user)
    s = stats(user.id)
    text = (
        "👤 <b>Мой профиль</b>\n\n"
        f"🆔 ID: <code>{user.id}</code>\n\n"
        f"💰 Доступно к выводу: <b>{s['available']:.2f} ⭐</b>\n"
        f"⏳ На проверке ({HOLD_DAYS} дн.): {s['pending']:.2f} ⭐\n"
        f"📈 Всего заработано: {s['earned']:.2f} ⭐\n"
        f"💸 Всего выведено: {s['withdrawn']:.2f} ⭐\n\n"
        f"👥 Приглашено: {s['invited']} (активных: {s['active']})\n"
        f"🎁 Заработано с друзей: {s['ref_earned']:.2f} ⭐\n\n"
        f"Минимум для вывода: {MIN_PAYOUT} ⭐"
    )
    await show(event, text, back_kb())


async def screen_invite(event, bot):
    user = event.from_user
    touch(user)
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=ref{user.id}"
    s = stats(user.id)
    text = (
        "👥 <b>Приглашайте друзей!</b>\n\n"
        f"Получайте <b>{int(REF_SHARE * 100)}%</b> от заработка каждого друга "
        "каждый раз, когда он выполняет задания.\n\n"
        f"Приглашено: {s['invited']} (активных: {s['active']})\n"
        f"Заработано с друзей: {s['ref_earned']:.2f} ⭐\n\n"
        f"🔗 Ваша ссылка:\n<code>{link}</code>"
    )
    await show(event, text, back_kb())


async def screen_top(event):
    touch(event.from_user)
    rows = db.execute(
        """SELECT u.referrer AS rid, COUNT(*) AS c, r.name AS name
           FROM users u LEFT JOIN users r ON r.tg_user_id = u.referrer
           WHERE u.referrer IS NOT NULL AND u.completed_sets > 0
           GROUP BY u.referrer ORDER BY c DESC LIMIT 10"""
    ).fetchall()
    if not rows:
        text = "🏆 <b>Топ рефоводов</b>\n\nПока никого нет. Станьте первым! 🚀"
    else:
        medals = ["🥇", "🥈", "🥉"] + ["🔹"] * 7
        lines = [
            f"{medals[i]} {html.escape((r['name'] or 'Аноним')[:14])} — {r['c']} друзей"
            for i, r in enumerate(rows)
        ]
        text = "🏆 <b>Топ рефоводов</b>\n\n" + "\n".join(lines)
    await show(event, text, back_kb())


async def screen_promo(event):
    touch(event.from_user)
    awaiting_promo.add(event.from_user.id)
    await show(event, "🎟 <b>Промокод</b>\n\nОтправьте промокод одним сообщением.", back_kb())


async def screen_payout(event, bot):
    user = event.from_user
    touch(user)
    if not ADMIN_ID:
        await show(event, "Вывод пока недоступен.", back_kb())
        return
    s = stats(user.id)
    available = s["available"]
    if available < MIN_PAYOUT:
        await show(
            event,
            "💸 <b>Вывод звёзд</b>\n\n"
            f"Доступно: {available:.2f} ⭐ (на проверке: {s['pending']:.2f} ⭐)\n"
            f"Минимум для вывода: {MIN_PAYOUT} ⭐",
            back_kb(),
        )
        return

    cur = db.execute(
        "INSERT INTO payouts (tg_user_id, stars) VALUES (?, ?)", (user.id, available)
    )
    payout_id = cur.lastrowid
    db.commit()
    add_earning(user.id, -available, False, "payout", str(payout_id))

    kb = Kb(
        inline_keyboard=[
            [
                Btn(text="✅ Выплачено", callback_data=f"paid:{payout_id}"),
                Btn(text="↩️ Вернуть", callback_data=f"refund:{payout_id}"),
            ]
        ]
    )
    try:
        await bot.send_message(
            ADMIN_ID,
            f"💸 Заявка на вывод #{payout_id}\n"
            f"Пользователь: {user.id} (@{user.username})\nСумма: {available:.2f} ⭐",
            reply_markup=kb,
        )
    except Exception:
        db.execute("DELETE FROM payouts WHERE id = ?", (payout_id,))
        db.execute(
            "DELETE FROM earnings WHERE kind = 'payout' AND note = ?", (str(payout_id),)
        )
        db.commit()
        await show(event, "⚠️ Не удалось отправить заявку. Попробуйте позже.", back_kb())
        return
    await show(event, f"✅ Заявка на вывод <b>{available:.2f} ⭐</b> отправлена. Ожидайте.", back_kb())


# ====================== КОМАНДЫ ======================
@dp.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject):
    referrer = None
    if command.args and command.args.startswith("ref"):
        try:
            referrer = int(command.args[3:])
        except ValueError:
            referrer = None
    touch(message.from_user, referrer)
    await screen_menu(message)


@dp.message(Command("tasks"))
async def cmd_tasks(message: Message, bot: Bot):
    await screen_tasks(message, bot)


@dp.message(Command("balance"))
async def cmd_balance(message: Message):
    await screen_profile(message)


@dp.message(Command("invite"))
async def cmd_invite(message: Message, bot: Bot):
    await screen_invite(message, bot)


@dp.message(Command("payout"))
async def cmd_payout(message: Message, bot: Bot):
    await screen_payout(message, bot)


@dp.message(Command("app"))
async def cmd_app(message: Message):
    await message.answer("🚀 Приложение скоро появится!")


@dp.message(Command("admin"))
async def cmd_admin(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    now = int(time.time())
    users = _q("SELECT COUNT(*) FROM users")
    available = _q("SELECT COALESCE(SUM(stars),0) FROM earnings WHERE available_at<=?", now)
    pending = _q("SELECT COALESCE(SUM(stars),0) FROM earnings WHERE available_at>?", now)
    requests = _q("SELECT COUNT(*) FROM payouts WHERE status='pending'")
    await message.answer(
        "👑 <b>Панель владельца</b>\n\n"
        f"Пользователей: {users}\n"
        f"Звёзд доступно (ваш долг): {available:.2f}\n"
        f"Звёзд на проверке: {pending:.2f}\n"
        f"Заявок на вывод: {requests}\n\n"
        "Создать промокод:\n<code>/addpromo КОД ЗВЁЗДЫ ИСПОЛЬЗОВАНИЙ</code>"
    )


@dp.message(Command("addpromo"))
async def cmd_addpromo(message: Message, command: CommandObject):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        code, stars, uses = (command.args or "").split()
        stars = float(stars)
        uses = int(uses)
    except ValueError:
        await message.answer("Формат: /addpromo КОД ЗВЁЗДЫ ИСПОЛЬЗОВАНИЙ")
        return
    db.execute(
        "INSERT OR REPLACE INTO promos (code, stars, uses_left) VALUES (?, ?, ?)",
        (code.upper(), stars, uses),
    )
    db.commit()
    await message.answer(f"✅ Промокод {code.upper()}: {stars} ⭐, использований: {uses}")


# ====================== КНОПКИ ======================
@dp.callback_query(F.data == "menu")
async def cb_menu(callback: CallbackQuery):
    awaiting_promo.discard(callback.from_user.id)
    await callback.answer()
    await screen_menu(callback)


@dp.callback_query(F.data.in_({"tasks", "check"}))
async def cb_tasks(callback: CallbackQuery, bot: Bot):
    await callback.answer()
    await screen_tasks(callback, bot)


@dp.callback_query(F.data == "profile")
async def cb_profile(callback: CallbackQuery):
    await callback.answer()
    await screen_profile(callback)


@dp.callback_query(F.data == "invite")
async def cb_invite(callback: CallbackQuery, bot: Bot):
    await callback.answer()
    await screen_invite(callback, bot)


@dp.callback_query(F.data == "top")
async def cb_top(callback: CallbackQuery):
    await callback.answer()
    await screen_top(callback)


@dp.callback_query(F.data == "promo")
async def cb_promo(callback: CallbackQuery):
    await callback.answer()
    await screen_promo(callback)


@dp.callback_query(F.data == "payout")
async def cb_payout(callback: CallbackQuery, bot: Bot):
    await callback.answer()
    await screen_payout(callback, bot)


@dp.callback_query(F.data.startswith(("paid:", "refund:")))
async def cb_payout_decision(callback: CallbackQuery, bot: Bot):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Нет доступа", show_alert=True)
        return
    action, payout_id = callback.data.split(":")
    row = db.execute(
        "SELECT * FROM payouts WHERE id = ? AND status = 'pending'", (int(payout_id),)
    ).fetchone()
    if not row:
        await callback.answer("Заявка уже обработана", show_alert=True)
        return
    if action == "paid":
        db.execute("UPDATE payouts SET status = 'paid' WHERE id = ?", (row["id"],))
        db.commit()
        note = f"✅ Ваша выплата {row['stars']:.2f} ⭐ выполнена!"
        mark = "✅ Выплачено"
    else:
        db.execute("UPDATE payouts SET status = 'rejected' WHERE id = ?", (row[
