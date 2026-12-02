import asyncio
import logging
import os
import time
from collections import Counter, defaultdict
from datetime import date, timedelta

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

TOKEN = os.getenv("BOT_TOKEN")
API_KEY = os.getenv("API_FOOTBALL_KEY")
API_HOST = os.getenv("API_FOOTBALL_HOST", "v3.football.api-sports.io")
TZ = os.getenv("TIMEZONE", "Europe/Kyiv")

# id топ-ліг в API-Football: ЛЧ, ЛЄ, ЛК, АПЛ, Ла Ліга, Серія А, Бундесліга, Ліга 1, УПЛ
TOP_LEAGUES = {2, 3, 848, 39, 140, 135, 78, 61, 333}
DAYS = {0: "Сьогодні", 1: "Завтра", 2: "Післязавтра"}
CACHE_TTL = 600  # сек. Економимо ліміт запитів (100/добу на free)

dp = Dispatcher()
state: dict[int, dict] = defaultdict(dict)
cache: dict[str, tuple[float, list]] = {}


def headers() -> dict:
    if "rapidapi" in API_HOST:
        return {"x-rapidapi-key": API_KEY, "x-rapidapi-host": API_HOST}
    return {"x-apisports-key": API_KEY}


async def fetch_fixtures(day: date) -> list[dict]:
    key = day.isoformat()
    hit = cache.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]

    url = f"https://{API_HOST}/fixtures"
    params = {"date": key, "timezone": TZ}
    async with aiohttp.ClientSession(headers=headers()) as s:
        async with s.get(url, params=params, timeout=20) as r:
            data = await r.json()

    errors = data.get("errors")
    if errors:  # API повертає 200 навіть з помилкою
        raise RuntimeError(str(errors))

    items = data.get("response", [])
    cache[key] = (time.time(), items)
    return items


def days_kb():
    kb = InlineKeyboardBuilder()
    for off, title in DAYS.items():
        kb.button(text=title, callback_data=f"d:{off}")
    kb.adjust(3)
    return kb.as_markup()


def countries_kb(countries: list[str], has_top: bool):
    kb = InlineKeyboardBuilder()
    if has_top:
        kb.button(text="⭐ Топ-ліги", callback_data="top")
    kb.button(text="📋 Усі матчі", callback_data="all")
    for i, c in enumerate(countries):
        kb.button(text=c, callback_data=f"c:{i}")
    kb.button(text="🔄 Інший день", callback_data="restart")
    kb.adjust(2, 2)
    return kb.as_markup()


def leagues_kb(leagues: list[str]):
    kb = InlineKeyboardBuilder()
    kb.button(text="📋 Усі ліги країни", callback_data="l:all")
    for i, name in enumerate(leagues):
        kb.button(text=name[:40], callback_data=f"l:{i}")
    kb.button(text="⬅️ До країн", callback_data="back")
    kb.adjust(1)
    return kb.as_markup()


def format_fixtures(items: list[dict]) -> list[str]:
    by_league = defaultdict(list)
    for f in items:
        lg = f["league"]
        by_league[f"{lg['country']} — {lg['name']}"].append(f)

    chunks, cur = [], ""
    for league, fx in by_league.items():
        block = f"🏆 <b>{league}</b>\n"
        for f in sorted(fx, key=lambda x: x["fixture"]["timestamp"]):
            t = f["fixture"]["date"][11:16]
            h, a = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
            gh, ga = f["goals"]["home"], f["goals"]["away"]
            st = f["fixture"]["status"]["short"]
            score = f" <b>{gh}:{ga}</b>" if gh is not None else ""
            live = " 🔴" if st in ("1H", "HT", "2H", "ET", "P", "LIVE") else ""
            block += f"  {t}  {h} — {a}{score}{live}\n"
        block += "\n"
        if len(cur) + len(block) > 3800:
            chunks.append(cur)
            cur = ""
        cur += block
    if cur:
        chunks.append(cur)
    return chunks


async def send_matches(c: CallbackQuery, items: list[dict]):
    if not items:
        return await c.message.answer("Матчів не знайдено.")
    for chunk in format_fixtures(items):
        await c.message.answer(chunk, parse_mode="HTML")


@dp.message(CommandStart())
async def start(m: Message):
    state[m.from_user.id].clear()
    await m.answer("⚽ На який день показати матчі?", reply_markup=days_kb())


@dp.callback_query(F.data == "restart")
async def restart(c: CallbackQuery):
    state[c.from_user.id].clear()
    await c.message.edit_text("⚽ На який день показати матчі?", reply_markup=days_kb())
    await c.answer()


@dp.callback_query(F.data.startswith("d:"))
async def pick_day(c: CallbackQuery):
    day = date.today() + timedelta(days=int(c.data[2:]))
    await c.answer("Завантажую…")
    try:
        items = await fetch_fixtures(day)
    except Exception as ex:
        logging.exception(ex)
        return await c.message.edit_text(
            f"Помилка API 😕\n<code>{str(ex)[:300]}</code>",
            parse_mode="HTML",
            reply_markup=days_kb(),
        )
    if not items:
        return await c.message.edit_text(
            f"На {day:%d.%m.%Y} матчів немає.", reply_markup=days_kb()
        )

    counts = Counter(f["league"]["country"] for f in items)
    countries = [name for name, _ in counts.most_common(30)]
    state[c.from_user.id] = {"items": items, "countries": countries, "day": day}
    has_top = any(f["league"]["id"] in TOP_LEAGUES for f in items)
    await c.message.edit_text(
        f"{day:%d.%m.%Y}: матчів — {len(items)}.\nОбери фільтр:",
        reply_markup=countries_kb(countries, has_top),
    )


@dp.callback_query(F.data == "back")
async def back(c: CallbackQuery):
    st = state[c.from_user.id]
    if "items" not in st:
        return await c.answer("Натисни /start", show_alert=True)
    has_top = any(f["league"]["id"] in TOP_LEAGUES for f in st["items"])
    await c.message.edit_text(
        "Обери фільтр:", reply_markup=countries_kb(st["countries"], has_top)
    )
    await c.answer()


@dp.callback_query(F.data.in_({"top", "all"}))
async def top_or_all(c: CallbackQuery):
    st = state[c.from_user.id]
    if "items" not in st:
        return await c.answer("Натисни /start", show_alert=True)
    items = st["items"]
    if c.data == "top":
        items = [f for f in items if f["league"]["id"] in TOP_LEAGUES]
    await c.answer()
    await send_matches(c, items)


@dp.callback_query(F.data.startswith("c:"))
async def pick_country(c: CallbackQuery):
    st = state[c.from_user.id]
    if "items" not in st:
        return await c.answer("Натисни /start", show_alert=True)
    country = st["countries"][int(c.data[2:])]
    items = [f for f in st["items"] if f["league"]["country"] == country]
    leagues = sorted({f["league"]["name"] for f in items})
    st.update(country=country, leagues=leagues)
    await c.message.edit_text(
        f"{country}: обери лігу", reply_markup=leagues_kb(leagues)
    )
    await c.answer()


@dp.callback_query(F.data.startswith("l:"))
async def pick_league(c: CallbackQuery):
    st = state[c.from_user.id]
    if "country" not in st:
        return await c.answer("Натисни /start", show_alert=True)
    items = [f for f in st["items"] if f["league"]["country"] == st["country"]]
    if c.data[2:] != "all":
        name = st["leagues"][int(c.data[2:])]
        items = [f for f in items if f["league"]["name"] == name]
    await c.answer()
    await send_matches(c, items)


async def main():
    logging.basicConfig(level=logging.INFO)
    if not TOKEN or not API_KEY:
        raise SystemExit("Задай BOT_TOKEN і API_FOOTBALL_KEY")
    bot = Bot(TOKEN)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
