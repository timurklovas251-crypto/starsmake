import os, re, hmac, hashlib, json, random, time, sqlite3, asyncio
from urllib.parse import parse_qsl
import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, CommandObject, Command
from aiogram.types import (Message, CallbackQuery, WebAppInfo, FSInputFile, InputMediaPhoto,
                           InlineKeyboardButton, MenuButtonDefault)
from aiogram.exceptions import TelegramBadRequest
from aiogram.utils.keyboard import InlineKeyboardBuilder

TOKEN = os.environ["BOT_TOKEN"]
WEBAPP = os.environ.get("WEBAPP_URL", "")
ADMIN = int(os.environ.get("ADMIN_ID", "0"))
PORT = int(os.environ.get("PORT", "8080"))
REF_REWARD, MIN_OUT, PET_BONUS = 2.62, 15, 0.07
REF_AFTER = 6
FL = "https://flowly.guru/api/v1"
FL_KEY = os.environ.get("FLOWLY_API_KEY", "")
FL_SECRET = os.environ.get("FLOWLY_WEBHOOK_SECRET", "")
FL_REWARD = float(os.environ.get("FLOWLY_REWARD", "0.25"))
LK_CODE = os.environ.get("LINKNI_CODE", "").strip()
if "code=" in LK_CODE: LK_CODE = LK_CODE.split("code=")[-1].strip()  # если вставили всю ссылку, берём только код
LK_SECRET = os.environ.get("LINKNI_SECRET", "")
LK_REWARD = float(os.environ.get("LINKNI_REWARD", "0.25"))
LK_DAILY = int(os.environ.get("LINKNI_DAILY", "5"))
PF = "https://piarflow.com/v1"
PF_KEY = os.environ.get("PIARFLOW_KEY", "")
PF_SECRET = os.environ.get("PIARFLOW_SECRET", "")  # для вебхука отписок
PF_REWARD = float(os.environ.get("PIARFLOW_REWARD", "0.25"))
PF_SNOOZE = int(float(os.environ.get("PIARFLOW_SNOOZE_HOURS", "3")) * 3600)  # на сколько часов прячем пропущенного спонсора
PF_POOL = int(os.environ.get("PIARFLOW_POOL", "5"))  # запас, если первый спонсор уже пропущен

bot, dp = Bot(TOKEN), Dispatcher()
db = sqlite3.connect(os.environ.get("DB_PATH", "bot.db"))
db.row_factory = sqlite3.Row
db.executescript("""
create table if not exists users(id integer primary key, username text, referrer integer,
 stars real default 0, shards integer default 0, xp integer default 0, tasks_done integer default 0,
 ref_earned real default 0, withdrawn real default 0, last_case integer default 0,
 created integer default (strftime('%s','now')));
create table if not exists tasks(id integer primary key autoincrement, channel text, reward real);
create table if not exists done(user_id integer, task_id integer, primary key(user_id, task_id));
create table if not exists withdrawals(id integer primary key autoincrement, user_id integer, amount real, status text default 'new');
create table if not exists fl_issued(user_id integer, offer_id integer, link text, rewarded real default 0, primary key(user_id, offer_id));
create table if not exists fl_events(id text primary key);
create table if not exists lk_log(owner integer, clicker integer, ts integer);
create table if not exists pf_issued(user_id integer, link text, rewarded integer default 0, primary key(user_id, link));
create table if not exists pf_snooze(user_id integer, link text, until integer, primary key(user_id, link));
""")

def q(sql, *a, one=False):
    cur = db.execute(sql, a); db.commit()
    return cur.fetchone() if one else cur.fetchall()

def user(uid): return q("select * from users where id=?", uid, one=True)

# ---- цветные кнопки (primary=синяя, success=зелёная, danger=красная) ----
# Если версия aiogram старая и не знает про style, цвет просто пропускается.
HAS_STYLE = "style" in InlineKeyboardButton.model_fields

def B(kb, text, style=None, **kw):
    if style and HAS_STYLE: kw["style"] = style
    kb.button(text=text, **kw)

# ---------- BOT ----------
def menu():
    kb = InlineKeyboardBuilder()
    B(kb, "👥 Пригласить друга", "success", callback_data="ref")
    if WEBAPP: B(kb, "🧸 Мини-апп", "primary", web_app=WebAppInfo(url=WEBAPP))
    B(kb, "👤 Профиль", "primary", callback_data="profile")
    B(kb, "🎁 Вывести звёзды", "success", callback_data="out")
    B(kb, "🏆 Топ рефоводов", "primary", callback_data="top")
    B(kb, "📋 Задания", "danger", callback_data="tasks")
    kb.adjust(1, 1, 2, 2)
    return kb.as_markup()

async def home(uid):
    u = user(uid)
    return (f"<b>Добро пожаловать!</b>\nПриглашай друзей и получай звёзды ⭐\n\n"
            f"Баланс: <b>{u['stars']:.2f}</b>⭐\nВсего выведено: {u['withdrawn']:.2f}⭐"), menu()

@dp.message(CommandStart())
async def start(m: Message, command: CommandObject):
    uid = m.from_user.id
    if not user(uid):
        a, ref = command.args or "", None
        if a.startswith("ref_") and a[4:].isdigit() and int(a[4:]) != uid and user(int(a[4:])):
            ref = int(a[4:])
        q("insert into users(id,username,referrer) values(?,?,?)", uid, m.from_user.username, ref)
    t, kb = await home(uid)
    r = await m.answer_photo(pic("main"), caption=t, reply_markup=kb, parse_mode="HTML")
    _fid["main"] = r.photo[-1].file_id

@dp.callback_query(F.data == "menu")
async def cb_menu(c: CallbackQuery):
    t, kb = await home(c.from_user.id)
    await show(c, t, kb, parse_mode="HTML"); await c.answer()

def back():
    kb = InlineKeyboardBuilder(); B(kb, "« В меню", callback_data="menu"); return kb

# ---- картинки к сообщениям ----
BASE = os.path.dirname(os.path.abspath(__file__))
IMG = {"main": "pic_main.jpg", "profile": "pic_profile.jpg"}
_fid = {}

def pic(name): return _fid.get(name) or FSInputFile(os.path.join(BASE, IMG[name]))

async def show(c: CallbackQuery, text, reply_markup, img="main", parse_mode=None):
    try:
        r = await c.message.edit_media(InputMediaPhoto(media=pic(img), caption=text, parse_mode=parse_mode),
                                       reply_markup=reply_markup)
    except TelegramBadRequest as e:
        if "not modified" in str(e): return
        r = await c.message.answer_photo(pic(img), caption=text, reply_markup=reply_markup, parse_mode=parse_mode)
    if isinstance(r, Message) and r.photo: _fid[img] = r.photo[-1].file_id

@dp.callback_query(F.data == "profile")
async def cb_profile(c: CallbackQuery):
    uid = c.from_user.id; u = user(uid)
    n = q("select count(*) n from users where referrer=?", uid, one=True)["n"]
    link = f"https://t.me/{(await bot.me()).username}?start=ref_{uid}"
    await show(c, f"<b>👤 Твой профиль</b>\n\nID: {uid}\n⭐ Баланс: {u['stars']:.2f}\nЗаданий выполнено: {u['tasks_done']}\n"
                  f"Рефералов: {n}\nС рефералов заработано: {u['ref_earned']:.2f}⭐\n\nТвоя ссылка:\n{link}",
               back().as_markup(), img="profile", parse_mode="HTML")
    await c.answer()

# ---- задание «по ссылке» (Linkni) внутри раздела «Задания» ----
def lk_view(uid):
    if not LK_CODE: return None
    today = q("select count(*) n from lk_log where owner=? and ts>?", uid, int(time.time()) - 86400, one=True)["n"]
    if today >= LK_DAILY: return None
    link = f"https://telegram.me/linknibot/app?startapp=x_{LK_CODE}_{uid}"
    kb = InlineKeyboardBuilder()
    B(kb, "🔎 Подписаться", "primary", url=link)
    B(kb, "✅ Подтвердить", "success", callback_data="lkchk")
    B(kb, "« Назад в меню", callback_data="menu")
    B(kb, "➡️ Пропустить", callback_data="tskip")
    kb.adjust(2, 2)
    return (f"Нажми «Подписаться», подпишись на спонсоров и нажми «Подтвердить»\n\n"
            f"Вознаграждение: +{LK_REWARD}⭐\n\n"
            f"<blockquote>⚠️ <b>Важно:</b> не отписывайтесь от каналов в течение 24 часов.</blockquote>"), kb.as_markup()

@dp.callback_query(F.data == "lkchk")
async def cb_lkchk(c: CallbackQuery):
    uid = c.from_user.id
    today = q("select count(*) n from lk_log where owner=? and ts>?", uid, int(time.time()) - 86400, one=True)["n"]
    if today:
        await c.answer(f"Засчитано за сутки: {today}/{LK_DAILY}\nБаланс: {user(uid)['stars']:.2f}⭐", show_alert=True)
    else:
        await c.answer("Подписка пока не засчитана. Подпишись по кнопке и подожди пару секунд.", show_alert=True)

@dp.callback_query(F.data == "tskip")
async def cb_tskip(c: CallbackQuery):
    t, kb = task_view(c.from_user.id)
    await show(c, t, kb); await c.answer()

# ---- PiarFlow: API заданий ----
OK_STATUS = ("subscribed", "completed", "done", "passed", "paid")

async def pf_post(path, payload):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
        async with s.post(PF + path, headers={"Authorization": f"Bearer {PF_KEY}"}, json=payload) as r:
            txt = await r.text()
            print("PIARFLOW", path, r.status, txt[:500], flush=True)  # для отладки: видно в логах работы
            if r.status != 200: raise RuntimeError(r.status)
            return json.loads(txt)

def pf_raw(r):
    if isinstance(r, list): return r
    if isinstance(r, dict):
        for k in ("sponsors", "links", "results", "items", "data"):
            if isinstance(r.get(k), list): return r[k]
    return []

def pf_items(r):
    out = []
    for t in pf_raw(r):
        if isinstance(t, str): t = {"link": t, "status": "unsubscribed"}
        if not isinstance(t, dict) or not t.get("link"): continue
        if str(t.get("status", "")).lower() in OK_STATUS: continue   # уже подписан, награды не будет
        out.append({"link": t["link"], "price": t.get("price") or 0})
    return out

def pf_name(link):
    if "joinchat" in link: return None
    tail = link.rstrip("/").split("/")[-1].split("?")[0]
    return "@" + tail if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", tail) else None

def pf_done(r, link):
    for t in pf_raw(r):
        if isinstance(t, dict) and t.get("link") == link:
            return str(t.get("status", "")).lower() in OK_STATUS
    return isinstance(r, dict) and str(r.get("status", "")).lower() in ("subscribed", "completed", "done", "passed")

async def pf_check(uid, link):
    return pf_done(await pf_post("/sponsors/check", {"user_id": uid, "links": [link]}), link)

async def pf_fetch(uid, n):
    try:
        return pf_items(await pf_post("/sponsors", {"user_id": uid, "chat_id": uid, "max_sponsors": n}))
    except Exception:
        return None

async def pf_view(tg_user):
    if not PF_KEY: return None
    uid = tg_user.id
    hidden = {x["link"] for x in q("select link from pf_snooze where user_id=? and until>? union "
                                   "select link from pf_issued where user_id=? and rewarded>0",
                                   uid, int(time.time()), uid)}
    pick = None
    for n in dict.fromkeys((1, PF_POOL)):   # сначала просим одного, если он отложен, просим больше
        items = await pf_fetch(uid, n)
        if items is None: return None
        fresh = sorted([i for i in items if i["link"] not in hidden], key=lambda i: -float(i["price"] or 0))
        if fresh: pick = fresh[0]; break
        if not items: break
    if not pick: return None
    link = pick["link"]
    q("delete from pf_issued where user_id=? and rewarded=0 and link!=?", uid, link)
    q("insert or ignore into pf_issued(user_id,link) values(?,?)", uid, link)
    kb = InlineKeyboardBuilder()
    B(kb, "🔎 Перейти", "primary", url=link)
    B(kb, "✅ Подтвердить", "success", callback_data="pfcheck")
    B(kb, "« Назад в меню", callback_data="menu")
    B(kb, "➡️ Пропустить", callback_data="pfskip")
    kb.adjust(2, 2)
    nm = pf_name(link)
    return (f"Подпишись на канал{' ' + nm if nm else ''} и нажми «Подтвердить»\n\nВознаграждение: +{PF_REWARD}⭐\n\n"
            "<blockquote>⚠️ <b>Важно:</b> не отписывайтесь от каналов в течение 24 часов.</blockquote>"), kb.as_markup()

@dp.callback_query(F.data == "pfcheck")
async def cb_pfcheck(c: CallbackQuery):
    uid, total = c.from_user.id, 0.0
    for row in q("select link from pf_issued where user_id=? and rewarded=0", uid):
        try:
            ok = await pf_check(uid, row["link"])
        except Exception:
            return await c.answer("Сервис временно недоступен, попробуй позже", show_alert=True)
        if ok:
            amt = give(uid, PF_REWARD); total += amt
            q("update pf_issued set rewarded=? where user_id=? and link=?", amt, uid, row["link"])
    await c.answer(f"+{total:.2f}⭐ начислено!" if total else "Ты ещё не подписался", show_alert=True)
    t, kb = await fl_view(c.from_user) or await pf_view(c.from_user) or lk_view(uid) or task_view(uid)
    await show(c, t, kb, parse_mode="HTML")

@dp.callback_query(F.data == "pfskip")
async def cb_pfskip(c: CallbackQuery):
    uid, got = c.from_user.id, 0.0
    for row in q("select link from pf_issued where user_id=? and rewarded=0", uid):
        try:   # если пользователь уже подписался, сначала засчитываем награду
            if await pf_check(uid, row["link"]):
                amt = give(uid, PF_REWARD); got += amt
                q("update pf_issued set rewarded=? where user_id=? and link=?", amt, uid, row["link"])
        except Exception:
            pass
    for row in q("select link from pf_issued where user_id=? and rewarded=0", uid):
        q("insert or replace into pf_snooze(user_id,link,until) values(?,?,?)", uid, row["link"], int(time.time()) + PF_SNOOZE)
    q("delete from pf_issued where user_id=? and rewarded=0", uid)
    t, kb = await pf_view(c.from_user) or lk_view(uid) or task_view(uid)
    await show(c, t, kb, parse_mode="HTML")
    await c.answer(f"+{got:.2f}⭐ начислено!" if got else "Пропущено")

async def pf_hook(req):   # вебхук отписок PiarFlow
    if PF_SECRET and not hmac.compare_digest(req.query.get("key", ""), PF_SECRET):
        raise web.HTTPUnauthorized()
    try: d = await req.json()
    except Exception: return web.json_response({"ok": True})
    if not d.get("test") and d.get("status") == "unsubscribed":
        try: uid = int(d.get("tg_user_id"))
        except Exception: return web.json_response({"ok": True})
        link = str(d.get("offer_link") or "")
        row = q("select rewarded from pf_issued where user_id=? and link=? and rewarded>0", uid, link, one=True)
        if row:
            q("update users set stars=max(0, stars-?) where id=?", row["rewarded"], uid)
            q("delete from pf_issued where user_id=? and link=?", uid, link)
    return web.json_response({"ok": True})

@dp.callback_query(F.data == "ref")
async def cb_ref(c: CallbackQuery):
    uid = c.from_user.id; u = user(uid)
    link = f"https://t.me/{(await bot.me()).username}?start=ref_{uid}"
    n = q("select count(*) n from users where referrer=?", uid, one=True)["n"]
    await show(c,
        f"<b>Заработать звёзды</b>\nЗа каждого друга: {REF_REWARD}⭐ (после того как он выполнит {REF_AFTER} заданий)\n\n"
        f"Твоя ссылка:\n{link}\n\nПриглашено: {n}\nЗаработано: {u['ref_earned']:.2f}⭐",
        reply_markup=back().as_markup(), parse_mode="HTML"); await c.answer()

def task_view(uid):
    t = q("select * from tasks where id not in (select task_id from done where user_id=?) order by id limit 1", uid, one=True)
    kb = InlineKeyboardBuilder()
    if not t:
        B(kb, "« В меню", callback_data="menu")
        return "😔 Задания закончились. Загляни позже или пригласи друга!", kb.as_markup()
    B(kb, "🔎 Перейти", "primary", url="https://t.me/" + t["channel"].lstrip("@"))
    B(kb, "✅ Подтвердить", "success", callback_data=f"chk:{t['id']}")
    B(kb, "« В меню", callback_data="menu"); kb.adjust(2, 1)
    return (f"Подпишись на канал {t['channel']} и нажми «Подтвердить»\n\nВознаграждение: +{t['reward']}⭐\n\n"
            "⚠️ Не отписывайтесь 24 часа."), kb.as_markup()

async def fl_post(path, payload):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
        async with s.post(FL + path, headers={"Auth": FL_KEY}, json=payload) as r:
            if r.status != 200: raise RuntimeError(r.status)
            return await r.json()

def give(uid, amount):
    u = user(uid); amount = round(amount * (1 + PET_BONUS), 2)
    q("update users set stars=stars+?, tasks_done=tasks_done+1, xp=xp+5 where id=?", amount, uid)
    if u["tasks_done"] + 1 == REF_AFTER and u["referrer"]:
        q("update users set stars=stars+?, ref_earned=ref_earned+?, xp=xp+20 where id=?", REF_REWARD, REF_REWARD, u["referrer"])
    return amount

async def fl_view(tg_user):
    if not FL_KEY: return None
    try:
        r = await fl_post("/offers", {"tg_user_id": tg_user.id, "lang": tg_user.language_code or "ru",
                                      "is_premium": bool(tg_user.is_premium), "offers_limit": 4})
    except Exception:
        return None
    offers = r.get("offers", [])
    todo = [o for o in offers if not o.get("subscribed")]
    if r.get("status") != "not_ok" or not todo: return None
    for o in offers:
        q("insert or ignore into fl_issued(user_id,offer_id,link) values(?,?,?)", tg_user.id, o["offer_id"], o["link"])
    kb = InlineKeyboardBuilder()
    for o in todo: B(kb, "📢 " + o["name"], "primary", url=o["link"])
    B(kb, "✅ Проверить выполнение", "success", callback_data="flcheck")
    B(kb, "« В меню", callback_data="menu"); kb.adjust(1)
    return (f"Выполни задания (+{FL_REWARD}⭐ за каждое) и нажми «Проверить».\n\n"
            "⚠️ Не отписывайся в течение 3 дней, иначе награда будет отменена."), kb.as_markup()

@dp.callback_query(F.data == "tasks")
async def cb_tasks(c: CallbackQuery):
    t, kb = (await fl_view(c.from_user) or await pf_view(c.from_user)
             or lk_view(c.from_user.id) or task_view(c.from_user.id))
    await show(c, t, kb, parse_mode="HTML"); await c.answer()

@dp.callback_query(F.data == "flcheck")
async def cb_flcheck(c: CallbackQuery):
    uid, total = c.from_user.id, 0.0
    for row in q("select * from fl_issued where user_id=? and rewarded=0 order by rowid desc limit 10", uid):
        try:
            r = await fl_post("/check", {"tg_user_id": uid, "offer_id": row["offer_id"]})
        except Exception:
            return await c.answer("Сервис временно недоступен, попробуй позже", show_alert=True)
        if r.get("status") == "subscribed":
            amt = give(uid, FL_REWARD)
            q("update fl_issued set rewarded=? where user_id=? and offer_id=?", amt, uid, row["offer_id"]); total += amt
        elif r.get("status") == "offer_unavailable":
            q("delete from fl_issued where user_id=? and offer_id=?", uid, row["offer_id"])
    await c.answer(f"+{total:.2f}⭐ начислено!" if total else "Задания ещё не выполнены", show_alert=True)
    t, kb = await fl_view(c.from_user) or await pf_view(c.from_user) or lk_view(uid) or task_view(uid)
    await show(c, t, kb, parse_mode="HTML")

async def fl_hook(req):
    body = await req.read()
    exp = "sha256=" + hmac.new(FL_SECRET.encode(), body, hashlib.sha256).hexdigest()
    if not FL_SECRET or not hmac.compare_digest(req.headers.get("X-Flowly-Signature", ""), exp):
        raise web.HTTPUnauthorized()
    d = json.loads(body); eid = d.get("event_id")
    if eid:
        if q("select 1 from fl_events where id=?", eid, one=True): return web.Response(text="ok")
        q("insert into fl_events values(?)", eid)
    if d.get("status") == "unsubscribed":
        row = q("select * from fl_issued where user_id=? and link=? and rewarded>0", d["tg_user_id"], d["link"], one=True)
        if row:
            q("update users set stars=max(0, stars-?) where id=?", row["rewarded"], row["user_id"])
            q("update fl_issued set rewarded=-1 where user_id=? and offer_id=?", row["user_id"], row["offer_id"])
    return web.Response(text="ok")

async def linkni_hook(req):
    if not LK_SECRET or not hmac.compare_digest(req.query.get("key", ""), LK_SECRET):
        raise web.HTTPUnauthorized()
    try: d = await req.json()
    except Exception: return web.Response(text="ok")
    owner = str(d.get("sub_code") or "")
    if d.get("status") == "subscribed" and owner.isdigit() and d.get("sell_code") == LK_CODE and user(int(owner)):
        owner, now = int(owner), int(time.time())
        if q("select count(*) n from lk_log where owner=? and ts>?", owner, now - 86400, one=True)["n"] < LK_DAILY:
            q("insert into lk_log values(?,?,?)", owner, d.get("user_id"), now)
            q("update users set stars=stars+?, xp=xp+1 where id=?", LK_REWARD, owner)
    return web.Response(text="ok")

@dp.callback_query(F.data.startswith("chk:"))
async def cb_chk(c: CallbackQuery):
    uid, tid = c.from_user.id, int(c.data[4:])
    t = q("select * from tasks where id=?", tid, one=True)
    if not t: return await c.answer("Задание не найдено")
    if q("select 1 from done where user_id=? and task_id=?", uid, tid, one=True):
        return await c.answer("Уже выполнено")
    try:
        mem = await bot.get_chat_member(t["channel"], uid)
        ok = mem.status in ("member", "administrator", "creator")
    except Exception:
        ok = False
    if not ok: return await c.answer("Ты ещё не подписан", show_alert=True)
    u = user(uid); reward = round(t["reward"] * (1 + PET_BONUS), 2)
    q("insert into done values(?,?)", uid, tid)
    q("update users set stars=stars+?, tasks_done=tasks_done+1, xp=xp+5 where id=?", reward, uid)
    if u["tasks_done"] + 1 == REF_AFTER and u["referrer"]:
        q("update users set stars=stars+?, ref_earned=ref_earned+?, xp=xp+20 where id=?", REF_REWARD, REF_REWARD, u["referrer"])
    await c.answer(f"+{reward}⭐")
    t, kb = task_view(uid); await show(c, t, kb)

@dp.callback_query(F.data == "out")
async def cb_out(c: CallbackQuery):
    u = user(c.from_user.id); kb = InlineKeyboardBuilder()
    for a in (15, 25, 50, 100, 250, 500): B(kb, f"⭐ {a}", "success", callback_data=f"w:{a}")
    B(kb, "« Назад", callback_data="menu"); kb.adjust(2, 2, 2, 1)
    await show(c, f"<b>Вывод звёзд</b>\nБаланс: {u['stars']:.2f}⭐\nМинимум: {MIN_OUT}⭐",
               reply_markup=kb.as_markup(), parse_mode="HTML"); await c.answer()

@dp.callback_query(F.data.startswith("w:"))
async def cb_w(c: CallbackQuery):
    uid, amt = c.from_user.id, int(c.data[2:]); u = user(uid)
    if u["stars"] < amt: return await c.answer("Недостаточно звёзд", show_alert=True)
    q("update users set stars=stars-?, withdrawn=withdrawn+? where id=?", amt, amt, uid)
    q("insert into withdrawals(user_id,amount) values(?,?)", uid, amt)
    if ADMIN:
        await bot.send_message(ADMIN, f"Заявка на вывод: {amt}⭐ от @{c.from_user.username} ({uid})")
    await c.answer("Заявка отправлена!", show_alert=True)

@dp.callback_query(F.data == "top")
async def cb_top(c: CallbackQuery):
    rows = q("""select r.id, r.username, count(*) n from users u join users r on r.id=u.referrer
                where u.created>? group by r.id order by n desc limit 10""", int(time.time()) - 86400)
    txt = "<b>🏆 Топ по приглашениям за 24ч</b>\n\n" + ("\n".join(
        f"{i}. @{r['username'] or r['id']} — {r['n']}" for i, r in enumerate(rows, 1)) or "Пока пусто")
    await show(c, txt, back().as_markup(), parse_mode="HTML"); await c.answer()

@dp.message(Command("addtask"))
async def addtask(m: Message, command: CommandObject):
    if m.from_user.id != ADMIN: return
    ch, r = command.args.split(); q("insert into tasks(channel,reward) values(?,?)", ch, float(r))
    await m.answer("Добавлено")

# ---------- MINI APP API ----------
def auth(req):
    d = dict(parse_qsl(req.headers.get("X-Init-Data", "")))
    h = d.pop("hash", "")
    s = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if not h or not hmac.compare_digest(hmac.new(key, s.encode(), hashlib.sha256).hexdigest(), h):
        raise web.HTTPUnauthorized()
    uid = json.loads(d["user"])["id"]
    if not user(uid): raise web.HTTPUnauthorized()
    return uid

async def api_me(req):
    uid = auth(req); u = user(uid)
    tasks = q("select channel,reward from tasks where id not in (select task_id from done where user_id=?)", uid)
    return web.json_response({
        "id": uid, "name": u["username"] or str(uid), "stars": round(u["stars"], 2), "shards": u["shards"],
        "xp": u["xp"], "level": min(10, u["xp"] // 50 + 1), "tasks_done": u["tasks_done"],
        "refs": q("select count(*) n from users where referrer=?", uid, one=True)["n"],
        "ref_earned": round(u["ref_earned"], 2), "withdrawn": u["withdrawn"], "min_out": MIN_OUT,
        "case_left": max(0, u["last_case"] + 43200 - int(time.time())),
        "bot": (await bot.me()).username, "tasks": [dict(t) for t in tasks]})

async def api_case(req):
    uid = auth(req); u = user(uid); now = int(time.time())
    if u["last_case"] + 43200 > now: return web.json_response({"error": "Кейс ещё не готов"})
    shards, xp = random.choice([5, 10, 10, 15, 20, 30, 50]), random.randint(3, 10)
    q("update users set shards=shards+?, xp=xp+?, last_case=? where id=?", shards, xp, now, uid)
    return web.json_response({"shards": shards, "xp": xp})

async def index(req): return web.FileResponse("webapp/index.html")

async def main():
    # убираем кнопку «Меню» со списком команд
    try:
        await bot.delete_my_commands()
        await bot.set_chat_menu_button(menu_button=MenuButtonDefault())
    except Exception:
        pass
    app = web.Application()
    app.add_routes([web.get("/", index), web.post("/api/me", api_me), web.post("/api/case", api_case),
                    web.post("/flowly/webhook", fl_hook), web.post("/linkni/webhook", linkni_hook),
                    web.post("/piarflow/webhook", pf_hook)])
    runner = web.AppRunner(app); await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
