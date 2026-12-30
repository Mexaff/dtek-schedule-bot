"""Telegram-бот: графік відключень ДТЕК / ЦЕК за адресою — ще один клієнт API dtek_server.

Лише стандартна бібліотека: Bot API через urllib, long polling (getUpdates), кожне оновлення — у своєму потоці
(відповідь сервера інколи йде десятки секунд). Стан чатів — JSON-файл (DTEK_BOT_STATE).
Push про зміни надсилає сам сервер (підписка з токеном "tg:<chat_id>"), бот лише підписує й відписує.
Нагадування «за N хв до вимкнення/увімкнення» рахує сам бот за графіком активної адреси, як застосунок."""

import hashlib
import http.client
import html
import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from chart import blank as render_blank, render as render_chart  # картинка-таблиця графіка; потрібен Pillow
except ImportError:  # без Pillow — графік лише текстом
    def render_chart(r):
        return None

    def render_blank():
        return None

API = os.environ.get("DTEK_API", "http://127.0.0.1:8080").rstrip("/")
# сервер після push у Telegram смикає POST http://<HOOK>/api/changed {"chat_id"} — бот оновлює закріплений статус
HOOK = os.environ.get("DTEK_BOT_HOOK", "127.0.0.1:8081")
STATE_FILE = Path(os.environ.get("DTEK_BOT_STATE") or Path(__file__).with_name("bot_state.json"))
PROVIDERS = {"dtek": "ДТЕК", "cek": "ЦЕК"}
# сторінки, де сайт сам приймає адресу (ті, що парсить сервер: site.py DEFAULT_URL, cek.py QUEUE_PAGE)
SITES = {"dtek": "https://www.dtek-dnem.com.ua/ua/shutdowns",
         "cek": "https://cek.dp.ua/index.php/cpojivaham/pobutovi-spozhyvachi/viznachennya-chergy.html"}
MAX_SAVED = 5
MAX_ADDRESS_LEN = 200  # як на сервері
MY_ADDRESSES, ADD_ADDRESS, DELETE_ADDRESS, SETTINGS, CLEAN = (
    "📍 Мої адреси", "➕ Додати адресу", "🗑 Видалити адресу", "🔔 Сповіщення", "🧹 Видалити зайві повідомлення")
KEYBOARD = {"keyboard": [[{"text": MY_ADDRESSES}, {"text": SETTINGS}], [{"text": ADD_ADDRESS}, {"text": DELETE_ADDRESS}],
                         [{"text": CLEAN}]],
            "resize_keyboard": True, "is_persistent": False, "one_time_keyboard": False}  # не ховається сама (на iOS сховане не розгорнути); згорнути — значок біля поля вводу
KEYBOARD_VERSION = 7  # змінилась KEYBOARD — підняти: чати зі старою клавіатурою отримають нове «Меню» самі
MENU_TEXT = ("⚡ <b>Графіки відключень світла ДТЕК і ЦЕК (Дніпропетровська область)</b>\n"
             "📌 Закріплене повідомлення — стан графіків за активною адресою, оновлюється автоматично.\n"
             "ℹ️ /help для розгорнутої довідки.\n"
             "⬇️ Меню ⬇️  — кнопками знизу.")  # незакріплене: несе клавіатуру меню
# нагадування — як у застосунку (Logic.kt REMINDERS): ключ, підпис, подія, за скільки хв, за замовчуванням
REMINDERS = [("off30", "За 30 хв до вимкнення", "off", 30, True),
             ("off15", "За 15 хв до вимкнення", "off", 15, True),
             ("on30", "За 30 хв до увімкнення", "on", 30, False),
             ("on15", "За 15 хв до увімкнення", "on", 15, False)]
SYNC_EVERY = 3600  # с: звіряти підписки з сервером (і при запуску); POST лише там, де підписки немає
SYNC_PAUSE = 5  # с між повторними підписками: сервер на кожну робить живий запит до сайту
# нагадування не чекають сайт 200 с: сервер усе одно доведе відповідь до кешу (сторінка 300 с, адреса 60 с) —
# наступна спроба за 30 с візьме готове. Запити користувача чекають як раніше.
BG_TIMEOUT = 20
STATUS_TIMEOUT = 60  # автооновлення статусу — свій потік, нікого не затримує: повільний сайт (24 с) встигає
SLOW_AFTER = 8  # с: плашку на кнопку Telegram приймає лише перші секунди — сайт мовчить довше, кажемо про це одразу
SLOW = ("⏳ Сайт не відповідає або відповідає повільно. Якщо відповість за кілька хвилин, зроблю все сам. "
        "Інакше спробуйте пізніше.")
NOTICE_FOR = 30  # с: на текст Telegram плашку не показує — коротке повідомлення без звуку, яке саме зникає
STATUS_RETRY = timedelta(minutes=2)  # статус не оновився (сайт, Telegram) — наступна спроба
SWEEP_RETRY = timedelta(minutes=10)  # нічна очистка вдалася не в усіх чатах — ще раз, поки повідомлення молодші 48 год
REFRESH_COOLDOWN = 30  # с між натисканнями «🔄 Оновити» в одному чаті
REMIND_WINDOW = timedelta(minutes=5)  # бот був вимкнений довше — старе нагадування вже не надсилаємо
SWEEP_HOUR, SWEEP_AGE = 4, 24 * 3600  # щодня о 04:00 (Київ) видаляти повідомлення, старші за 24 год
DELETE_LIMIT = 48 * 3600  # старіше Telegram видалити не дає
OLD_STATUS = "🗂 Старий графік, більше не оновлюється. Актуальний — у закріпленому повідомленні."
NOT_FOUND = "message to delete not found"  # відмова deleteMessage: повідомлення вже немає
CLEAR_DEPTH = 1000  # скільки останніх повідомлень чату /clear пробує видалити (Telegram дає видаляти лише за 48 год)
PLAN_TTL = timedelta(minutes=30)  # як часто бот бере графік активної адреси для нагадувань
SEND_TTL = timedelta(minutes=2)  # перед самим нагадуванням — свіжий графік
# сервер/сайт не відповів — наступна спроба за цією адресою через 30 с, 1, 2, 4 хв (не більше 4: сайт ожив до
# моменту нагадування — воно встигне в REMIND_WINDOW); перша вдала відповідь — знову щокола
RETRY_STEPS = [timedelta(seconds=30), timedelta(minutes=1), timedelta(minutes=2), timedelta(minutes=4)]
ERROR_LOG_EVERY = timedelta(minutes=5)  # у журнал — перша помилка, далі зведення не частіше
try:
    KYIV = ZoneInfo("Europe/Kyiv")
except Exception:  # shortcut: Windows без пакета tzdata — місцевий час комп'ютера; на Linux tzdata є
    KYIV = None


def now_kyiv():
    return datetime.now(KYIV).replace(tzinfo=None)


class ApiError(Exception):
    """kind: "address" — виправити адресу; "rate" — зачекати retry_after с; "site"/"request" — спробувати пізніше."""

    def __init__(self, text, kind="site", retry_after=0):
        super().__init__(text)
        self.kind, self.retry_after = kind, retry_after


def api_call(method, path, user=None, body=None, base=None, timeout=200):
    """Запит до dtek_server → JSON-відповідь; помилки — ApiError з текстом для користувача.
    user — X-Forwarded-For: з 127.0.0.1 сервер рахує ліміти за ним, тобто окремо на кожен чат, а не один на бота."""
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if user:
        headers["X-Forwarded-For"] = user
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request((base or API) + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # сервер чекає браузер до 180 с
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        with e:  # закрити з'єднання
            return _raise_http(e)
    except (OSError, ValueError, http.client.HTTPException):  # мережа, тайм-аут, не JSON, обірвана відповідь
        raise ApiError("Сервер графіків недоступний. Спробуйте пізніше") from None


def _raise_http(e):
    """HTTP-помилка сервера → ApiError (429 — з Retry-After)."""
    if e.code == 429:
        ra = (e.headers.get("Retry-After") or "").strip()
        wait = max(int(ra), 1) if ra.isdigit() else 60
        raise ApiError(f"Забагато запитів. Спробуйте через {wait} с", "rate", wait) from None
    try:
        err = json.loads(e.read())
    except ValueError:
        err = {}
    raise ApiError(err.get("error") or f"Сервер відповів HTTP {e.code}", err.get("error_kind") or "site") from None


def lookup(address, provider, user=None, timeout=200):
    return api_call("GET", "/api/lookup?" + urllib.parse.urlencode({"address": address, "provider": provider}), user,
                    timeout=timeout)


# підписка — без X-Forwarded-For: сервер приймає токени "tg:" лише з прямого локального з'єднання
def subscribe(chat_id, address, provider):
    return api_call("POST", "/api/subscribe", body={"token": f"tg:{chat_id}", "address": address, "provider": provider})


def subscription(chat_id):
    """Чи є підписка на сервері: {"subscribed": bool, "address", "provider"} — без запиту до сайту."""
    return api_call("GET", "/api/subscribe?token=" + urllib.parse.quote(f"tg:{chat_id}"))


def unsubscribe(chat_id):
    return api_call("DELETE", "/api/subscribe", body={"token": f"tg:{chat_id}"})


# ---------- текст відповіді ----------

def _minutes(hm):
    h, m = hm.split(":")
    return int(h) * 60 + int(m)


def hours_off(ranges):
    """["01:00-07:30", "22:00-24:00"] → "8,5 год" """
    total = sum(_minutes(b) - _minutes(a) for a, b in (r.split("-") for r in ranges)) / 60
    return f"{total:g}".replace(".", ",") + " год"


def _day(title, day, group):
    if not day:
        return f"📅 <b>{title}</b>: графік ще не опубліковано"
    d = day["date"]
    head = f"📅 <b>{title}, {d[8:10]}.{d[5:7]}</b>"
    g = (day.get("groups") or {}).get(group) or {}
    if not g.get("available"):
        return f"{head}: немає даних для черги"
    off, maybe = g.get("off") or [], g.get("maybe") or []
    if not off and not maybe:
        return f"{head}: відключень не заплановано"
    lines = [f"{head}: без світла {hours_off(off)}" if off else f"{head}:"]
    lines += [f"   ⚫ {r.replace('-', '–')}" for r in off]
    lines += [f"   ◐ можливо {r.replace('-', '–')}" for r in maybe]
    return "\n".join(lines)


def format_result(r, now=None):
    """Відповідь /api/lookup → повідомлення (HTML Telegram), у порядку екрана застосунку: адреса, плашка
    «По місту» (+ повідомлення ЦЕК за адресою), стан зараз, коли оновлено, графіки."""
    e = html.escape
    out = [f"🏠 <b>{e(r.get('address') or '')}</b>",
           f"{e(r.get('group_name') or r.get('group') or 'Черга невідома')} · {PROVIDERS.get(r.get('provider'), 'ДТЕК')}"]
    city = r.get("city_notice")
    plaque = [f"<b>По місту:</b> {e(city.get('reason') or 'відключення')}"] if city else []
    if r.get("address_notice"):
        plaque.append(e(r["address_notice"]))
    if plaque:  # окрема плашка, як у застосунку: 🚨 (червона) — лише екстрені по місту, інакше ⚠️
        icon = "🚨" if (city or {}).get("emergency") else "⚠️"
        out.append(f"<blockquote>{icon} " + "\n\n".join(plaque) + "</blockquote>")
    cur = r.get("current") or {}
    if cur.get("outage"):  # сайт показує відключення саме цього будинку
        status = f"🔴 <b>За адресою немає світла:</b> {e(cur.get('reason') or 'причина не вказана')}"
        if cur.get("start"):
            status += f", з {e(cur['start'])}"
        if cur.get("estimated_end"):
            status += f", відновлення до {e(cur['estimated_end'])}"
    elif r.get("emergency"):
        status = "🔴 <b>Екстрені відключення — графік зараз не діє</b>"
    else:
        status = current_status(r, now or now_kyiv())
    out.append(f"<blockquote>{status}</blockquote>")  # окрема цитата під «По місту», як плашка
    provider = PROVIDERS.get(r.get("provider"), "ДТЕК")
    if r.get("info_updated") or r.get("provider", "dtek") == "dtek":  # у ЦЕК статусу адреси немає
        out.append(f"<i>Статус адреси: {e(r.get('info_updated') or '—')}</i>")
    out.append(f"<i>Графік оновлено {provider}: {e(r.get('schedule_updated') or '—')}</i>")
    out.append("")
    schedule, group = r.get("schedule") or {}, r.get("group")
    out.append(_day("Сьогодні", schedule.get("today"), group))
    out.append(_day("Завтра", schedule.get("tomorrow"), group))
    return "\n".join(out)


def cancel_row(kind, opener):
    """«❌»: kind "" — вийти з введення адреси, "close" — прибрати меню (адреси, сповіщення); opener — номер
    повідомлення користувача, що відкрило екран: його видалити теж (None — невідоме, кнопка як у старих версіях)."""
    return [{"text": "❌ Скасувати", "callback_data": f"x:{kind}" + (f":{opener}" if opener else "")}]


def opener_of(data):
    """Номер повідомлення з callback_data кнопки «❌» або None."""
    number = data.split(":")[-1]
    return int(number) if data.startswith("x:") and number.isdecimal() else None


def place_id(address, provider):
    """Коротка мітка адреси для callback_data (ліміт Telegram — 64 байти, адреса кирилицею не влазить)."""
    return hashlib.sha1(f"{provider}|{address}".encode("utf-8")).hexdigest()[:10]


def _slot_state(v, half):
    """Сире значення години з сайту → стан півгодини: "off", "maybe" або "on" (як slotState у застосунку)."""
    if v == "no" or (v == "first" and half == 0) or (v == "second" and half == 1):
        return "off"
    if v == "maybe" or (v == "mfirst" and half == 0) or (v == "msecond" and half == 1):
        return "maybe"
    return "on"


def half_hours(r):
    """Відповідь /api/lookup → (початок першого дня, [стан кожної півгодини]) — сьогодні й завтра поспіль."""
    schedule, group = r.get("schedule") or {}, r.get("group")
    start, states = None, []
    for key in ("today", "tomorrow"):
        day = schedule.get(key)
        g = ((day or {}).get("groups") or {}).get(group) or {}
        if not day or not g.get("available") or not g.get("slots"):
            break
        date = datetime.fromisoformat(day["date"])
        if start is None:
            start = date
        elif date != start + timedelta(days=1):
            break
        states += [_slot_state(g["slots"].get(str(i // 2 + 1), "yes"), i % 2) for i in range(48)]
    return start, states


def transitions(r):
    """Моменти вимкнення/увімкнення [(час, "off"|"on")] за графіком. «Можливе вимкнення» = світло є."""
    start, states = half_hours(r)
    off = [st == "off" for st in states]
    return [(start + timedelta(minutes=30 * i), "off" if off[i] else "on")
            for i in range(1, len(off)) if off[i] != off[i - 1]]


STATE_TEXT = {"on": ("🟢", "світло є"), "off": ("🔴", "світла немає"), "maybe": ("🟠", "можливе вимкнення")}


def current_status(r, now):
    """«🔴 Зараз: світла немає, до 16:30» за графіком (як currentStatus у застосунку)."""
    start, states = half_hours(r)
    cur = int((now - start).total_seconds() // 1800) if start else -1
    if not 0 <= cur < len(states):
        return "⚪ Зараз: немає даних на сьогодні"
    icon, text = STATE_TEXT[states[cur]]
    nxt = next((j for j in range(cur + 1, len(states)) if states[j] != states[cur]), None)
    if nxt is None:
        return f"{icon} Зараз: {text} (до кінця графіка)"
    t = start + timedelta(minutes=30 * nxt)
    return f"{icon} Зараз: {text}, до {t:%H:%M}" + (" завтра" if t.date() != now.date() else "")


def next_status_change(r, now):
    """Коли рядок «Зараз: …» стане іншим: наступна зміна стану за графіком (як у current_status) або північ
    (новий день — інший «Сьогодні»). Трохи пізніше межі, щоб уже діяв новий стан."""
    start, states = half_hours(r)
    midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time())
    cur = int((now - start).total_seconds() // 1800) if start else -1
    nxt = None
    if 0 <= cur < len(states):
        j = next((j for j in range(cur + 1, len(states)) if states[j] != states[cur]), None)
        nxt = start + timedelta(minutes=30 * j) if j is not None else None
    return min(t for t in (nxt, midnight) if t is not None) + timedelta(seconds=15)


def due_reminders(r, now, remind, fired):
    """Нагадування, час яких настав: [(подія, вид, за скільки хв)]. При екстрених чи аварії графік не діє — нічого."""
    if r.get("emergency") or (r.get("current") or {}).get("outage"):
        return []
    return [(t, kind, lead) for t, kind in transitions(r) for key, _, k, lead, _ in REMINDERS
            if k == kind and remind.get(key) and t - timedelta(minutes=lead) <= now < t - timedelta(minutes=lead) + REMIND_WINDOW
            and fired_key(t, lead) not in fired]


def fired_key(t, lead):
    return f"{t.isoformat()}|{lead}"


HELP = ("Графік відключень світла ДТЕК і ЦЕК за вашою адресою.\n\n"
        "«➕ Додати адресу» — додати адресу (вона стає активною: на неї приходять сповіщення).\n"
        "«📍 Мої адреси» — вибрати активну зі списку доданих.\n"
        "«🔔 Сповіщення» — вибрати сповіщення.\n"
        "«🗑 Видалити адресу» — видалити адресу зі списку доданих.\n"
        "«🧹 Видалити зайві повідомлення» — почистити чат, залишиться лише основна інформація.\n\n"
        "<b>Команди</b>\n"
        "/start — запустити бота\n"
        "/help — довідка\n"
        "/add — додати адресу\n"
        "/addresses — мої адреси\n"
        "/delete — видалити адресу\n"
        "/settings — сповіщення\n"
        "/clear — видалити зайві повідомлення\n"
        "/stop — зупинити бота")
STOPPED = "⏸ Бота зупинено. Запустити знову — /start"


class TgError(Exception):
    """Telegram відмовив (текст — description з відповіді, напр. «message is not modified»); code — HTTP-статус."""

    def __init__(self, text, code=400):
        super().__init__(text)
        self.code = code


# Telegram не відповів. Не TgError: його код вважає відмовою («повідомлення видалено») і надсилає нове — був би дубль
TG_NETWORK = (OSError, ValueError, http.client.HTTPException)


def site_down(e):
    """Не відповів сайт чи сервер, а не помилка однієї адреси ("address") чи ліміт ("rate")."""
    return getattr(e, "kind", "site") == "site"


def is_gone(e):
    """Чат недоступний назавжди: бота заблоковано, акаунт видалено, чату немає."""
    text = str(e).lower()
    return any(x in text for x in ("bot was blocked", "user is deactivated", "chat not found"))


class Bot:
    def __init__(self, tg, state_file=STATE_FILE, lookup=lookup, subscribe=subscribe, unsubscribe=unsubscribe,
                 chart=render_chart, subscription=subscription):
        self.state_file, self.chart, self.subscription = Path(state_file), chart, subscription

        def tracked(method, **params):  # кожне надіслане ботом повідомлення — у хронологію чату для нічної очистки
            result = tg(method, **params)
            if method in ("sendMessage", "sendPhoto") and isinstance(result, dict) and result.get("message_id"):
                self.track(params.get("chat_id"), result["message_id"], result.get("date"))
            return result
        self.tg = tracked
        self.sweep_after = datetime.min  # не раніше — після невдалої очистки
        self.swept_pass = None  # останній завершений прохід нічної очистки (у пам'яті: після перезапуску — ще раз, не страшно)
        self.sweeping = (None, set())  # поточний прохід і вже очищені в ньому чати
        self.refreshed = {}  # chat_id → time.monotonic() останнього «🔄»; лише в пам'яті
        self.searches = {}  # chat_id → введення адреси (списки awaiting), для яких зараз іде пошук на сайті
        self.rendered = {}  # (chat_id, message_id) → хеш показаного статусу: «Без змін» без зайвого завантаження
        self.lookup, self.subscribe, self.unsubscribe = lookup, subscribe, unsubscribe
        self.lock = threading.RLock()  # повторно: track() викликається й під уже взятим замком
        self.writers = {}  # chat_id → замок на «Меню» і статус чату, див. writing()
        self.status_due = {}  # chat_id → коли оновити закріплений статус (зміна стану за графіком); у пам'яті
        self.cache = {}  # chat_id → (коли взято, відповідь /api/lookup) активної адреси — для нагадувань
        self.retry = {}  # chat_id → (не раніше, крок RETRY_STEPS) після помилки сервера; у пам'яті
        self.errors, self.error_logged = 0, None  # помилки нагадувань з останнього запису в журнал
        try:
            self.state = json.loads(self.state_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.state = {}

    # --- стан чату: provider; saved [{"address", "provider"}]; notify — активна адреса (остання додана);
    # push — зміни від сервера; remind {ключ: bool}; fired;
    # awaiting — чекаємо адресу після «➕»: номери повідомлень цього введення (для «❌») або False;
    # кожне «➕» — новий список; порожній список = введення скасовано (add() перевіряє після пошуку)
    def chat(self, chat_id):
        c = self.state.setdefault(str(chat_id), {"provider": "dtek", "saved": [], "notify": None})
        c.setdefault("push", c["notify"] is not None)  # старі чати: активна адреса = підписка
        if c["notify"] is None and c["saved"]:  # старі чати після /stop: активна — остання додана
            c["notify"] = c["saved"][0]
        c.setdefault("remind", {key: d for key, _, _, _, d in REMINDERS})
        c.setdefault("fired", [])
        return c

    def save(self):
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.state_file)  # обірваний запис не зіпсує файл

    def writing(self, chat_id):
        """Замок на «Меню» і статус чату: перевірка (чи не зупинено, чи та сама адреса) і запис у Telegram мають бути
        неподільні, інакше /stop чи зміна адреси вклиняться між ними. Брати до self.lock, не під ним; на час запиту
        графіка не тримати."""
        with self.lock:
            return self.writers.setdefault(chat_id, threading.RLock())

    def is_stopped(self, chat_id):
        with self.lock:
            return bool((self.state.get(str(chat_id)) or {}).get("stopped"))

    def is_current(self, chat_id, place):
        """Чат працює, і place — досі його активна адреса (перевіряти після кожного довгого запиту)."""
        with self.lock:
            c = self.state.get(str(chat_id)) or {}
            return not c.get("stopped") and c.get("notify") == place

    def find(self, chat_id, pid):
        return next((p for p in self.chat(chat_id)["saved"] if place_id(p["address"], p["provider"]) == pid), None)

    def send(self, chat_id, text, markup=None):
        params = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        if markup:
            params["reply_markup"] = markup
        return self.tg("sendMessage", **params)

    def send_late(self, chat_id, text, markup=None):
        """send() після довгого запиту: якщо за цей час бота зупинили — мовчимо."""
        if not self.is_stopped(chat_id):
            return self.send(chat_id, text, markup)

    def edit(self, chat_id, message_id, text, markup=None):
        self.tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text, parse_mode="HTML",
                disable_web_page_preview=True, reply_markup=markup or {"inline_keyboard": []})

    def try_edit(self, chat_id, message_id, text, markup=None):
        try:
            self.edit(chat_id, message_id, text, markup)
        except TgError:  # той самий текст або повідомлення вже видалено — нічого страшного
            pass

    @staticmethod
    def refresh_button(place):
        if place is None:
            return {"inline_keyboard": []}
        return {"inline_keyboard": [[{"text": "🔄 Оновити",
                                      "callback_data": f"r:{place_id(place['address'], place['provider'])}"}]]}

    def place_rows(self, chat_id, kind, mark):
        """Збережені адреси — по кнопці на рядок; mark(p) → префікс."""
        return [[{"text": mark(p) + f"{p['address']} ({PROVIDERS[p['provider']]})",
                  "callback_data": f"{kind}:{place_id(p['address'], p['provider'])}"}] for p in self.chat(chat_id)["saved"]]

    def add_prompt(self, chat_id, opener=None):
        provider = self.chat(chat_id)["provider"]
        text = (f"Надішліть адресу: місто, вулиця, будинок. Наприклад: <b>Дніпро, Калинова, 116</b>\n"
                f"Шукаю в: <b>{PROVIDERS[provider]}</b>\n"
                f"Вводьте адресу так само, як на <a href=\"{SITES[provider]}\">сайті {PROVIDERS[provider]}</a>.")
        markup = {"inline_keyboard": [[{"text": ("✅ " if p == provider else "") + name, "callback_data": f"p:{p}"}
                                       for p, name in PROVIDERS.items()], cancel_row("", opener)]}
        return text, markup

    def delete_menu(self, chat_id, opener=None):
        rows = self.place_rows(chat_id, "d", lambda p: "🗑 ")
        if not rows:
            return "Збережених адрес немає.", None
        return "Яку адресу видалити?", {"inline_keyboard": rows + [cancel_row("close", opener)]}

    def settings_menu(self, chat_id, opener=None):
        c = self.chat(chat_id)
        mark = lambda on: "✅ " if on else "❌ "
        if c["notify"]:
            text = (f"🔔 <b>Сповіщення</b> за адресою <b>{html.escape(c['notify']['address'])}</b>\n"
                    "(активна — остання додана адреса)")
        else:
            text = "🔔 <b>Сповіщення</b>\nАдресу ще не додано — «➕ Додати адресу»."
        rows = [[{"text": mark(c["push"]) + "Зміни графіка та відключення",
                  "callback_data": "t:push"}]]
        rows += [[{"text": mark(c["remind"].get(key)) + label, "callback_data": f"t:{key}"}] for key, label, *_ in REMINDERS]
        return text, {"inline_keyboard": rows + [cancel_row("close", opener)]}

    # --- оновлення від Telegram
    def handle(self, update):
        member = update.get("my_chat_member")
        if member:  # користувач заблокував бота (kicked) — відв'язати чат
            if (member.get("new_chat_member") or {}).get("status") in ("kicked", "left"):
                self.forget(member["chat"]["id"])
            return
        if "callback_query" in update:
            q, toast, answered = update["callback_query"], None, []

            def answer(text):
                with self.lock:
                    if answered:
                        return
                    answered.append(True)
                self.tg("answerCallbackQuery", callback_query_id=q["id"], **({"text": text[:200]} if text else {}))
            try:
                if q.get("message"):
                    m = q["message"]
                    buttons = [b.get("callback_data") or "" for row in (m.get("reply_markup") or {}).get("inline_keyboard") or []
                               for b in row]
                    with self.if_slow(answer):
                        toast = self.on_button(m["chat"]["id"], m["message_id"], q.get("data") or "",
                                               next(filter(None, map(opener_of, buttons)), None))
            finally:  # інакше в Telegram крутиться годинник на кнопці
                answer(toast)
            return
        msg = update.get("message") or {}
        text, chat_id = (msg.get("text") or "").strip(), (msg.get("chat") or {}).get("id")
        opener = msg.get("message_id")
        if chat_id and msg.get("message_id"):
            self.track(chat_id, msg["message_id"], msg.get("date"), create=True)
        if not chat_id or not text:
            return
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else None
        with self.lock:
            stopped = bool(self.chat(chat_id).get("stopped"))
        if stopped:  # після /stop — лише /start (і підказка про нього)
            return self.start(chat_id) if cmd == "/start" else self.send(chat_id, STOPPED)
        with self.lock:
            c = self.chat(chat_id)
            old_keyboard = c.get("keyboard") != KEYBOARD_VERSION
            c["keyboard"] = KEYBOARD_VERSION
            self.save()
        if old_keyboard and cmd not in ("/start", "/help"):  # нові кнопки — лише новим «Меню» (ті й так надішлють)
            self.ensure_menu(chat_id, force=True)
        menu = {MY_ADDRESSES: "/addresses", ADD_ADDRESS: "/add", DELETE_ADDRESS: "/delete", SETTINGS: "/settings",
                CLEAN: "/clear"}
        cmd = menu.get(text, cmd)
        if cmd:
            session = [opener] if cmd == "/add" else False
            with self.lock:
                self.chat(chat_id)["awaiting"] = session
                self.save()
        if cmd == "/start":
            self.start(chat_id)
        elif cmd == "/help":
            self.send(chat_id, HELP)
            self.ensure_menu(chat_id)
        elif cmd == "/addresses":
            self.list_addresses(chat_id, opener)
        elif cmd in ("/add", "/delete", "/settings"):
            with self.lock:
                screen = {"/add": self.add_prompt, "/delete": self.delete_menu, "/settings": self.settings_menu}[cmd](chat_id, opener)
            sent = self.send(chat_id, *screen)
            if cmd == "/add":
                self.note_input(session, sent)
        elif cmd == "/stop":
            self.stop(chat_id)
        elif cmd == "/clear":
            self.clear(chat_id, msg.get("message_id") or 0)
        elif cmd:
            self.send(chat_id, "Невідома команда. /help — довідка")
        else:
            with self.lock:
                c = self.chat(chat_id)
                if c.get("awaiting") is True:  # стан старої версії
                    c["awaiting"] = [opener]
                session = c.get("awaiting")
                self.note_input(session, msg)
                search = session and len(text) <= MAX_ADDRESS_LEN
                if search:
                    self.searches.setdefault(chat_id, []).append(session)
            if search:
                self.add(chat_id, text, session, opener)
            elif session:
                self.note_input(session, self.send(chat_id, f"Адреса задовга (до {MAX_ADDRESS_LEN} символів)"))
            else:
                self.send(chat_id, f"Щоб додати адресу, натисніть «{ADD_ADDRESS}».")

    @staticmethod
    def later(seconds, target, *args):
        """Виконати target у фоні через seconds → Timer (можна cancel())."""
        def run():
            try:
                target(*args)
            except TRANSIENT:  # підказка чи прибирання — не вдалося, то й не вдалося
                pass
        timer = threading.Timer(seconds, run)
        timer.daemon = True
        timer.start()
        return timer

    @contextmanager
    def if_slow(self, show):
        """Дія триває довше SLOW_AFTER — show(SLOW), а сама дія йде далі."""
        timer = self.later(SLOW_AFTER, show, SLOW)
        try:
            yield
        finally:
            timer.cancel()

    def notice(self, chat_id, text, markup=None):
        """Замість плашки там, де кнопки немає: без звуку і зникає через NOTICE_FOR."""
        if self.is_stopped(chat_id):
            return None
        sent = self.tg("sendMessage", chat_id=chat_id, text=text, disable_notification=True,
                       **({"reply_markup": markup} if markup else {})) or {}
        if sent.get("message_id"):
            self.later(NOTICE_FOR, self.delete_one, chat_id, sent["message_id"])
        return sent

    def note_input(self, session, msg):
        """Повідомлення (користувача чи бота) належить до цього введення адреси: «❌» видалить і його."""
        with self.lock:
            if session and msg and msg.get("message_id"):  # порожній — скасовано, не оживляти
                session.append(msg["message_id"])
                self.save()

    def search_done(self, chat_id, session):
        """Пошук закінчено → False, якщо введення тим часом скасували. Викликати під self.lock разом із записом."""
        self.searches[chat_id].remove(session)
        return bool(session)

    def on_button(self, chat_id, message_id, data, opener=None):
        """Натиснута кнопка → короткий текст для спливаючої підказки (або None). opener — з кнопки «❌» цього екрана:
        перемальований екран має його зберегти."""
        kind, _, arg = data.partition(":")
        with self.lock:
            if self.chat(chat_id).get("stopped"):
                return STOPPED
        if kind == "p" and arg in PROVIDERS:
            with self.lock:
                self.chat(chat_id)["provider"] = arg
                self.save()
                prompt = self.add_prompt(chat_id, opener)
            self.try_edit(chat_id, message_id, *prompt)
            return f"Шукаю в {PROVIDERS[arg]}"
        if kind == "x":  # ❌, див. cancel_row
            arg, opener = arg.partition(":")[0], opener_of(data)
            ids, was = {opener}, []
            with self.writing(chat_id), self.lock:  # writing: відповідь про помилку пошуку — або до «❌», або ніколи
                c = self.chat(chat_id)
                if not arg:  # лише введення цього екрана; кнопка старої версії (без номера) — поточне, як раніше
                    current = c.get("awaiting")
                    was = [x for x in (current, *self.searches.get(chat_id, []))
                           if x and (x is True or not opener or message_id in x)]
                    if any(x is current for x in was):
                        c["awaiting"] = False
                    for x in was:
                        if x is not True:
                            if message_id in x:  # усе введення: адреси з помилками, відповіді на них
                                ids.update(x)
                            x.clear()
                self.save()
            try:
                self.tg("deleteMessage", chat_id=chat_id, message_id=message_id)
            except TgError:  # старше 48 год — Telegram не дасть видалити, прибираємо хоча б кнопки
                try:
                    self.tg("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id)
                except TgError:
                    pass
            try:
                self.delete_ids(chat_id, sorted(ids - {None, message_id}, reverse=True))
            except TRANSIENT as e:  # екран уже закрито
                print(f"dtek-bot: скасування: {type(e).__name__}: {e}", flush=True)
            if arg:
                return None
            return "Додавання адреси скасовано" if was else "Введення адреси вже завершено"
        if kind == "t":
            toast = self.toggle(chat_id, arg)
            with self.lock:
                screen = self.settings_menu(chat_id, opener)
            self.try_edit(chat_id, message_id, *screen)
            return toast
        with self.lock:
            place, c = self.find(chat_id, arg), self.chat(chat_id)
            if kind == "r" and c["notify"] and message_id == c.get("status_msg"):
                place = c["notify"]  # закріплений статус — завжди про активну адресу, хоч би що було на кнопці
        if kind not in ("r", "s", "d"):  # кнопки старих версій (🔔 під графіком)
            return f"Сповіщення — у меню «{SETTINGS}»"
        if not place:
            return "Цієї адреси вже немає в збережених"
        if kind == "s":
            return self.select(chat_id, place, message_id, opener)
        if kind == "r":
            with self.lock:
                left = self.refreshed.get(chat_id, -REFRESH_COOLDOWN) + REFRESH_COOLDOWN - time.monotonic()
                if left > 0:
                    return f"Зачекайте ще {math.ceil(left)} с"
                self.refreshed[chat_id] = time.monotonic()
            return self.show(chat_id, place, message_id)
        error = self.delete(chat_id, place)
        with self.lock:
            menu = self.delete_menu(chat_id, opener)
        self.try_edit(chat_id, message_id, *menu)
        return error or f"Видалено: {place['address']}"

    def lookup_place(self, chat_id, place, timeout=None):
        r = self.lookup(place["address"], place["provider"], f"tg-{chat_id}",
                        **({"timeout": timeout} if timeout else {}))
        with self.lock:
            c = self.state.get(str(chat_id))  # не chat(): за час запиту чат могли забути (бота заблоковано)
            if c and c["notify"] == place:
                self.cache[chat_id] = (now_kyiv(), r)
                c["last_lookup"] = r  # у файлі: сайт ліг — нагадування за останнім відомим графіком, і після перезапуску
                self.save()
        return r

    def add(self, chat_id, address, session, message_id=None):
        """Адреса після «➕»: знайти, зберегти, зробити активною; перша адреса вмикає сповіщення. session — список
        awaiting цього введення (уже в searches): скасували, поки шукали, — нічого не робимо."""
        try:
            with self.lock:
                provider = self.chat(chat_id)["provider"]
            self.tg("sendChatAction", chat_id=chat_id, action="typing")
            with self.if_slow(lambda text: session and self.notice(chat_id, text)):  # порожній — скасовано
                r = self.lookup(address, provider, f"tg-{chat_id}")
        except Exception as e:
            with self.writing(chat_id):
                with self.lock:
                    active = self.search_done(chat_id, session)
                if not isinstance(e, ApiError):
                    raise
                if active:  # awaiting лишається — можна одразу надіслати виправлену адресу
                    markup = {"inline_keyboard": [cancel_row("", message_id)]}
                    if site_down(e):
                        sent = self.notice(chat_id, f"⚠️ {e}", markup)
                    else:
                        hint = "\n\nПеревірте адресу: місто, вулиця, будинок." if e.kind == "address" else ""
                        sent = self.send_late(chat_id, f"⚠️ {html.escape(str(e))}{hint}", markup)
                    self.note_input(session, sent)
            return
        # зберігаємо в написанні сайту — так той самий будинок не задвоїться
        place = {"address": r.get("address") or address, "provider": r.get("provider") or provider}
        note = self.activate(chat_id, place, r, session)
        if note is not None:
            self.replace_status(chat_id, r, place, note)

    def activate(self, chat_id, place, r, session=None):
        """Адреса стає першою в збережених і активною (підписка — на неї); перша адреса вмикає сповіщення.
        → примітка до графіка (порожня, якщо нема що сказати) або None: введення адреси session скасовано."""
        with self.lock:
            if session is not None and not self.search_done(chat_id, session):
                return None
            c = self.chat(chat_id)
            if c.get("stopped"):  # /stop, поки шукали адресу
                return ""
            first, saved = c["notify"] is None, c["saved"]
            changed = c["notify"] != place
            if place in saved:
                saved.remove(place)
            saved.insert(0, place)
            del saved[MAX_SAVED:]  # активна — завжди перша, тож не витісняється
            c["notify"] = place
            if session is None or c.get("awaiting") is session:  # поки шукали, могли почати нове введення
                c["awaiting"] = False
            if first:
                c["push"] = True
            push = c["push"]
            self.cache[chat_id] = (now_kyiv(), r)
            c["last_lookup"] = r
            self.save()
        if push and changed:
            try:
                self.try_subscribe(chat_id, place)
            except ApiError as e:
                return f"\n\n⚠️ Не вдалося увімкнути сповіщення про зміни: {html.escape(str(e))}"
        if first:
            return f"\n\n🔔 Сповіщення увімкнено. Налаштувати — «{SETTINGS}»."
        return "\n\n🔔 Тепер це активна адреса для сповіщень." if changed else ""

    def select(self, chat_id, place, list_id, opener=None):
        """Адреса зі списку «Мої адреси» (повідомлення list_id): стає активною, графік — у статусі. Обрали вже
        активну — графіка, мабуть, не видно (видалили з телефона): тоді завжди новий. → підказка для кнопки."""
        again = self.is_current(chat_id, place)
        self.tg("sendChatAction", chat_id=chat_id, action="typing")
        try:
            r = self.lookup(place["address"], place["provider"], f"tg-{chat_id}")
        except ApiError as e:
            return f"⚠️ {e}"
        note = self.activate(chat_id, place, r)
        with self.writing(chat_id):  # меню і правка разом: інакше паралельний вибір перемалює список застарілим
            with self.lock:
                menu = self.addresses_menu(chat_id, opener)
            if not self.is_stopped(chat_id):  # /stop, поки чекали графік
                try:
                    self.try_edit(chat_id, list_id, *menu)  # активна — перша і з 🔔
                except TG_NETWORK:  # графік важливіший за список
                    pass
        if self.replace_status(chat_id, r, place, note, again):
            return "Графік — у закріпленому повідомленні. Не бачите його? Оберіть цю адресу ще раз."

    def show(self, chat_id, place, message_id):
        """«🔄 Оновити»: графік у тому самому повідомленні (не вдалося — новим). → підказка для кнопки."""
        with self.lock:
            was_status = message_id == self.chat(chat_id).get("status_msg")
        try:
            r = self.lookup_place(chat_id, place)
        except ApiError as e:
            return f"⚠️ {e}"
        with self.writing(chat_id):
            with self.lock:  # поки чекали графік
                c = self.chat(chat_id)
                if c.get("stopped"):
                    return STOPPED
                if place not in c["saved"] or (was_status and (message_id != c.get("status_msg") or place != c["notify"])):
                    return "Адресу вже змінено"
            try:
                return "Оновлено" if self.edit_status(chat_id, message_id, r, place) else "Без змін"
            except TgError:  # повідомлення видалено тощо — надсилаємо нове
                self.post_status(chat_id, r, place)
        return None

    # --- статус: фото-таблиця графіка з підписом (або текст, якщо картинки немає)
    def status_content(self, r, note=""):
        text = format_result(r) + note
        png = None
        if len(text) <= 1024:  # більший підпис Telegram не приймає — тоді лише текст
            try:
                png = self.chart(r)
            except Exception as e:  # зламана картинка не повинна ламати статус
                print(f"dtek-bot: картинка: {type(e).__name__}: {e}", flush=True)
        return text, png

    def post_status(self, chat_id, r, place, note="", silent=False):
        text, png = self.status_content(r, note)
        markup = self.refresh_button(place)
        if png:
            sent = self.tg("sendPhoto", chat_id=chat_id, photo=png, caption=text, parse_mode="HTML", reply_markup=markup,
                           **({"disable_notification": True} if silent else {}))
        elif silent:
            sent = self.tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML", disable_web_page_preview=True,
                           reply_markup=markup, disable_notification=True)
        else:
            sent = self.send(chat_id, text, markup)
        sent = sent or {}
        if sent.get("message_id"):
            self.rendered[(chat_id, sent["message_id"])] = hash((text, png))
        return sent

    def edit_status(self, chat_id, message_id, r, place, note=""):
        """Оновити статус на місці. → False, якщо нічого не змінилось; TgError, якщо не вдалося."""
        return self.edit_content(chat_id, message_id, *self.status_content(r, note), place)

    def edit_content(self, chat_id, message_id, text, png, place):
        key, digest = (chat_id, message_id), hash((text, png))
        if self.rendered.get(key) == digest:
            return False
        markup = self.refresh_button(place)
        attempts = []
        if png:
            attempts.append(lambda: self.tg("editMessageMedia", chat_id=chat_id, message_id=message_id, chart=png,
                                            media={"type": "photo", "media": "attach://chart", "caption": text,
                                                   "parse_mode": "HTML"}, reply_markup=markup))
        # повідомлення старих версій — текстові; фото без картинки (Pillow зник) — лише підпис
        attempts.append(lambda: self.edit(chat_id, message_id, text, markup))
        attempts.append(lambda: self.tg("editMessageCaption", chat_id=chat_id, message_id=message_id, caption=text,
                                        parse_mode="HTML", reply_markup=markup))
        error = None
        for attempt in attempts:
            try:
                attempt()
                self.rendered[key] = digest
                return True
            except TgError as e:
                if "not modified" in str(e):
                    self.rendered[key] = digest
                    return False
                error = error or e
        raise error

    def addresses_menu(self, chat_id, opener=None):
        notify = self.chat(chat_id)["notify"]
        rows = self.place_rows(chat_id, "s", lambda p: "🔔 " if p == notify else "")
        if not rows:
            return f"Збережених адрес немає. «{ADD_ADDRESS}» — додати.", None
        return ("Ваші адреси (🔔 — активна, на неї приходять сповіщення). Оберіть адресу — вона стане активною:",
                {"inline_keyboard": rows + [cancel_row("close", opener)]})

    def list_addresses(self, chat_id, opener=None):
        with self.lock:
            menu = self.addresses_menu(chat_id, opener)
        self.send(chat_id, *menu)

    def delete(self, chat_id, place):
        """Видалити адресу; активна переходить на наступну. Підписка на неї і статус — у фоні: обидва чекають сайт.
        → текст помилки або None."""
        with self.lock:
            c = self.chat(chat_id)
            active, push = c["notify"] == place, c["push"]
        if active and push:
            try:
                self.unsubscribe(chat_id)
            except ApiError as e:
                return f"⚠️ Не вдалося змінити підписку: {e}"
        with self.lock:
            c["saved"] = [p for p in c["saved"] if p != place]  # зі свіжого списку: за час запиту могли додати адресу
            active = c["notify"] == place
            if active:
                c["notify"] = c["saved"][0] if c["saved"] else None
                self.cache.pop(chat_id, None)
                c.pop("last_lookup", None)
            self.save()
        if active:
            self.background(self.after_delete, chat_id)
        return None

    @staticmethod
    def background(target, *args):
        threading.Thread(target=target, args=args, daemon=True).start()

    def after_delete(self, chat_id):
        """Активну адресу видалено: прибрати її із закріпленого статусу, показати й підписати наступну."""
        try:
            with self.writing(chat_id):
                with self.lock:
                    c = self.state.get(str(chat_id)) or {}
                    place, message_id = c.get("notify"), c.get("status_msg")
                if message_id and place:  # одразу, не чекаючи сайту: він може не відповісти
                    self.edit_content(chat_id, message_id, f"🏠 <b>{html.escape(place['address'])}</b>\n"
                                      "⏳ Отримую графік. Якщо сайт не відповідає, оновлю пізніше сам.",
                                      render_blank(), place)
                elif message_id:
                    self.remove_message(chat_id, message_id)
                    with self.lock:  # після видалення: не вдалося (мережа) — цей статус візьме наступна додана адреса
                        c.pop("status_msg", None)
                        self.status_due.pop(chat_id, None)
                        self.save()
        except TRANSIENT as e:  # статус видалено тощо — refresh_status розбереться
            print(f"dtek-bot: статус після видалення адреси: {type(e).__name__}: {e}", flush=True)
        if not place:
            return
        self.refresh_status(chat_id)
        with self.lock:
            if not (self.is_current(chat_id, place) and c["push"]):
                return
        try:
            self.try_subscribe(chat_id, place)
        except ApiError:  # позначено resub — підпише щогодинна звірка
            return
        self.settle_subscription(chat_id, place)

    def remove_message(self, chat_id, message_id):
        """Видалити своє повідомлення; старше 48 год — хоча б відкріпити й прибрати кнопки («🔄»)."""
        try:
            self.tg("deleteMessage", chat_id=chat_id, message_id=message_id)
        except TgError:
            for method in ("unpinChatMessage", "editMessageReplyMarkup"):
                try:
                    self.tg(method, chat_id=chat_id, message_id=message_id)
                except TgError:
                    pass

    def toggle(self, chat_id, key):
        with self.lock:
            c = self.chat(chat_id)
            place, push = c["notify"], c["push"]
        if key != "push":
            if key not in c["remind"]:
                return None
            with self.lock:
                c["remind"][key] = not c["remind"][key]
                self.save()
            return "Збережено"
        if not push and not place:
            return f"Спершу додайте адресу: «{ADD_ADDRESS}»"
        toast = "Збережено"
        try:
            if push:
                if place:
                    self.unsubscribe(chat_id)
            else:
                self.try_subscribe(chat_id, place)
        except ApiError as e:
            if push or not site_down(e):
                return f"⚠️ {e}"
            toast = "Збережено. Сайт зараз не відповідає — сповіщення про зміни підключаться протягом години після відновлення"
        with self.lock:
            c["push"] = not push
            self.save()
        return toast

    # --- закріплені: «Меню» (несе клавіатуру; Telegram прибирає її разом із повідомленням) і останній статус
    def pin(self, chat_id, key, message_id):
        """Закріпити повідомлення як «menu» чи «status»; попереднє того ж виду відкріпити."""
        with self.lock:
            c = self.chat(chat_id)
            old, c[f"{key}_msg"] = c.get(f"{key}_msg"), message_id
            self.save()
        try:
            if old and old != message_id:
                self.tg("unpinChatMessage", chat_id=chat_id, message_id=old)
        except TgError:  # уже відкріплене чи видалене
            pass
        try:
            self.tg("pinChatMessage", chat_id=chat_id, message_id=message_id, disable_notification=True)
            return True
        except TgError:  # повідомлення видалено
            return False

    def ensure_menu(self, chat_id, force=False):
        """Повідомлення-«Меню» (довідка + клавіатура меню; не закріплюється: клавіатура тримається на самому
        повідомленні, «🧹» і нічна очистка його не видаляють). force — нове (змінились кнопки — Telegram не дає їх
        правити — або /start: меню могли видалити), старе — видалити, якщо Telegram дасть (до 48 год)."""
        with self.writing(chat_id):
            with self.lock:
                old = self.chat(chat_id).get("menu_msg")
            if self.is_stopped(chat_id):
                return
            if old and not force and not self.menu_gone(chat_id, old):
                return
            sent = self.send(chat_id, MENU_TEXT, KEYBOARD) or {}
            if sent.get("message_id"):
                with self.lock:
                    self.chat(chat_id)["menu_msg"] = sent["message_id"]
                    self.save()
                if old:
                    try:
                        self.tg("deleteMessage", chat_id=chat_id, message_id=old)
                    except TgError:
                        pass

    def menu_gone(self, chat_id, message_id):
        """Користувач видалив «Меню»? Telegram про це не каже, а правити повідомлення з клавіатурою меню не дає:
        «can't be edited» — є, «not found» — видалено."""
        try:
            self.tg("editMessageText", chat_id=chat_id, message_id=message_id, text=MENU_TEXT, parse_mode="HTML")
        except TgError as e:
            return "not found" in str(e)
        return False

    def refresh_status(self, chat_id):
        """Оновити закріплений статус на місці (після push від сервера, за графіком). Помилки — без повідомлень
        користувачу: refresh_due спробує ще раз через STATUS_RETRY. → True, якщо не відповів сайт."""
        with self.lock:
            c = self.chat(chat_id) if str(chat_id) in self.state else {}
            place = c.get("notify")
        if not place or c.get("stopped"):
            return
        try:
            r = self.lookup_place(chat_id, place, STATUS_TIMEOUT)
        except ApiError as e:
            if not self.is_current(chat_id, place):  # помилка стосується вже не активної адреси
                return site_down(e)
            self.retry_status(chat_id, STATUS_RETRY if site_down(e) else  # адреса зникла із сайту — частіше не поможе
                              max(STATUS_RETRY, timedelta(seconds=e.retry_after)) if e.kind == "rate" else
                              timedelta(minutes=30))
            return site_down(e)
        with self.writing(chat_id):
            with self.lock:  # поки чекали графік, могли зупинити бота, змінити чи видалити адресу
                c = self.state.get(str(chat_id)) or {}
                message_id = c.get("status_msg")
                if c.get("stopped") or not c.get("notify"):
                    return
                if c["notify"] != place:
                    return self.retry_status(chat_id, timedelta(0))  # наступне коло покаже нову адресу
            self.plan_status(chat_id, r)
            try:
                self.ensure_menu(chat_id)  # «Меню» видалили — повернути разом з автооновленням
                try:
                    if message_id:  # немає — сайт не відповів на /start чи першу адресу
                        self.edit_status(chat_id, message_id, r, place)
                        if self.status_pinned(chat_id, message_id) or self.pin(chat_id, "status", message_id):
                            return
                except TgError as e:  # видалено — нове нижче; заблоковано — забути
                    if is_gone(e):
                        raise
                self.new_status(chat_id, r, place, silent=True)
            except TRANSIENT as e:
                if isinstance(e, TgError) and is_gone(e):
                    self.forget(chat_id)  # бота заблоковано: інакше звірка щогодини підписувала б чат знову
                    return
                print(f"dtek-bot: оновлення статусу: {type(e).__name__}: {e}", flush=True)
                self.retry_status(chat_id, STATUS_RETRY)

    def retry_status(self, chat_id, delay):
        with self.lock:
            self.status_due[chat_id] = now_kyiv() + delay

    def plan_status(self, chat_id, r):
        with self.lock:
            self.status_due[chat_id] = next_status_change(r, now_kyiv())

    def refresh_due(self, now):
        """Оновити закріплені статуси, у яких за графіком змінився рядок «Зараз» (світло вимкнули/увімкнули)."""
        with self.lock:
            chats = {int(cid): c["notify"]["provider"] for cid, c in self.state.items()
                     if c.get("notify") and not c.get("stopped")}
            due = []
            for chat_id in chats:
                if chat_id not in self.status_due:  # після запуску — до найближчої межі півгодини
                    self.status_due[chat_id] = (now.replace(minute=now.minute // 30 * 30, second=15, microsecond=0)
                                                + timedelta(minutes=30))
                if now >= self.status_due[chat_id]:
                    due.append((self.status_due[chat_id], chat_id))
                    self.status_due[chat_id] = now + STATUS_RETRY  # якщо до чату черга не дійде
        down = set()  # сайт не відповів одному чату — решту чатів постачальника не чекаємо до наступної спроби
        for _, chat_id in sorted(due):  # пропущені — раніше за того, хто не дочекався: одна погана адреса не блокує всіх
            if chats[chat_id] not in down and self.refresh_status(chat_id):
                down.add(chats[chat_id])

    def status_pinned(self, chat_id, message_id):
        """Статус закріплений? Bot API бачить лише останнє закріплене — а закріплюємо тільки статус."""
        chat = self.tg("getChat", chat_id=chat_id) or {}
        return (chat.get("pinned_message") or {}).get("message_id") == message_id

    def new_status(self, chat_id, r, place, note="", silent=False, replace=False, again=False):
        """Графік активної адреси — у закріплений статус. Наявний правиться на місці й закріплюється ще раз
        (новим не замінюємо: старше 48 год Telegram видалити не дасть — і воно висіло б назавжди). Нове
        повідомлення — якщо статус видалено; replace — якщо Telegram дає видалити старий (до 48 год); again — завжди.
        Поки чекали графік, бота зупинили чи змінили адресу — нічого не робить. → True, якщо виправлено наявний."""
        with self.writing(chat_id):
            if not self.is_current(chat_id, place):
                return
            self.plan_status(chat_id, r)
            self.ensure_menu(chat_id)
            with self.lock:
                old = self.chat(chat_id).get("status_msg")
            if old and replace:
                refusal = self.delete_one(chat_id, old)
                if refusal is None or NOT_FOUND in refusal:
                    old = None
            if old and not again:
                try:
                    self.edit_status(chat_id, old, r, place, note)
                    if (not replace and self.status_pinned(chat_id, old)) or self.pin(chat_id, "status", old):
                        return True
                except TgError:  # видалено
                    pass
            sent = self.post_status(chat_id, r, place, note, silent)
            if sent.get("message_id"):
                try:
                    self.pin(chat_id, "status", sent["message_id"])
                finally:  # і коли закріпити не дала мережа: status_msg уже новий, до старого ніхто не повернеться
                    if old:
                        try:
                            self.tg("deleteMessage", chat_id=chat_id, message_id=old)
                        except TRANSIENT:  # старше 48 год — застарілий графік не лишаємо; уже видалено — теж не вийде
                            try:
                                self.edit_content(chat_id, old, OLD_STATUS, render_blank(), None)
                            except TRANSIENT:
                                pass

    def replace_status(self, chat_id, r, place, note="", again=False):
        """Статус після дії користувача (обрав чи додав адресу, «🧹»): новий замість наявного, бо видалене з телефона
        зникає лише в користувача, а боту Telegram каже, що повідомлення на місці. Старший за 48 год не видалити —
        правимо на місці, щоб не лишати в чаті зайвого. → True, якщо виправлено на місці."""
        try:
            return self.new_status(chat_id, r, place, note, replace=True, again=again)
        except TRANSIENT:  # закріплений статус може бути ще про стару адресу — виправить найближче оновлення
            self.retry_status(chat_id, timedelta(0))
            raise

    def clear(self, chat_id, last_id):
        """Лишити в чаті тільки «Меню» і свіжий закріплений статус активної адреси.
        Сайт не відповів за SLOW_AFTER — статус лишається, який був (оновиться сам), а чат очищується однаково.
        Потім видаляється решта: свої, користувача, push сервера, службові «закріплено». Номери повідомлень у приватному чаті йдуть
        підряд, тож видаляємо діапазон."""
        with self.lock:
            place = self.chat(chat_id)["notify"]
        r = None
        if place:
            try:
                r = self.lookup_place(chat_id, place, SLOW_AFTER)
            except ApiError:
                self.retry_status(chat_id, timedelta(0))
        with self.writing(chat_id):  # до кінця видалення: інакше новий статус паралельної дії потрапить у діапазон
            if r is not None:
                self.replace_status(chat_id, r, place)
            else:
                self.ensure_menu(chat_id)
            if self.is_stopped(chat_id):  # /stop, поки чекали графік
                return
            if not place:
                hint = self.send(chat_id, f"Адрес немає. «{ADD_ADDRESS}» — додати адресу.") or {}
            with self.lock:
                c = self.chat(chat_id)
                if not place:
                    c["status_msg"] = hint.get("message_id")
                keep = {c.get("menu_msg"), c.get("status_msg")} - {None}
                self.save()
            top = max([last_id, *keep]) + 3  # +службові «закріплено» після нових
            self.delete_ids(chat_id, [i for i in range(top, max(top - CLEAR_DEPTH, 0), -1) if i not in keep])

    def delete_one(self, chat_id, message_id):
        """→ None — видалено, інакше текст відмови. 429 і 5xx — виняток."""
        try:
            self.tg("deleteMessage", chat_id=chat_id, message_id=message_id)
        except TgError as e:
            if e.code == 429 or e.code >= 500:
                raise
            return str(e)

    def delete_ids(self, chat_id, ids):
        """Видалити повідомлення; ids — від новіших до старіших. 429 і 5xx — виняток: видалено не все."""
        for i in range(0, len(ids), 100):  # deleteMessages — до 100 за раз, відсутні пропускає
            batch = ids[i:i + 100]
            try:
                self.tg("deleteMessages", chat_id=chat_id, message_ids=batch)
            except TgError as e:  # одне невидаленне повідомлення зриває всю пачку — тоді поштучно
                if e.code == 429 or e.code >= 500:
                    raise
                refusals = [self.delete_one(chat_id, message_id) for message_id in batch]
                if None not in refusals and any(NOT_FOUND not in x for x in refusals):
                    break  # уся пачка старша за 48 год (далі ще старші) або чат недоступний

    # --- нічна очистка: Bot API не дає читати історію, тож бот сам веде хронологію (номер, час) повідомлень чату.
    # Номери в приватному чаті ростуть з часом: якщо повідомлення N старше 24 год — старші й усі до нього.
    def track(self, chat_id, message_id, date=None, create=False):
        with self.lock:
            if not create and str(chat_id) not in self.state:
                return
            seen = self.chat(chat_id).setdefault("seen", [])
            if not seen or message_id > seen[-1][0]:
                # shortcut: без save() — запишеться з найближчим збереженням стану; після збою частина міток губиться
                seen.append([message_id, int(date or time.time())])
                del seen[:-500]

    def sweep(self, now_ts, finished=None):
        """Видалити в усіх чатах повідомлення, старші за SWEEP_AGE, крім закріплених «Меню» і статусу.
        finished — чати, вже очищені в цьому проході (доповнюється). → False, якщо десь не вдалося.
        swept — номер, до якого все вже старше 48 год: молодші лишаються в seen, тож наступний прохід перевірить їх ще раз."""
        finished = set() if finished is None else finished
        done, cleaned, known_total, deleted, refused = True, 0, 0, 0, []
        with self.lock:
            chats = [cid for cid in self.state if cid not in finished]
        for cid in chats:
            with self.lock:
                c = self.state.get(cid)
                if c is None or c.get("stopped"):  # зупинений чат не чіпаємо
                    continue
                expired = [i for i, t in c.get("seen") or [] if t <= now_ts - DELETE_LIMIT]
                if expired:
                    c["swept"], c["seen"] = max(expired), [x for x in c["seen"] if x[0] > max(expired)]
                    self.save()
                swept = c.get("swept", 0)
                keep = {c.get("menu_msg"), c.get("status_msg")}
                old = [i for i, t in c.get("seen") or [] if t <= now_ts - SWEEP_AGE and i > swept]
            if not old:
                continue
            top = max(old)
            known = [i for i in reversed(old) if i not in keep]
            try:
                # відомі — поштучно: видно відмову, і одне невидаленне не зриває пачку; решта (службові тощо) — пачками
                results = [self.delete_one(int(cid), i) for i in known]
                skip = keep.union(known)
                self.delete_ids(int(cid), [i for i in range(top, max(swept, top - CLEAR_DEPTH), -1) if i not in skip])
            except TRANSIENT as e:
                print(f"dtek-bot: нічна очистка: {type(e).__name__}: {e}", flush=True)
                done = False
                continue
            finished.add(cid)
            cleaned += 1
            known_total += len(known)
            deleted += results.count(None)
            refused += [x for x in results if x and NOT_FOUND not in x]
        print(f"dtek-bot: нічна очистка: чатів {cleaned}, перевірено повідомлень {known_total}, "
              f"видалено {deleted}, не видалено {len(refused)}"
              + (f" ({'; '.join(sorted(set(refused)))})" if refused else ""), flush=True)
        return done

    def sweep_due(self, now):
        """Щодня два проходи: о SWEEP_HOUR і через годину (наступної ночі повідомленню вже понад 48 год, тож
        одна спроба могла б його пропустити назавжди). Вдалося не в усіх чатах — ще раз через SWEEP_RETRY."""
        this_pass = (now.date(), min(now.hour, SWEEP_HOUR + 1))
        if now.hour < SWEEP_HOUR or self.swept_pass == this_pass:
            return
        if self.sweeping[0] != this_pass:
            self.sweeping = (this_pass, set())
        elif now < self.sweep_after:
            return
        self.sweep_after = now + SWEEP_RETRY
        if self.sweep(time.time(), self.sweeping[1]):  # не now.timestamp(): now — київський час без поясу, на сервері дав би UTC+2
            self.swept_pass = this_pass

    def try_subscribe(self, chat_id, place):
        """subscribe(); не вдалося — позначити чат: sync_subscriptions повторить."""
        try:
            result = self.subscribe(chat_id, place["address"], place["provider"])
        except ApiError:
            with self.lock:
                self.chat(chat_id)["resub"] = True
                self.save()
            raise
        with self.lock:
            if self.chat(chat_id).pop("resub", None):
                self.save()
        return result

    def sync_subscriptions(self, pause=SYNC_PAUSE, gap=1):
        """Сервер міг загубити підписку (бот про це не дізнається) або subscribe не вдався — підписати знову там,
        де сповіщення увімкнено, а підписки на сервері немає (чи інший постачальник, чи позначено resub). Повторний
        POST без потреби шкодить: сервер перезаписує знімок, і зміна між опитуваннями не прийде. → (перевірено,
        відновлено, не вдалося) або None, якщо сервер не відповів (спробуємо наступного разу)."""
        with self.lock:
            chats = [(int(cid), c["notify"], bool(c.get("resub"))) for cid, c in self.state.items()
                     if c.get("push") and c.get("notify") and not c.get("stopped")]
        checked = restored = failed = 0
        for chat_id, place, resub in chats:
            try:
                info = self.subscription(chat_id) or {}
            except ApiError:  # сервер недоступний чи GET ще не викладено (404) — тихо, наступного разу
                return None
            checked += 1
            time.sleep(gap)  # ліміт сервера 60/хв на 127.0.0.1 — спільний для всіх запитів бота без X-Forwarded-For
            if (info.get("subscribed") and info.get("provider") == place["provider"]
                    and info.get("address") == place["address"] and not resub):
                continue
            with self.lock:  # поки чекали — могли вимкнути сповіщення чи змінити адресу
                c = self.state.get(str(chat_id)) or {}
                if not (c.get("push") and c.get("notify") == place and not c.get("stopped")):
                    continue
            try:
                result = self.try_subscribe(chat_id, place) or {}
                restored += 1
            except ApiError:
                failed += 1
                time.sleep(pause)
                continue
            with self.lock:
                c = self.state.get(str(chat_id)) or {}
                address = result.get("address")
                if self.is_current(chat_id, place) and c.get("push") and address and address != place["address"]:
                    # адреса не з відповіді сервера (старі записи) — беремо його написання, інакше POST щогодини
                    for p in c["saved"]:
                        if p == place:
                            p["address"] = address
                    c["notify"] = place = dict(place, address=address)
                    self.save()
            self.settle_subscription(chat_id, place)
            time.sleep(pause)
        if restored or failed:
            print(f"dtek-bot: підписки: перевірено {checked}, відновлено {restored}, не вдалося {failed}", flush=True)
        return checked, restored, failed

    def settle_subscription(self, chat_id, place):
        """Після POST: поки він ішов, могли вимкнути сповіщення, зупинити бота чи змінити адресу."""
        with self.lock:
            c = self.state.get(str(chat_id)) or {}
            now_place = c.get("notify") if c.get("push") and not c.get("stopped") else None
        if now_place == place:
            return
        try:
            if now_place:
                self.try_subscribe(chat_id, now_place)
            else:
                self.unsubscribe(chat_id)
        except ApiError:
            pass

    def stop(self, chat_id):
        """/stop: зупинити бота для чату. Підписка й нагадування вимикаються (як були — у "stopped", для /start),
        статус і «Меню» прибираються, клавіатура ховається. Адреси й налаштування лишаються."""
        with self.lock:
            c = self.chat(chat_id)
            push = c["push"] and c["notify"]
        if push:
            try:
                self.unsubscribe(chat_id)
            except ApiError as e:
                return self.send(chat_id, f"⚠️ Не вдалося зупинити: {html.escape(str(e))}")
        with self.writing(chat_id):
            with self.lock:
                c = self.state.get(str(chat_id))  # поки чекали: чат могли забути (бота заблоковано)…
                if not c or c.get("stopped"):  # …або вже зупинив інший /stop — не затерти збережені налаштування
                    return
                c["stopped"] = {"push": c["push"], "remind": dict(c["remind"])}
                c["push"], c["remind"] = False, {key: False for key in c["remind"]}
                status, menu = c.pop("status_msg", None), c.pop("menu_msg", None)
                c["awaiting"] = False
                self.status_due.pop(chat_id, None)
                self.save()
            for message_id in (status, menu):
                if message_id:
                    self.remove_message(chat_id, message_id)
            self.send(chat_id, STOPPED, {"remove_keyboard": True})

    def start(self, chat_id):
        """/start: довідка, «Меню», статус активної адреси; після /stop — і сповіщення, як були до нього."""
        with self.lock:
            c = self.chat(chat_id)
            was = c.pop("stopped", None)
            if was:
                c["push"], c["remind"] = was["push"], was["remind"]
                self.save()
            place, push = c["notify"], c["push"]
        note = ""
        if was and push and place:
            try:
                self.try_subscribe(chat_id, place)
            except ApiError as e:
                note = f"\n\n⚠️ Не вдалося увімкнути сповіщення про зміни: {html.escape(str(e))}"
        self.send_late(chat_id, HELP)
        self.ensure_menu(chat_id, force=True)  # нове: старе могли видалити — кнопки повертаються
        if was and place:
            try:
                self.new_status(chat_id, self.lookup_place(chat_id, place), place, note)
            except ApiError as e:
                self.notice(chat_id, f"⚠️ {e}")
                self.retry_status(chat_id, timedelta(0))  # статус надішле найближче оновлення

    # --- нагадування за графіком (окремий потік, раз на 30 с)
    def tick(self, now):
        with self.lock:
            chats = [(int(cid), c["notify"], dict(c["remind"]), set(c["fired"]))
                     for cid, c in self.state.items() if c.get("notify") and any(c.get("remind", {}).values())]
        self.retry = {k: v for k, v in self.retry.items() if k in {x[0] for x in chats}}  # нагадування вимкнули
        down = set()  # постачальники, що в цьому проході не відповіли: решта їхніх чатів — без запиту
        for chat_id, place, remind, fired in chats:
            not_before, step = self.retry.get(chat_id, (None, -1))
            paused = bool(not_before and now < not_before)  # сервер не питаємо, але відоме нагадування — вчасно
            try:
                self.remind(chat_id, place, remind, fired, now, down | {place["provider"]} if paused else down)
                if paused:
                    continue
                self.retry.pop(chat_id, None)
                if self.error_logged and not self.retry:
                    print(f"dtek-bot: нагадування: сервер знову відповідає (помилок після останнього запису: "
                          f"{self.errors})", flush=True)
                    self.errors, self.error_logged = 0, None
            except TgError as e:
                if is_gone(e):  # бота заблоковано, акаунт видалено — подія my_chat_member могла загубитись
                    self.forget(chat_id)
                else:
                    print(f"dtek-bot: нагадування: TgError: {e}", flush=True)
            except (ApiError, OSError) as e:  # пауза за цією адресою; адреси в журнал не пишемо
                if paused:  # графіка ще не було жодного разу
                    continue
                step = min(step + 1, len(RETRY_STEPS) - 1)
                self.retry[chat_id] = (now + RETRY_STEPS[step], step)
                self.errors += 1
                if not self.error_logged or now - self.error_logged >= ERROR_LOG_EVERY:
                    print(f"dtek-bot: нагадування: {type(e).__name__}: {e} (помилок: {self.errors}, "
                          f"наступна спроба за {RETRY_STEPS[step].seconds // 60 or 0.5:g} хв)", flush=True)
                    self.errors, self.error_logged = 0, now

    def forget(self, chat_id):
        """Чат більше недоступний: відписати на сервері й прибрати все про нього (адреси — особисті дані)."""
        with self.lock:
            c = self.state.pop(str(chat_id), None)
            self.cache.pop(chat_id, None)
            if c is not None:
                self.save()
        if c and c.get("push") and c.get("notify"):
            try:
                self.unsubscribe(chat_id)
            except ApiError:  # сервер однаково прибере підписку, щойно Telegram відмовить йому
                pass
        if c is not None:
            print("dtek-bot: чат відв'язано (бота заблоковано)", flush=True)

    def remind(self, chat_id, place, remind, fired, now, down):
        """Сервер не відповів — нагадування за останнім відомим графіком (лише на дні, що в ньому є); помилка все одно
        летить у tick (пауза між повторами, журнал)."""
        at, r = self.cache.get(chat_id, (None, None))
        if r is None:
            with self.lock:
                r = self.chat(chat_id).get("last_lookup")  # після перезапуску: збережений, але не свіжий
        error = None
        if place["provider"] in down:  # сайт щойно не відповів іншому чату — не чекаємо його вдруге
            if r is None:
                raise ApiError("Сервер графіків недоступний. Спробуйте пізніше")
        elif at is None or now - at > PLAN_TTL:
            try:
                r, at = self.lookup_place(chat_id, place, BG_TIMEOUT), now
            except (ApiError, OSError) as e:
                if site_down(e):
                    down.add(place["provider"])
                if r is None:
                    raise
                error = e
        if not due_reminders(r, now, remind, fired):
            if error:
                raise error
            return
        if not error and place["provider"] not in down and now - at > SEND_TTL:  # графік міг змінитися — по свіжому
            try:
                r = self.lookup_place(chat_id, place, BG_TIMEOUT)
            except (ApiError, OSError) as e:
                if site_down(e):
                    down.add(place["provider"])
                error = e
        for t, kind, lead in due_reminders(r, now, remind, fired):
            with self.lock:
                if not self.is_current(chat_id, place):  # поки чекали графік, бота зупинили чи змінили адресу
                    return
                c = self.chat(chat_id)
                c["fired"] = (c["fired"] + [fired_key(t, lead)])[-20:]
                self.save()
            left = -(-(t - now).total_seconds() // 60)
            title = "Скоро увімкнення" if kind == "on" else "Скоро вимкнення"
            text = (f"⏰ <b>{title}</b>\nЧерез {left:.0f} хвилин {'увімкнуть' if kind == 'on' else 'вимкнуть'} "
                    f"світло (о {t:%H:%M})\n{html.escape(place['address'])}")
            try:
                self.send(chat_id, text)
            except TRANSIENT as e:  # 429, тайм-аут — повторимо наступного кола (REMIND_WINDOW обмежить повтори)
                with self.lock:
                    c = self.chat(chat_id)
                    c["fired"] = [k for k in c["fired"] if k != fired_key(t, lead)]
                    self.save()
                if isinstance(e, TgError):
                    raise
                raise TgError(f"{type(e).__name__}: {e}") from None  # OSError tick вважав би збоєм сервера: пауза до 4 хв
        if error:
            raise error


def make_hook(bot):
    """Обробник POST /api/changed {"chat_id": N, "message_id": M (необов'язково)}: сервер щойно надіслав цьому чату push про зміни —
    оновити закріплений статус. Лише з цього комп'ютера; відповідь одразу, оновлення — у фоні."""
    class Hook(BaseHTTPRequestHandler):
        def _reply(self, status):
            body = json.dumps({"ok": status == 200}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                return self._reply(403)
            if self.path != "/api/changed":
                return self._reply(404)
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) if 0 < length <= 1024 else b"")
                chat_id, message_id = body["chat_id"], body.get("message_id")
            except (ValueError, KeyError, TypeError, AttributeError):
                chat_id = message_id = None
            is_id = lambda v: isinstance(v, int) and not isinstance(v, bool)
            if not is_id(chat_id) or (message_id is not None and not is_id(message_id)):
                return self._reply(400)
            if message_id:  # номер push сервера — у хронологію для нічної очистки
                bot.track(chat_id, message_id)
            self._reply(200)
            threading.Thread(target=bot.refresh_status, args=(chat_id,), daemon=True).start()

        def log_message(self, *args):  # без chat_id у журналі
            pass

    return Hook


def sync_forever(bot):
    while True:
        try:
            bot.sync_subscriptions()
        except Exception as e:  # потік не повинен померти; без chat_id
            print(f"dtek-bot: підписки: {type(e).__name__}: {e}", flush=True)
        time.sleep(SYNC_EVERY)


def remind_forever(bot):
    """Лише нагадування: повільний сайт в оновленні статусів чи нічній очистці їх не затримує."""
    while True:
        try:
            bot.tick(now_kyiv())
        except Exception as e:  # потік нагадувань не повинен померти від однієї помилки
            print(f"dtek-bot: нагадування: {type(e).__name__}: {e}", flush=True)
        time.sleep(30)


def status_forever(bot):
    while True:
        now = now_kyiv()
        try:
            bot.refresh_due(now)
        except Exception as e:
            print(f"dtek-bot: оновлення статусу: {type(e).__name__}: {e}", flush=True)
        time.sleep(30)


def sweep_forever(bot):
    """Окремо від статусів: ті можуть довго чекати сайт, а очистці він не потрібен."""
    while True:
        try:
            bot.sweep_due(now_kyiv())
        except Exception as e:
            print(f"dtek-bot: нічна очистка: {type(e).__name__}: {e}", flush=True)
        time.sleep(30)


def telegram(token, base="https://api.telegram.org"):
    def call(method, **params):
        if any(isinstance(v, bytes) for v in params.values()):  # файл (картинка) — multipart/form-data
            boundary = os.urandom(16).hex()
            parts = []
            for k, v in params.items():
                head = f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"'
                if isinstance(v, bytes):
                    parts.append(f'{head}; filename="{k}.png"\r\nContent-Type: image/png\r\n\r\n'.encode() + v)
                else:
                    parts.append(f"{head}\r\n\r\n{v if isinstance(v, str) else json.dumps(v)}".encode())
            data = b"\r\n".join(parts) + f"\r\n--{boundary}--\r\n".encode()
            content_type = f"multipart/form-data; boundary={boundary}"
        else:
            data, content_type = json.dumps(params).encode("utf-8"), "application/json"
        req = urllib.request.Request(f"{base}/bot{token}/{method}", data=data,
                                     headers={"Content-Type": content_type})
        try:
            with urllib.request.urlopen(req, timeout=params.get("timeout", 0) + 30) as r:
                return json.loads(r.read())["result"]
        except urllib.error.HTTPError as e:  # в тексті помилки немає URL, отже й токена
            with e:
                try:
                    description = json.loads(e.read()).get("description")
                except ValueError:
                    description = None
            raise TgError(description or f"HTTP {e.code}", e.code) from None
    return call


def read_token():
    token = os.environ.get("DTEK_BOT_TOKEN", "").strip()
    if not token and os.environ.get("DTEK_BOT_TOKEN_FILE"):
        token = Path(os.environ["DTEK_BOT_TOKEN_FILE"]).read_text(encoding="utf-8").strip()
    if not token:
        sys.exit("Задайте DTEK_BOT_TOKEN або DTEK_BOT_TOKEN_FILE (токен від @BotFather)")
    return token


def run_safely(bot, update):
    try:
        bot.handle(update)
    except Exception as e:  # один зламаний запит не повинен зупиняти бота; адрес і токена в журналі немає
        print(f"dtek-bot: помилка обробки: {type(e).__name__}: {e}", flush=True)


TRANSIENT = (TgError, *TG_NETWORK)  # 5xx, таймаут, мережа, обірвана відповідь


def retry(tg, method, **params):
    """Виклик Telegram, що повторюється при тимчасових збоях. Невірний токен (401) — вихід: повтор не допоможе."""
    while True:
        try:
            return tg(method, **params)
        except TRANSIENT as e:
            if isinstance(e, TgError) and "unauthorized" in str(e).lower():
                raise SystemExit(f"dtek-bot: Telegram відхилив токен ({e})")
            print(f"dtek-bot: {method}: {type(e).__name__}: {e}", flush=True)
            time.sleep(5)


def main():
    tg = telegram(read_token())
    bot = Bot(tg)
    threading.Thread(target=remind_forever, args=(bot,), daemon=True).start()
    threading.Thread(target=status_forever, args=(bot,), daemon=True).start()
    threading.Thread(target=sweep_forever, args=(bot,), daemon=True).start()
    threading.Thread(target=sync_forever, args=(bot,), daemon=True).start()
    host, _, port = HOOK.rpartition(":")
    hook = ThreadingHTTPServer((host or "127.0.0.1", int(port)), make_hook(bot))
    threading.Thread(target=hook.serve_forever, daemon=True).start()
    print(f"dtek-bot: запущено, API {API}", flush=True)
    offset = None
    while True:
        updates = retry(tg, "getUpdates", timeout=50, offset=offset,
                        allowed_updates=["message", "callback_query", "my_chat_member"])
        for u in updates:
            offset = u["update_id"] + 1
            threading.Thread(target=run_safely, args=(bot, u), daemon=True).start()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
