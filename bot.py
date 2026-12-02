import asyncio
import logging
import os
from collections import defaultdict
from datetime import date, timedelta

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

TOKEN = os.getenv("BOT_TOKEN")  # токен від @BotFather
API = "https://www.thesportsdb.com/api/v1/json/3"  # 3 = безкоштовний тестовий ключ

SPORTS = {
    "Soccer": "⚽ Футбол",
    "Basketball": "🏀 Баскетбол",
    "Ice Hockey": "🏒 Хокей",
    "Tennis": "🎾 Теніс",
    "Fighting": "🥊 Єдиноборства",
    "American Football": "🏈 Амер. футбол",
    "Baseball": "⚾ Бейсбол",
}
DAYS = {0: "Сьогодні", 1: "Завтра", 2: "Післязавтра"}

dp = Dispatcher()
state: dict[int, dict] = defaultdict(dict)  # стан кожного користувача


async def fetch_events(sport: str, day: date) -> list[dict]:
    url = f"{API}/eventsday.php"
    params = {"d": day.isoformat(), "s": sport}
    async with aiohttp.ClientSession() as session:
        async with session.get(url, params=params, timeout=15) as r:
            data = await r.json()
    return data.get("events") or []


def sports_kb():
    kb = InlineKeyboardBuilder()
    for key, title in SPORTS.items():
        kb.button(text=title, callback_data=f"s:{key}")
    kb.adjust(2)
    return kb.as_markup()


def days_kb():
    kb = InlineKeyboardBuilder()
    for offset, title in DAYS.items():
        kb.button(text=title, callback_data=f"d:{offset}")
    kb.button(text="⬅️ Назад", callback_data="restart")
    kb.adjust(3, 1)
    return kb.as_markup()


def leagues_kb(leagues: list[str]):
    kb = InlineKeyboardBuilder()
    kb.button(text="📋 Усі ліги", callback_data="l:all")
    for i, name in enumerate(leagues):
        kb.button(text=name[:40], callback_data=f"l:{i}")
    kb.button(text="🔄 Почати спочатку", callback_data="restart")
    kb.adjust(1)
    return kb.as_markup()


def format_events(events: list[dict]) -> list[str]:
    """Групує по лігах і ріже на повідомлення < 4096 символів."""
    by_league = defaultdict(list)
    for e in events:
        by_league[e.get("strLeague") or "Інше"].append(e)

    chunks, current = [], ""
    for league, items in by_league.items():
        block = f"🏆 <b>{league}</b>\n"
        for e in sorted(items, key=lambda x: x.get("strTime") or ""):
            t = (e.get("strTime") or "--:--")[:5]
            name = e.get("strEvent") or "—"
            block += f"  {t}  {name}\n"
        block += "\n"
        if len(current) + len(block) > 3800:
            chunks.append(current)
            current = ""
        current += block
    if current:
        chunks.append(current)
    return chunks


@dp.message(CommandStart())
async def start(m: Message):
    state[m.from_user.id].clear()
    await m.answer("Привіт! Обери вид спорту:", reply_markup=sports_kb())


@dp.callback_query(F.data == "restart")
async def restart(c: CallbackQuery):
    state[c.from_user.id].clear()
    await c.message.edit_text("Обери вид спорту:", reply_markup=sports_kb())
    await c.answer()


@dp.callback_query(F.data.startswith("s:"))
async def pick_sport(c: CallbackQuery):
    sport = c.data[2:]
    state[c.from_user.id]["sport"] = sport
    await c.message.edit_text(
        f"{SPORTS[sport]}\nНа який день?", reply_markup=days_kb()
    )
    await c.answer()


@dp.callback_query(F.data.startswith("d:"))
async def pick_day(c: CallbackQuery):
    st = state[c.from_user.id]
    if "sport" not in st:
        return await c.answer("Натисни /start", show_alert=True)

    day = date.today() + timedelta(days=int(c.data[2:]))
    await c.answer("Завантажую…")
    try:
        events = await fetch_events(st["sport"], day)
    except Exception as ex:
        logging.exception(ex)
        return await c.message.edit_text(
            "Не вдалося отримати дані 😕 Спробуй пізніше.", reply_markup=days_kb()
        )

    if not events:
        return await c.message.edit_text(
            f"На {day:%d.%m.%Y} подій не знайдено.", reply_markup=days_kb()
        )

    leagues = sorted({e.get("strLeague") or "Інше" for e in events})
    st.update(events=events, leagues=leagues, day=day)
    await c.message.edit_text(
        f"Знайдено подій: {len(events)} ({day:%d.%m.%Y}).\nОбери лігу:",
        reply_markup=leagues_kb(leagues),
    )


@dp.callback_query(F.data.startswith("l:"))
async def pick_league(c: CallbackQuery):
    st = state[c.from_user.id]
    if "events" not in st:
        return await c.answer("Натисни /start", show_alert=True)

    choice = c.data[2:]
    events = st["events"]
    if choice != "all":
        league = st["leagues"][int(choice)]
        events = [e for e in events if (e.get("strLeague") or "Інше") == league]

    await c.answer()
    for chunk in format_events(events):
        await c.message.answer(chunk, parse_mode="HTML")
    await c.message.answer(
        "Час вказано за UTC. Що далі?", reply_markup=leagues_kb(st["leagues"])
    )


async def main():
    logging.basicConfig(level=logging.INFO)
    if not TOKEN:
        raise SystemExit("Не задано BOT_TOKEN")
    bot = Bot(TOKEN)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
