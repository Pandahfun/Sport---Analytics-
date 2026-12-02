import asyncio
import html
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
from anthropic import AsyncAnthropic


def env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip().strip('"').strip("'")


TOKEN = env("BOT_TOKEN")
API_KEY = env("API_FOOTBALL_KEY")
API_HOST = env("API_FOOTBALL_HOST", "v3.football.api-sports.io")
TZ = env("TIMEZONE", "Europe/Kyiv")
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY")
ANTHROPIC_MODEL = env("ANTHROPIC_MODEL", "claude-haiku-5-5")

# id топ-ліг в API-Football: ЛЧ, ЛЄ, ЛК, АПЛ, Ла Ліга, Серія А, Бундесліга, Ліга 1, УПЛ
TOP_LEAGUES = {2, 3, 848, 39, 140, 135, 78, 61, 333}
# ліги, в яких шукаємо серії (за таблицею)
STREAK_LEAGUES = {
    39: "АПЛ",
    140: "Ла Ліга",
    135: "Серія A",
    78: "Бундесліга",
    61: "Ліга 1",
    333: "УПЛ",
}
DAYS = {0: "Сьогодні", 1: "Завтра", 2: "Післязавтра"}
KINDS = {
    "L": ("🔴", "поразок поспіль"),
    "W": ("🟢", "перемог поспіль"),
    "NW": ("🟠", "матчів без перемог"),
    "NL": ("🔵", "матчів без поразок"),
}
KIND_BUTTONS = {
    "L": "🔴 Програють",
    "W": "🟢 Перемагають",
    "NW": "🟠 Без перемог",
    "NL": "🔵 Без поразок",
}
CACHE_TTL = 600
LONG_TTL = 6 * 3600
DEEP_LIMIT = 12  # макс. команд для точного підрахунку серії за раз

dp = Dispatcher()
state: dict[int, dict] = defaultdict(dict)
cache: dict[str, tuple[float, object]] = {}
ai_last: dict[int, float] = {}  # антиспам для AI-кнопки
AI_COOLDOWN = 30  # сек.
AI_MAX_TEAMS = 20


# ---------- API ----------
def headers() -> dict:
    if "rapidapi" in API_HOST:
        return {"x-rapidapi-key": API_KEY, "x-rapidapi-host": API_HOST}
    return {"x-apisports-key": API_KEY}


async def api_get(path: str, params: dict) -> list:
    url = f"https://{API_HOST}/{path}"
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(headers=headers()) as s:
        async with s.get(url, params=params, timeout=timeout) as r:
            data = await r.json()
    if data.get("errors"):  # API повертає 200 навіть з помилкою
        raise RuntimeError(str(data["errors"]))
    return data.get("response", [])


async def cached(key: str, ttl: int, fn):
    hit = cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = await fn()
    cache[key] = (time.time(), val)
    return val


async def fetch_fixtures(day: date) -> list[dict]:
    return await cached(
        f"fx:{day}",
        CACHE_TTL,
        lambda: api_get("fixtures", {"date": day.isoformat(), "timezone": TZ}),
    )


# ---------- Алгоритм серій ----------
def current_season() -> int:
    t = date.today()
    return t.year if t.month >= 7 else t.year - 1


def streak_len(seq, kind: str) -> int:
    """Скільки останніх матчів підряд підходять під тип серії.
    seq — результати від старих до нових, напр. 'WLLDL'."""
    pred = {
        "W": lambda x: x == "W",
        "L": lambda x: x == "L",
        "NW": lambda x: x != "W",
        "NL": lambda x: x != "L",
    }[kind]
    n = 0
    for ch in reversed(seq):
        if pred(ch):
            n += 1
        else:
            break
    return n


async def league_forms(league_id: int, season: int) -> list[dict]:
    res = await cached(
        f"st:{league_id}:{season}",
        LONG_TTL,
        lambda: api_get("standings", {"league": league_id, "season": season}),
    )
    teams = []
    for r in res:
        for group in r["league"]["standings"]:
            for t in group:
                teams.append(
                    {
                        "id": t["team"]["id"],
                        "name": t["team"]["name"],
                        "form": t.get("form") or "",
                        "league": STREAK_LEAGUES.get(league_id, r["league"]["name"]),
                    }
                )
    return teams


async def team_results(team_id: int) -> list[str]:
    """Результати останніх матчів команди у всіх турнірах (старі → нові)."""
    fx = await cached(
        f"tf:{team_id}",
        LONG_TTL,
        lambda: api_get("fixtures", {"team": team_id, "last": 20}),
    )
    fx = [f for f in fx if f["fixture"]["status"]["short"] in ("FT", "AET", "PEN")]
    fx.sort(key=lambda f: f["fixture"]["timestamp"])
    out = []
    for f in fx:
        home, away = f["teams"]["home"], f["teams"]["away"]
        side = home if home["id"] == team_id else away
        w = side["winner"]
        out.append("W" if w is True else "L" if w is False else "D")
    return out


async def find_streaks(kind: str, min_len: int):
    season = current_season()
    found, errors = [], []

    for lid, lname in STREAK_LEAGUES.items():
        try:
            teams = await league_forms(lid, season)
        except Exception as ex:
            errors.append(f"{lname}: {str(ex)[:120]}")
            continue
        for t in teams:
            n = streak_len(t["form"], kind)
            if n >= min_len:
                found.append({**t, "n": n, "plus": False})

    # у таблиці форма = останні 5 матчів. Якщо серія заповнила всі 5 —
    # дорахуємо реальну довжину по всіх турнірах.
    deep = [t for t in found if t["n"] >= 5 and t["n"] == len(t["form"])]
    for i, t in enumerate(deep):
        t["plus"] = True
        if i >= DEEP_LIMIT:
            continue
        try:
            res = await team_results(t["id"])
            n = streak_len(res, kind)
            if n >= t["n"]:
                t["n"], t["plus"] = n, False
        except Exception as ex:
            logging.warning("deep check failed for %s: %s", t["name"], ex)

    found.sort(key=lambda t: (-t["n"], t["league"], t["name"]))
    return found, errors


def format_streaks(found: list[dict], kind: str) -> list[str]:
    emoji, label = KINDS[kind]
    if not found:
        return ["Нікого не знайдено 🤷"]
    chunks, cur = [], ""
    for t in found:
        n = f"{t['n']}{'+' if t['plus'] else ''}"
        line = f"{emoji} <b>{html.escape(t['name'])}</b> — {n} {label} <i>({t['league']})</i>\n"
        if len(cur) + len(line) > 3800:
            chunks.append(cur)
            cur = ""
        cur += line
    if cur:
        chunks.append(cur)
    return chunks


# ---------- Claude AI ----------
AI_SYSTEM = (
    "Ти футбольний аналітик. Тобі дають список команд із серіями результатів. "
    "Аналізуй ТІЛЬКИ надані дані. Не вигадуй травми, трансфери, склади, новини "
    "чи результати, яких немає в даних. Якщо даних замало для висновку — так і скажи. "
    "Не гарантуй результатів і не давай порад зі ставок як певних. "
    "Відповідай українською, коротко, простим текстом без markdown-розмітки. Структура:\n"
    "1) Загальна картина (2-3 речення).\n"
    "2) 3-5 найцікавіших команд: по одному реченню на кожну.\n"
    "3) На що звернути увагу далі: обережні міркування "
    "(наприклад, регресія до середнього, тривалість серії), без категоричності."
)


def build_ai_prompt(kind: str, found: list[dict]) -> str:
    _, label = KINDS[kind]
    lines = []
    for t in found[:AI_MAX_TEAMS]:
        n = f"{t['n']}{'+ (щонайменше)' if t['plus'] else ''}"
        lines.append(
            f"- {t['name']} ({t['league']}): {n} {label}; форма за 5 матчів: {t['form'] or '—'}"
        )
    return (
        f"Тип серії: {label}.\n"
        f"Дата: {date.today():%d.%m.%Y}.\n"
        "Команди (форма: W=перемога, D=нічия, L=поразка; зліва найстаріший матч):\n"
        + "\n".join(lines)
    )


async def ask_claude(kind: str, found: list[dict]) -> str:
    client = AsyncAnthropic(api_key=ANTHROPIC_API_KEY)
    resp = await client.messages.create(
        model=ANTHROPIC_MODEL,
        max_tokens=900,
        system=AI_SYSTEM,
        messages=[{"role": "user", "content": build_ai_prompt(kind, found)}],
    )
    return "".join(b.text for b in resp.content if b.type == "text").strip()


def split_text(text: str, size: int = 4000) -> list[str]:
    parts, cur = [], ""
    for para in text.split("\n"):
        if len(cur) + len(para) + 1 > size:
            parts.append(cur)
            cur = ""
        cur += para + "\n"
    if cur.strip():
        parts.append(cur)
    return parts or ["—"]


# ---------- Клавіатури ----------
def days_kb():
    kb = InlineKeyboardBuilder()
    for off, title in DAYS.items():
        kb.button(text=title, callback_data=f"d:{off}")
    kb.button(text="🔥 Серії команд", callback_data="streak")
    kb.adjust(3, 1)
    return kb.as_markup()


def result_kb(with_ai: bool):
    kb = InlineKeyboardBuilder()
    if with_ai:
        kb.button(text="🧠 AI-аналіз", callback_data="ai")
    kb.button(text="⬅️ Меню", callback_data="restart")
    kb.adjust(1)
    return kb.as_markup()


def kinds_kb():
    kb = InlineKeyboardBuilder()
    for k, title in KIND_BUTTONS.items():
        kb.button(text=title, callback_data=f"st:{k}")
    kb.button(text="⬅️ Назад", callback_data="restart")
    kb.adjust(2, 2, 1)
    return kb.as_markup()


def minlen_kb(kind: str):
    kb = InlineKeyboardBuilder()
    for n in (3, 4, 5):
        kb.button(text=f"{n}+", callback_data=f"sm:{kind}:{n}")
    kb.button(text="⬅️ Назад", callback_data="streak")
    kb.adjust(3, 1)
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


# ---------- Форматування матчів ----------
def format_fixtures(items: list[dict]) -> list[str]:
    by_league = defaultdict(list)
    for f in items:
        lg = f["league"]
        by_league[f"{lg['country']} — {lg['name']}"].append(f)

    chunks, cur = [], ""
    for league, fx in by_league.items():
        block = f"🏆 <b>{html.escape(league)}</b>\n"
        for f in sorted(fx, key=lambda x: x["fixture"]["timestamp"]):
            t = f["fixture"]["date"][11:16]
            h = html.escape(f["teams"]["home"]["name"])
            a = html.escape(f["teams"]["away"]["name"])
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


# ---------- Хендлери ----------
@dp.message(CommandStart())
async def start(m: Message):
    state[m.from_user.id].clear()
    await m.answer("⚽ Що показати?", reply_markup=days_kb())


@dp.callback_query(F.data == "restart")
async def restart(c: CallbackQuery):
    state[c.from_user.id].clear()
    await c.message.edit_text("⚽ Що показати?", reply_markup=days_kb())
    await c.answer()


# --- серії ---
@dp.callback_query(F.data == "streak")
async def streak_menu(c: CallbackQuery):
    await c.message.edit_text(
        "🔥 Яку серію шукаємо?\n(топ-5 ліг Європи + УПЛ)", reply_markup=kinds_kb()
    )
    await c.answer()


@dp.callback_query(F.data.startswith("st:"))
async def streak_kind(c: CallbackQuery):
    kind = c.data[3:]
    await c.message.edit_text(
        f"{KIND_BUTTONS[kind]}\nМінімальна довжина серії:", reply_markup=minlen_kb(kind)
    )
    await c.answer()


@dp.callback_query(F.data.startswith("sm:"))
async def streak_run(c: CallbackQuery):
    _, kind, n = c.data.split(":")
    await c.answer()
    await c.message.edit_text("⏳ Аналізую таблиці й результати…")
    try:
        found, errors = await find_streaks(kind, int(n))
    except Exception as ex:
        logging.exception(ex)
        return await c.message.edit_text(
            f"Помилка 😕\n<code>{html.escape(str(ex)[:300])}</code>",
            parse_mode="HTML",
            reply_markup=days_kb(),
        )

    state[c.from_user.id]["streak"] = {"kind": kind, "found": found}
    with_ai = bool(found) and bool(ANTHROPIC_API_KEY)
    chunks = format_streaks(found, kind)
    if errors:
        chunks[-1] += "\n⚠️ " + html.escape("; ".join(errors))[:500]
    for i, ch in enumerate(chunks):
        kw = {"reply_markup": result_kb(with_ai)} if i == len(chunks) - 1 else {}
        if i == 0:
            await c.message.edit_text(ch, parse_mode="HTML", **kw)
        else:
            await c.message.answer(ch, parse_mode="HTML", **kw)


@dp.callback_query(F.data == "ai")
async def ai_analysis(c: CallbackQuery):
    uid = c.from_user.id
    st = state[uid].get("streak")
    if not st or not st["found"]:
        return await c.answer("Спочатку знайди серії", show_alert=True)
    if not ANTHROPIC_API_KEY:
        return await c.answer("AI не налаштовано", show_alert=True)
    if time.time() - ai_last.get(uid, 0) < AI_COOLDOWN:
        return await c.answer("Зачекай трохи ⏳", show_alert=True)
    ai_last[uid] = time.time()

    await c.answer()
    wait = await c.message.answer("🧠 Claude аналізує…")
    try:
        text = await ask_claude(st["kind"], st["found"])
    except Exception as ex:
        logging.exception(ex)
        return await wait.edit_text(f"AI-помилка 😕 {str(ex)[:200]}")

    parts = split_text(text)
    await wait.edit_text(parts[0])
    for part in parts[1:]:
        await c.message.answer(part)


# --- матчі ---
@dp.callback_query(F.data.startswith("d:"))
async def pick_day(c: CallbackQuery):
    day = date.today() + timedelta(days=int(c.data[2:]))
    await c.answer("Завантажую…")
    try:
        items = await fetch_fixtures(day)
    except Exception as ex:
        logging.exception(ex)
        return await c.message.edit_text(
            f"Помилка API 😕\n<code>{html.escape(str(ex)[:300])}</code>",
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
    await c.message.edit_text(f"{country}: обери лігу", reply_markup=leagues_kb(leagues))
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
