"""
Telegram Mini App: чек-листы смены + график выходных.
Один процесс: веб-сервер (страница + API) и бот (кнопка «Открыть»).

Переменные окружения:
  BOT_TOKEN   токен от @BotFather
  OWNER_IDS   Telegram ID руководителей через запятую (@userinfobot)
  STAFF_CODE  код доступа для сотрудников
  WEBAPP_URL  публичный HTTPS-адрес приложения (https://...)
  PORT        порт (по умолчанию 8080)
"""
import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import (InlineKeyboardButton, InlineKeyboardMarkup,
                           MenuButtonWebApp, Message, WebAppInfo)

BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_IDS = {int(x) for x in os.getenv("OWNER_IDS", "").split(",") if x.strip()}
STAFF_CODE = os.getenv("STAFF_CODE", "1234")
WEBAPP_URL = os.getenv("WEBAPP_URL", "")
PORT = int(os.getenv("PORT", "8080"))
BASE = Path(__file__).parent

# число пунктов в чек-листах; должно совпадать с index.html
SIZES = {"open": 34, "close": 38}
TITLES = {"open": "Открытие", "close": "Закрытие"}

db = sqlite3.connect(BASE / "data.db", check_same_thread=False)
db.executescript("""
CREATE TABLE IF NOT EXISTS users(tg_id INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT NOT NULL);
""")
db.commit()


# ---------- авторизация через Telegram initData ----------
def verify_init_data(init_data: str):
    try:
        data = dict(parse_qsl(init_data, keep_blank_values=True))
        got = data.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, got):
            return None
        if time.time() - int(data.get("auth_date", 0)) > 86400:
            return None
        return json.loads(data["user"])["id"]
    except Exception:
        return None


def user_name(tg_id):
    r = db.execute("SELECT name FROM users WHERE tg_id=?", (tg_id,)).fetchone()
    return r[0] if r else None


def all_runs():
    rows = db.execute("SELECT id, data FROM runs ORDER BY id DESC LIMIT 60").fetchall()
    return {i: json.loads(d) for i, d in rows}


def get_sched():
    r = db.execute("SELECT v FROM kv WHERE k='sched'").fetchone()
    return json.loads(r[0]) if r else {"staff": [], "off": {}}


def auth(request):
    uid = verify_init_data(request.headers.get("X-Init-Data", ""))
    if uid is None:
        raise web.HTTPUnauthorized(text=json.dumps({"error": "auth"}),
                                   content_type="application/json")
    return uid


# ---------- API ----------
async def index(request):
    return web.FileResponse(BASE / "static" / "index.html")


async def state(request):
    uid = auth(request)
    name = user_name(uid)
    owner = uid in OWNER_IDS
    return web.json_response({
        "me": {"id": uid, "name": name or "", "owner": owner, "registered": bool(name)},
        "runs": all_runs(), "sched": get_sched()})


async def register(request):
    uid = auth(request)
    body = await request.json()
    name = str(body.get("name", "")).strip()[:30]
    if not name:
        return web.json_response({"ok": False, "error": "Введите имя"})
    if not user_name(uid) and uid not in OWNER_IDS and str(body.get("code", "")).strip() != STAFF_CODE:
        return web.json_response({"ok": False, "error": "Неверный код доступа"})
    db.execute("INSERT OR REPLACE INTO users(tg_id,name) VALUES(?,?)", (uid, name))
    db.commit()
    return web.json_response({"ok": True})


async def toggle(request):
    uid = auth(request)
    name = user_name(uid)
    if not name:
        return web.json_response({"error": "register"}, status=403)
    b = await request.json()
    kind, idx, on = b.get("kind"), b.get("idx"), bool(b.get("on"))
    if kind not in SIZES or not isinstance(idx, int) or not 0 <= idx < SIZES[kind]:
        return web.json_response({"error": "bad"}, status=400)
    now = datetime.now(timezone.utc)
    date = now.strftime("%Y-%m-%d")  # UTC-дата = дата смены в Ташкенте (UTC+5, смена до 05:00)
    rid = f"{date}_{kind}"
    row = db.execute("SELECT data FROM runs WHERE id=?", (rid,)).fetchone()
    run = json.loads(row[0]) if row else {
        "date": date, "kind": kind, "startedBy": name,
        "startedAt": now.isoformat(), "checks": {}}
    run["checks"][str(idx)] = {"on": True, "by": name, "at": now.isoformat()} if on else {"on": False}
    done = sum(1 for c in run["checks"].values() if c.get("on"))
    if done == SIZES[kind] and not run.get("notified"):
        run["notified"] = True
        for oid in OWNER_IDS:
            try:
                await request.app["bot"].send_message(
                    oid, f"✅ {TITLES[kind]}: 100%\nСмена: {run['startedBy']}, {date}")
            except Exception:
                pass
    db.execute("INSERT OR REPLACE INTO runs(id,data) VALUES(?,?)", (rid, json.dumps(run, ensure_ascii=False)))
    db.commit()
    return web.json_response({"runs": all_runs()})


async def save_sched(request):
    uid = auth(request)
    if uid not in OWNER_IDS:
        return web.json_response({"error": "forbidden"}, status=403)
    s = (await request.json()).get("sched")
    if not isinstance(s, dict) or not isinstance(s.get("staff"), list) or not isinstance(s.get("off"), dict):
        return web.json_response({"error": "bad"}, status=400)
    db.execute("INSERT OR REPLACE INTO kv(k,v) VALUES('sched',?)", (json.dumps(s, ensure_ascii=False),))
    db.commit()
    return web.json_response({"ok": True})


# ---------- бот ----------
dp = Dispatcher()


@dp.message(CommandStart())
async def start(m: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📋 Открыть чек-листы", web_app=WebAppInfo(url=WEBAPP_URL))]])
    await m.answer("Нажмите кнопку, чтобы открыть чек-листы смены и график 👇", reply_markup=kb)


async def main():
    bot = Bot(BOT_TOKEN)
    app = web.Application()
    app["bot"] = bot
    app.add_routes([web.get("/", index), web.get("/api/state", state),
                    web.post("/api/register", register), web.post("/api/toggle", toggle),
                    web.post("/api/sched", save_sched)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    if WEBAPP_URL:
        await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
            text="Чек-листы", web_app=WebAppInfo(url=WEBAPP_URL)))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
