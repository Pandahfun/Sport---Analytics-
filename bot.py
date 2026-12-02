import asyncio
import html
import json
import logging
import os
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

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
HISTORY_DAYS = int(env("HISTORY_DAYS", "35"))  # скільки днів історії збираємо
HISTORY_FILE = env("HISTORY_FILE", "history.json")
REQUEST_GAP = float(env("REQUEST_GAP", "6.5"))  # пауза між запитами (ліміт ~10/хв на free)
DAILY_BUDGET = int(env("DAILY_BUDGET", "70"))  # скільки запитів на добу може з'їсти завантажувач
STALE_AFTER = 6 * 3600  # вчора/сьогодні оновлюємо раз на 6 год

dp = Dispatcher()
state: dict[int, dict] = defaultdict(dict)
cache: dict[str, tuple[float, object]] = {}
history: dict[str, list] = {}  # "2026-12-01" -> компактні завершені матчі
refreshed: dict[str, float] = {}
history_status = {"running": False, "loaded": 0, "total": 0, "error": None, "floor": None}
api_calls = {"day": "", "n": 0}
bg_tasks: set = set()
ai_last: dict[int, float] = {}  # антиспам для AI-кнопки
AI_COOLDOWN = 30  # сек.
AI_MAX_TEAMS = 20


# ---------- API ----------
def headers() -> dict:
    if "rapidapi" in API_HOST:
        return {"x-rapidapi-key": API_KEY, "x-rapidapi-host": API_HOST}
    return {"x-apisports-key": API_KEY}


def count_call():
    today = datetime.now(timezone.utc).date().isoformat()
    if api_calls["day"] != today:
        api_calls["day"], api_calls["n"] = today, 0
    api_calls["n"] += 1


async def api_get(path: str, params: dict) -> list:
    count_call()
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


# ---------- Історія матчів (обхід обмежень free-плану) ----------
def res_letter(winner) -> str:
    return "W" if winner is True else "L" if winner is False else "D"


def compact(items: list[dict]) -> list[list]:
    """Лишаємо тільки завершені матчі й мінімум полів (економимо пам'ять)."""
    out = []
    for f in items:
        if f["fixture"]["status"]["short"] not in ("FT", "AET", "PEN"):
            continue
        h, a = f["teams"]["home"], f["teams"]["away"]
        out.append(
            [
                f["fixture"]["timestamp"],
                f["league"]["id"],
                h["id"], h["name"],
                a["id"], a["name"],
                res_letter(h["winner"]), res_letter(a["winner"]),
            ]
        )
    return out


def load_history():
    try:
        with open(HISTORY_FILE, encoding="utf-8") as fh:
            history.update(json.load(fh))
        logging.info("Історія завантажена з файлу: %d днів", len(history))
    except FileNotFoundError:
        pass
    except Exception as ex:
        logging.warning("Не вдалося прочитати %s: %s", HISTORY_FILE, ex)


def save_history():
    try:
        tmp = HISTORY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(history, fh, ensure_ascii=False)
        os.replace(tmp, HISTORY_FILE)
    except Exception as ex:
        logging.warning("Не вдалося зберегти історію: %s", ex)


async def load_day(d: date):
    items = None
    for attempt in range(2):
        try:
            items = await api_get("fixtures", {"date": d.isoformat(), "timezone": TZ})
            break
        except RuntimeError as ex:
            if "rateLimit" in str(ex) and attempt == 0:
                await asyncio.sleep(30)
                continue
            raise
    history[d.isoformat()] = compact(items or [])
    refreshed[d.isoformat()] = time.time()
    cutoff = (date.today() - timedelta(days=HISTORY_DAYS + 3)).isoformat()
    for k in [k for k in history if k < cutoff]:
        del history[k]
    save_history()


async def ensure_history():
    """Докачує відсутні дні (від нових до старих) і оновлює вчора/сьогодні."""
    if history_status["running"]:
        return
    history_status["running"] = True
    try:
        today = date.today()
        floor = history_status["floor"]
        todo = []
        for i in range(HISTORY_DAYS + 1):
            d = today - timedelta(days=i)
            if floor and d < floor:
                continue
            key = d.isoformat()
            fresh_needed = i <= 1 and time.time() - refreshed.get(key, 0) > STALE_AFTER
            if key not in history or fresh_needed:
                todo.append(d)

        history_status.update(loaded=0, total=len(todo))
        for d in todo:
            if api_calls["day"] == datetime.now(timezone.utc).date().isoformat() and api_calls["n"] >= DAILY_BUDGET:
                history_status["error"] = "Досягнуто добовий бюджет запитів — догрузимо пізніше."
                break
            try:
                await load_day(d)
                history_status["error"] = None
            except Exception as ex:
                msg = str(ex)
                history_status["error"] = msg[:300]
                logging.warning("history %s: %s", d, msg)
                if "plan" in msg:  # free-план не пускає на цю дату і старіші
                    history_status["floor"] = d + timedelta(days=1)
                break
            history_status["loaded"] += 1
            await asyncio.sleep(REQUEST_GAP)
    finally:
        history_status["running"] = False


def kick_history():
    if not history_status["running"]:
        t = asyncio.create_task(ensure_history())
        bg_tasks.add(t)
        t.add_done_callback(bg_tasks.discard)


async def history_loop():
    load_history()
    while True:
        try:
            await ensure_history()
        except Exception:
            logging.exception("history_loop")
        await asyncio.sleep(3600)


def find_streaks(kind: str, min_len: int) -> list[dict]:
    results = defaultdict(list)  # team_id -> [(timestamp, W/D/L)]
    names, home_league = {}, {}
    for day_items in history.values():
        for ts, lid, hid, hn, aid, an, hr, ar in day_items:
            results[hid].append((ts, hr))
            results[aid].append((ts, ar))
            names[hid], names[aid] = hn, an
            if lid in STREAK_LEAGUES:
                home_league[hid] = home_league[aid] = lid

    found = []
    for tid, lst in results.items():
        if tid not in home_league:  # беремо тільки команди з нашого списку ліг
            continue
        lst.sort()
        seq = "".join(r for _, r in lst)
        n = streak_len(seq, kind)
        if n >= min_len:
            found.append(
                {
                    "id": tid,
                    "name": names[tid],
                    "league": STREAK_LEAGUES[home_league[tid]],
                    "n": n,
                    "plus": n == len(seq),  # серія тягнеться до краю наших даних
                    "form": seq[-5:],
                }
            )
    found.sort(key=lambda t: (-t["n"], t["league"], t["name"]))
    return found


def coverage_note() -> str:
    days = sorted(history)
    if not days:
        return ""
    note = f"\nℹ️ Враховано матчі за {len(days)} дн. (з {days[0][8:10]}.{days[0][5:7]}). Серії з «+» можуть бути довшими."
    if history_status["running"]:
        note += f"\n⏳ Історія ще догружається ({history_status['loaded']}/{history_status['total']})."
    if history_status["error"]:
        note += "\n⚠️ " + html.escape(history_status["error"])
    return note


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
    kick_history()

    if not history:
        msg = "⏳ Історія матчів ще завантажується."
        if history_status["running"]:
            msg += (
                f" Крок {history_status['loaded']}/{history_status['total']} днів."
                "\nПерший запуск триває кілька хвилин — спробуй трохи пізніше."
            )
        if history_status["error"]:
            msg += "\n⚠️ " + html.escape(history_status["error"])
        return await c.message.edit_text(msg, reply_markup=days_kb())

    found = find_streaks(kind, int(n))
    state[c.from_user.id]["streak"] = {"kind": kind, "found": found}
    with_ai = bool(found) and bool(ANTHROPIC_API_KEY)
    chunks = format_streaks(found, kind)
    chunks[-1] += coverage_note()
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
    bg_tasks.add(asyncio.create_task(history_loop()))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
