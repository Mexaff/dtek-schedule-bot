import contextlib
import http.client
import io
import email
import json
from datetime import timedelta
import re
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import bot

SAMPLE = json.loads(Path(__file__).with_name("sample_dtek.json").read_text(encoding="utf-8"))


class FormatTest(unittest.TestCase):
    def test_sample(self):
        text = bot.format_result(SAMPLE, at("15:06"))
        self.assertIn("<b>м. Дніпро, вул. Калинова, 116</b>", text)
        self.assertIn("Черга 14.1 · ДТЕК", text)
        self.assertIn("Сьогодні, 14.12</b>: без світла 16,5 год", text)
        self.assertIn("01:00–07:30", text)
        self.assertIn("Завтра</b>: графік ще не опубліковано", text)
        # як у застосунку: плашка «По місту» без часу, далі стан зараз, коли оновлено, потім графіки
        self.assertIn("<blockquote>⚠️ <b>По місту:</b> Аварійні ремонтні роботи</blockquote>", text)
        self.assertNotIn("За наказом", text)  # вікно «Шановні клієнти!» застосунок не показує
        order = [text.index(x) for x in ("По місту", "Зараз: світла немає, до 16:30", "Статус адреси: 14:19 14.12.2026",
                                         "Графік оновлено ДТЕК: 14.12.2026 09:06", "Сьогодні")]
        self.assertEqual(order, sorted(order))
        self.assertNotIn("Екстрені", text)

    def test_current_status(self):
        self.assertIn("🟢 Зараз: світло є, до 10:00", bot.format_result(SAMPLE, at("08:10")))
        self.assertIn("🔴 Зараз: світла немає (до кінця графіка)", bot.format_result(SAMPLE, at("23:10")))
        self.assertIn("немає даних на сьогодні", bot.format_result(SAMPLE, at("08:10", 15)))
        r = json.loads(json.dumps(SAMPLE))
        r["schedule"]["tomorrow"] = {"date": "2026-12-15", "groups": {"GPV14.1": dict(
            r["schedule"]["today"]["groups"]["GPV14.1"], slots={str(i): "yes" if i > 2 else "maybe" for i in range(1, 25)})}}
        self.assertIn("🔴 Зараз: світла немає, до 00:00 завтра", bot.format_result(r, at("23:10")))
        self.assertIn("🟠 Зараз: можливе вимкнення, до 02:00", bot.format_result(r, at("00:30", 15)))

    def test_hours(self):
        self.assertEqual(bot.hours_off(["01:00-07:30", "22:00-24:00"]), "8,5 год")
        self.assertEqual(bot.hours_off(["10:00-14:00"]), "4 год")

    def test_outage_emergency_and_escaping(self):
        r = dict(SAMPLE, emergency=True, address="<Калинова>",
                 current={"outage": True, "reason": "Аварія", "start": "10:00", "estimated_end": "18:00"})
        text = bot.format_result(r, at("15:06"))
        self.assertIn("🔴 <b>За адресою немає світла:</b> Аварія, з 10:00, відновлення до 18:00", text)
        self.assertNotIn("Зараз:", text)
        self.assertIn("&lt;Калинова&gt;", text)
        self.assertIn("🔴 <b>Екстрені відключення — графік зараз не діє</b>", bot.format_result(dict(SAMPLE, emergency=True)))
        city = bot.format_result(dict(SAMPLE, city_notice={"reason": "Екстрені відключення", "emergency": True}))
        self.assertIn("<blockquote>🚨 <b>По місту:</b> Екстрені відключення</blockquote>", city)
        cek = bot.format_result(dict(SAMPLE, provider="cek", info_updated=None, city_notice=None,
                                     address_notice="Адреса є у списку окремого графіка ЦЕК"))
        self.assertIn("<blockquote>⚠️ Адреса є у списку окремого графіка ЦЕК</blockquote>", cek)
        self.assertNotIn("Статус адреси", cek)
        self.assertIn("Графік оновлено ЦЕК", cek)

    def test_day_without_outages_and_missing_group(self):
        day = {"date": "2026-12-15", "groups": {"G": {"available": True, "off": [], "maybe": []}}}
        self.assertIn("відключень не заплановано", bot._day("Завтра", day, "G"))
        self.assertIn("немає даних для черги", bot._day("Завтра", day, "X"))
        day["groups"]["G"]["maybe"] = ["08:00-09:00"]
        self.assertIn("можливо 08:00–09:00", bot._day("Завтра", day, "G"))


class FakeApi(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append((self.command, self.path, self.headers.get("X-Forwarded-For")))
        status, body, headers = self.server.reply
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_POST = do_DELETE = do_GET

    def log_message(self, *a):
        pass


class ApiCallTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeApi)
        cls.srv.seen = []
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def call(self, reply, user=None):
        self.srv.reply = reply
        return bot.api_call("GET", "/api/lookup?address=x", user, base=self.base)

    def test_ok_and_user_header(self):
        self.assertEqual(self.call((200, {"group": "G"}, {}), "tg-5"), {"group": "G"})
        self.assertEqual(self.srv.seen[-1][2], "tg-5")

    def test_address_error(self):
        with self.assertRaises(bot.ApiError) as c:
            self.call((400, {"error": "Вулицю не знайдено", "error_kind": "address"}, {}))
        self.assertEqual((str(c.exception), c.exception.kind), ("Вулицю не знайдено", "address"))

    def test_rate_limit(self):
        with self.assertRaises(bot.ApiError) as c:
            self.call((429, {"error": "x", "error_kind": "rate"}, {"Retry-After": "17"}))
        self.assertEqual((c.exception.kind, c.exception.retry_after), ("rate", 17))
        self.assertIn("через 17 с", str(c.exception))
        with self.assertRaises(bot.ApiError) as c:
            self.call((429, {}, {}))
        self.assertEqual(c.exception.retry_after, 60)

    def test_site_and_unreachable(self):
        with self.assertRaises(bot.ApiError) as c:
            self.call((503, {"error": "Сайт ДТЕК недоступний", "error_kind": "site"}, {}))
        self.assertEqual(c.exception.kind, "site")
        with self.assertRaises(bot.ApiError) as c:
            bot.api_call("GET", "/", base="http://127.0.0.1:1")
        self.assertIn("недоступний", str(c.exception))


def at(hm, day=14):
    return datetime(2026, 12, day, int(hm[:2]), int(hm[3:]))


class StatusQuoteTest(unittest.TestCase):
    def test_status_in_own_quote(self):
        text = bot.format_result(SAMPLE, at("15:20"))
        quotes = re.findall(r"<blockquote>(.*?)</blockquote>", text, re.S)
        self.assertEqual(len(quotes), 2)
        self.assertIn("По місту:", quotes[0])
        self.assertEqual(quotes[1], "🔴 Зараз: світла немає, до 16:30")
        self.assertLess(text.index("По місту"), text.index("Зараз"))
        no_city = bot.format_result(dict(SAMPLE, city_notice=None, address_notice=None), at("15:20"))
        self.assertEqual(re.findall(r"<blockquote>(.*?)</blockquote>", no_city, re.S), ["🔴 Зараз: світла немає, до 16:30"])
        outage = bot.format_result(dict(SAMPLE, current={"outage": True, "reason": "<аварія>"}), at("15:20"))
        self.assertIn("<blockquote>🔴 <b>За адресою немає світла:</b> &lt;аварія&gt;</blockquote>", outage)


class ChartTest(unittest.TestCase):
    def test_render(self):
        import chart
        self.assertIsNone(chart.render(dict(SAMPLE, schedule={"today": None, "tomorrow": None})))
        one = chart.render(SAMPLE)
        self.assertTrue(one.startswith(b"\x89PNG"))
        r = json.loads(json.dumps(SAMPLE))
        r["schedule"]["tomorrow"] = {"date": "2026-12-15", "groups": {"GPV14.1": dict(
            r["schedule"]["today"]["groups"]["GPV14.1"], slots={str(i): ["maybe", "mfirst", "no"][i % 3] for i in range(1, 25)})}}
        self.assertEqual(chart._days(r)[1][0], "Завтра 15.12")
        self.assertTrue(chart.blank().startswith(b"\x89PNG"))
        two = chart.render(r)
        height = lambda png: int.from_bytes(png[20:24], "big")  # IHDR
        self.assertGreater(height(two), height(one))  # другий рядок


class TelegramUploadTest(unittest.TestCase):
    def test_multipart_photo(self):
        got = {}

        class FakeTg(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                msg = email.message_from_bytes(f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode() + body)
                got.update({p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
                            for p in msg.get_payload()})
                got["path"] = self.path
                data = b'{"ok": true, "result": {"message_id": 5}}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass
        srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeTg)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            tg = bot.telegram("T", base=f"http://127.0.0.1:{srv.server_port}")
            res = tg("sendPhoto", chat_id=-7, photo=b"\x89PNGdata", caption="Черга 14.1", reply_markup={"a": 1})
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(res, {"message_id": 5})
        self.assertEqual(got["path"], "/botT/sendPhoto")
        self.assertEqual(got["photo"], b"\x89PNGdata")
        self.assertEqual(got["caption"].decode(), "Черга 14.1")
        self.assertEqual((got["chat_id"], json.loads(got["reply_markup"])), (b"-7", {"a": 1}))


class RetryTest(unittest.TestCase):
    def test_transient_errors_are_retried(self):
        errors = [bot.TgError("Bad Gateway"), TimeoutError("The read operation timed out"),
                  http.client.IncompleteRead(b"")]

        def tg(method, **params):
            if errors:
                raise errors.pop(0)
            return ["ok"]
        with mock.patch.object(bot.time, "sleep"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(bot.retry(tg, "getUpdates"), ["ok"])

    def test_bad_token_exits(self):
        def tg(method, **params):
            raise bot.TgError("Unauthorized")
        with self.assertRaises(SystemExit):
            bot.retry(tg, "getUpdates")


class ReminderLogicTest(unittest.TestCase):
    def test_transitions_from_sample(self):
        got = [(t.strftime("%H:%M"), k) for t, k in bot.transitions(SAMPLE)]
        self.assertEqual(got, [("01:00", "off"), ("07:30", "on"), ("10:00", "off"), ("16:30", "on"),
                               ("19:00", "off"), ("20:30", "on"), ("22:00", "off")])

    def test_tomorrow_continues_and_maybe_is_light(self):
        r = json.loads(json.dumps(SAMPLE))
        g = r["schedule"]["today"]["groups"]["GPV14.1"]
        tomorrow = {"date": "2026-12-15", "groups": {"GPV14.1": dict(g, slots={str(i): "maybe" for i in range(1, 25)})}}
        r["schedule"]["tomorrow"] = tomorrow
        self.assertEqual(bot.transitions(r)[-1], (at("00:00", 15), "on"))
        r["schedule"]["tomorrow"]["date"] = "2026-12-20"  # не наступний день — не склеюємо
        self.assertEqual(bot.transitions(r)[-1], (at("22:00"), "off"))
        r["schedule"]["today"] = None
        self.assertEqual(bot.transitions(r), [])

    def test_due(self):
        remind = {"off30": True, "off15": True, "on30": False, "on15": False}
        self.assertEqual(bot.due_reminders(SAMPLE, at("09:45"), remind, set()), [(at("10:00"), "off", 15)])
        self.assertEqual(bot.due_reminders(SAMPLE, at("09:30"), remind, set()), [(at("10:00"), "off", 30)])
        self.assertEqual(bot.due_reminders(SAMPLE, at("09:49"), remind, set()), [(at("10:00"), "off", 15)])
        self.assertEqual(bot.due_reminders(SAMPLE, at("09:50"), remind, set()), [])  # вікно минуло
        self.assertEqual(bot.due_reminders(SAMPLE, at("09:45"), remind, {bot.fired_key(at("10:00"), 15)}), [])
        self.assertEqual(bot.due_reminders(SAMPLE, at("07:00"), remind, set()), [])  # on30 вимкнено
        self.assertEqual(bot.due_reminders(SAMPLE, at("07:00"), dict(remind, on30=True), set()), [(at("07:30"), "on", 30)])
        self.assertEqual(bot.due_reminders(dict(SAMPLE, emergency=True), at("09:45"), remind, set()), [])
        self.assertEqual(bot.due_reminders(dict(SAMPLE, current={"outage": True}), at("09:45"), remind, set()), [])


class SyncWithRealServerTest(unittest.TestCase):
    """Звірка 61 чату з справжнім обробником сервера: прямі запити бота з 127.0.0.1 без X-Forwarded-For — без
    ліміту за IP (раніше GET /api/subscribe упирався б у 60 на годину)."""

    def test_61_chats(self):
        import sys
        server = Path(__file__).resolve().parents[1] / "dtek-schedule-server"
        if not server.is_dir():
            self.skipTest("потрібен код сервера поруч: ../dtek-schedule-server")
        sys.path.insert(0, str(server))
        try:
            from dtek_server.app import make_handler
            from dtek_server.push import Store
            from tests.test_push import FakeSite, result
        finally:
            sys.path.pop(0)
        store, r = Store(":memory:"), result()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(FakeSite(), store))
        httpd.RequestHandlerClass.log_message = lambda *a: None
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as d, mock.patch("bot.API", f"http://127.0.0.1:{httpd.server_port}"):
                b = bot.Bot(lambda *a, **k: {}, Path(d) / "state.json")
                place = {"address": r["address"], "provider": "dtek"}
                for chat in range(1, 62):
                    b.chat(chat).update(saved=[dict(place)], notify=dict(place), push=True)
                    if chat != 61:  # у 61-го підписки на сервері немає
                        store.add(f"tg:{chat}", r, "dtek")
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(b.sync_subscriptions(pause=0, gap=0), (61, 1, 0))
                self.assertEqual(store.count(), 61)
                self.assertEqual(b.sync_subscriptions(pause=0, gap=0), (61, 0, 0))  # 122 GET — без 429
        finally:
            httpd.shutdown()
            httpd.server_close()
            store._db.close()


class BotTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.calls, self.api = [], []
        self.lookup_reply = SAMPLE
        self.tg_error = {}  # метод → текст TgError
        self.msg_id = 100

        def tg(method, **params):
            self.calls.append((method, params))
            if method in self.tg_error:
                error = self.tg_error[method]
                raise error if isinstance(error, Exception) else bot.TgError(error)
            if method in ("sendMessage", "sendPhoto"):  # номер отримує лише нове повідомлення
                self.msg_id += 1
            return {"message_id": self.msg_id}

        def lookup(address, provider, user, timeout=None):
            self.api.append(("lookup", address, provider, user))
            if isinstance(self.lookup_reply, Exception):
                raise self.lookup_reply
            return dict(self.lookup_reply, provider=provider)

        self.bot = bot.Bot(tg, Path(self.dir.name) / "state.json", lookup,
                           lambda c, a, p: self.api.append(("sub", c, a, p)), lambda c: self.api.append(("unsub", c)))
        self.bot.background = lambda target, *args: target(*args)  # без потоку: результат видно одразу

    def tearDown(self):
        self.dir.cleanup()

    def text(self, chat, text):
        self.bot.handle({"message": {"chat": {"id": chat}, "text": text}})

    def add(self, chat, address, canonical=None):
        if canonical:
            self.lookup_reply = dict(SAMPLE, address=canonical)
        self.text(chat, bot.ADD_ADDRESS)
        self.text(chat, address)

    def press(self, chat, data, message_id=7):
        """→ текст спливаючої підказки (answerCallbackQuery)."""
        self.bot.handle({"callback_query": {"id": "q", "data": data,
                                            "message": {"chat": {"id": chat}, "message_id": message_id}}})
        method, params = self.calls[-1]
        self.assertEqual(method, "answerCallbackQuery")
        return params.get("text")

    def sent(self):
        """Надіслані повідомлення; у фото підпис — як text."""
        return [p if m == "sendMessage" else dict(p, text=p["caption"]) for m, p in self.calls
                if m in ("sendMessage", "sendPhoto")]

    def pid(self, chat=1, i=0):
        p = self.bot.chat(chat)["saved"][i]
        return bot.place_id(p["address"], p["provider"])

    def test_text_without_add_is_not_address(self):
        self.text(1, "Дніпро, Калинова, 116")
        self.assertIn("Додати адресу", self.sent()[-1]["text"])
        self.assertNotIn("reply_markup", self.sent()[-1])  # клавіатуру несе лише закріплене «Меню»
        self.assertEqual(self.api, [])

    def test_first_address_enables_notifications(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.assertEqual(self.api[0], ("lookup", "Дніпро, Калинова, 116", "dtek", "tg-1"))
        place = {"address": "м. Дніпро, вул. Калинова, 116", "provider": "dtek"}
        c = self.bot.chat(1)
        self.assertEqual((c["saved"], c["notify"], c["push"], c["awaiting"]), ([place], place, True, False))
        self.assertEqual(self.api[-1], ("sub", 1, place["address"], "dtek"))
        self.assertEqual(c["remind"], {"off30": True, "off15": True, "on30": False, "on15": False})
        last = self.sent()[-1]
        self.assertIn("Черга 14.1", last["text"])
        self.assertIn("Сповіщення увімкнено", last["text"])
        # під графіком — лише «Оновити»
        self.assertEqual(last["reply_markup"], {"inline_keyboard": [[{"text": "🔄 Оновити", "callback_data": f"r:{self.pid()}"}]]})
        self.text(1, "ще текст")  # після додавання знову не адреса
        self.assertIn("Додати адресу", self.sent()[-1]["text"])
        again = bot.Bot(lambda *a, **k: None, self.bot.state_file)  # стан пережив перезапуск
        self.assertEqual(again.chat(1)["notify"], place)

    def test_last_added_becomes_active_and_resubscribes(self):
        self.add(1, "a", "перша")
        self.add(1, "b", "друга")
        c = self.bot.chat(1)
        self.assertEqual(c["notify"]["address"], "друга")
        self.assertEqual(self.api[-1], ("sub", 1, "друга", "dtek"))
        self.assertNotIn("Сповіщення увімкнено", self.sent()[-1]["text"])
        self.add(1, "a", "перша")  # повторне додавання — без дубля, знову активна
        self.assertEqual([p["address"] for p in c["saved"]], ["перша", "друга"])
        self.assertEqual(c["notify"]["address"], "перша")
        for i in range(bot.MAX_SAVED + 1):
            self.add(1, f"x{i}", f"адреса {i}")
        self.assertEqual(len(c["saved"]), bot.MAX_SAVED)
        self.assertEqual(c["saved"][0], c["notify"])

    def test_address_error_keeps_waiting(self):
        self.lookup_reply = bot.ApiError("Вулицю не знайдено", "address")
        self.add(1, "Нікуди, 1")
        self.assertIn("Вулицю не знайдено", self.sent()[-1]["text"])
        self.assertTrue(self.bot.chat(1)["awaiting"])
        self.lookup_reply = SAMPLE
        self.text(1, "Дніпро, Калинова, 116")
        self.assertEqual(len(self.bot.chat(1)["saved"]), 1)

    def test_provider_in_add_prompt(self):
        self.text(1, bot.ADD_ADDRESS)
        self.assertIn("Шукаю в: <b>ДТЕК</b>", self.sent()[-1]["text"])
        self.assertEqual(self.press(1, "p:cek", 11), "Шукаю в ЦЕК")
        method, params = self.calls[-2]
        self.assertEqual((method, params["message_id"]), ("editMessageText", 11))
        self.assertIn("Шукаю в: <b>ЦЕК</b>", params["text"])
        self.text(1, "Дніпро, Калинова, 116")
        self.assertEqual(self.api[0][2], "cek")
        self.assertIn("· ЦЕК", self.sent()[-1]["text"])

    def test_add_prompt_links_provider_site(self):
        self.text(1, bot.ADD_ADDRESS)
        prompt = self.sent()[-1]
        self.assertIn('як на <a href="https://www.dtek-dnem.com.ua/ua/shutdowns">сайті ДТЕК</a>', prompt["text"])
        self.assertTrue(prompt["disable_web_page_preview"])
        self.press(1, "p:cek", 150)  # переключили на ЦЕК — та сама підказка, інше посилання
        method, params = self.calls[-2]
        self.assertEqual(method, "editMessageText")
        self.assertIn('як на <a href="https://cek.dp.ua/index.php/cpojivaham/pobutovi-spozhyvachi/'
                      'viznachennya-chergy.html">сайті ЦЕК</a>', params["text"])
        self.assertNotIn("dtek-dnem", params["text"])
        self.assertTrue(params["disable_web_page_preview"])

    def test_cancel_add_address(self):
        self.add(1, "Дніпро, Калинова, 116")
        saved = list(self.bot.chat(1)["saved"])
        self.text(1, bot.ADD_ADDRESS)
        prompt = self.sent()[-1]
        self.assertEqual(prompt["reply_markup"]["inline_keyboard"][-1][0]["callback_data"], "x:")
        self.assertTrue(self.bot.chat(1)["awaiting"])
        self.assertEqual(self.press(1, "x:", 150), "Додавання адреси скасовано")
        self.assertFalse(self.bot.chat(1)["awaiting"])
        self.assertIn(("deleteMessage", {"chat_id": 1, "message_id": 150}), self.calls)
        self.assertEqual(self.bot.chat(1)["saved"], saved)  # збережені адреси на місці
        n = len(self.api)
        self.text(1, "Дніпро, Пчілки, 5")
        self.assertEqual(len(self.api), n)  # текст після скасування — не адреса
        self.assertIn("натисніть", self.sent()[-1]["text"])
        # старе повідомлення: введення вже завершено, видалити не можна — прибираємо кнопки, без падіння
        self.tg_error["deleteMessage"] = "Bad Request: message can't be deleted"
        self.assertEqual(self.press(1, "x:", 150), "Введення адреси вже завершено")
        self.assertEqual(self.calls[-2][0], "editMessageReplyMarkup")
        # помилка пошуку: ❌ і під повідомленням про помилку
        self.text(1, bot.ADD_ADDRESS)
        self.lookup_reply = bot.ApiError("Адресу не знайдено", "address")
        self.text(1, "нісенітниця")
        self.assertEqual(self.sent()[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "x:")

    def test_nightly_sweep(self):
        self.add(1, "Дніпро, Калинова, 116")  # меню 101, підказка 102, статус 103 (закріплені 101 і 103)
        c = self.bot.chat(1)
        day, now = 24 * 3600, 2_000_000_000
        c["seen"] = [[101, now - 2 * day], [102, now - 2 * day], [103, now - 2 * day]]
        self.bot.handle({"message": {"chat": {"id": 1}, "message_id": 110, "date": now - day - 60, "text": "x"}})
        self.bot.track(1, 120, now - 3600)  # push сервера годину тому
        self.bot.track(1, 105)  # старший номер не додається — хронологія лише зростає
        self.assertEqual([x[0] for x in c["seen"]][-2:], [110, 120])
        n = len(self.calls)
        self.bot.sweep(now)
        deleted = [i for m, p in self.calls[n:] if m == "deleteMessages" for i in p["message_ids"]]
        # 103 і давніші — понад 48 год, Telegram їх не видалить
        self.assertEqual(deleted, list(range(109, 103, -1)))
        self.assertIn(("deleteMessage", {"chat_id": 1, "message_id": 110}), self.calls[n:])  # відоме — поштучно
        self.assertEqual((c["swept"], [x[0] for x in c["seen"]]), (103, [110, 120]))
        self.bot.sweep(now + day)  # наступної ночі — від 111 до 120
        self.assertEqual((c["swept"], [x[0] for x in c["seen"]]), (110, [120]))
        n = len(self.calls)
        self.bot.sweep(now + day)
        deleted = [i for m, p in self.calls[n:] if m == "deleteMessages" for i in p["message_ids"]]
        self.assertEqual(deleted, list(range(119, 110, -1)))

    def test_hook_tracks_push_message_id(self):
        self.add(1, "Дніпро, Калинова, 116")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), bot.make_hook(self.bot))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            def post(body):
                req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/api/changed",
                                             data=json.dumps(body).encode(), method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return r.status
                except urllib.error.HTTPError as e:
                    with e:
                        return e.code
            self.assertEqual(post({"chat_id": 1, "message_id": 500}), 200)
            self.assertEqual(post({"chat_id": 1, "message_id": "500"}), 400)
            self.assertEqual(post({"chat_id": 7, "message_id": 600}), 200)  # невідомий чат — стан не росте
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(self.bot.chat(1)["seen"][-1][0], 500)
        self.assertNotIn("7", self.bot.state)

    def test_status_refreshes_on_schedule_change(self):
        # графік SAMPLE: світла немає 10:00–16:30, 19:00–20:30, 22:00–24:00
        self.assertEqual(bot.next_status_change(SAMPLE, at("15:20")), at("16:30") + timedelta(seconds=15))
        self.assertEqual(bot.next_status_change(SAMPLE, at("16:31")), at("19:00") + timedelta(seconds=15))
        # кінець графіка (завтра не опубліковано) — оновити опівночі
        self.assertEqual(bot.next_status_change(SAMPLE, at("22:10")), at("00:00", 15) + timedelta(seconds=15))
        self.add(1, "Дніпро, Калинова, 116")
        status = self.bot.chat(1)["status_msg"]
        self.bot.status_due[1] = at("16:30") + timedelta(seconds=15)
        n = len(self.api)
        self.bot.refresh_due(at("16:20"))
        self.assertEqual(len(self.api), n)  # ще рано
        self.bot.refresh_due(at("16:31"))
        self.assertEqual(len(self.api), n + 1)  # межа — свіжий графік і правка статусу на місці
        edits = [p["message_id"] for m, p in self.calls if m == "editMessageMedia"]
        self.assertEqual(edits[-1], status)
        self.assertGreater(self.bot.status_due[1], at("16:31"))  # наступна межа запланована

    def test_refresh_cooldown(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.add(2, "Дніпро, Калинова, 116")
        clock = [1000.0]
        with mock.patch.object(bot.time, "monotonic", lambda: clock[0]):
            n = len(self.api)
            self.assertEqual(self.press(1, f"r:{self.pid()}", 42), "Оновлено")
            self.assertEqual(len(self.api), n + 1)
            clock[0] += 10
            m = len(self.calls)
            self.assertEqual(self.press(1, f"r:{self.pid()}", 42), "Зачекайте ще 20 с")
            self.assertEqual(len(self.api), n + 1)  # на сервер не ходили
            self.assertEqual([c[0] for c in self.calls[m:]], ["answerCallbackQuery"])  # повідомлення не чіпали
            self.press(2, f"r:{self.pid()}", 43)  # інший чат — свій відлік
            self.assertEqual(len(self.api), n + 2)
            clock[0] += 20
            self.press(1, f"r:{self.pid()}", 42)
            self.assertEqual(len(self.api), n + 3)  # минуло 30 с — знову на сервер

    @mock.patch.object(bot, "REFRESH_COOLDOWN", 0)
    def test_list_and_refresh_in_place(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.text(1, bot.MY_ADDRESSES)
        rows = self.sent()[-1]["reply_markup"]["inline_keyboard"]
        self.assertTrue(rows[0][0]["text"].startswith("🔔 "))
        self.assertIsNone(self.press(1, rows[0][0]["callback_data"]))  # графік — у закріплений статус
        self.assertIn("Черга 14.1", self.status_text())
        n = len(self.sent())
        self.assertEqual(self.press(1, f"r:{self.pid()}", 42), "Оновлено")
        method, params = self.calls[-2]
        self.assertEqual((method, params["message_id"]), ("editMessageMedia", 42))
        self.assertTrue(params["chart"].startswith(b"\x89PNG"))
        self.assertEqual(params["media"]["media"], "attach://chart")
        self.assertIn("Черга 14.1", params["media"]["caption"])
        self.assertEqual(len(self.sent()), n)
        m = len(self.calls)
        self.assertEqual(self.press(1, f"r:{self.pid()}", 42), "Без змін")  # той самий вміст — без завантаження
        self.assertEqual([c[0] for c in self.calls[m:]], ["answerCallbackQuery"])
        # повідомлення старої версії — текстове: картинку не вставити, оновлюємо текст
        self.tg_error["editMessageMedia"] = "Bad Request: there is no media in the message to edit"
        self.assertEqual(self.press(1, f"r:{self.pid()}", 43), "Оновлено")
        self.assertEqual((self.calls[-2][0], self.calls[-2][1]["message_id"]), ("editMessageText", 43))
        for method in ("editMessageMedia", "editMessageText", "editMessageCaption"):
            self.tg_error[method] = "Bad Request: message to edit not found"
        self.assertIsNone(self.press(1, f"r:{self.pid()}", 44))
        self.assertEqual(len(self.sent()), n + 1)  # не вдалося — нове повідомлення
        self.lookup_reply = bot.ApiError("Забагато запитів. Спробуйте через 5 с", "rate", 5)
        self.assertIn("через 5 с", self.press(1, f"r:{self.pid()}"))
        self.assertIn("меню", self.press(1, f"n:{self.pid()}"))  # стара кнопка 🔔 під графіком

    def test_settings_toggles(self):
        self.text(1, bot.SETTINGS)
        self.assertIn("ще не додано", self.sent()[-1]["text"])
        self.assertIn("Спершу додайте", self.press(1, "t:push"))
        self.add(1, "Дніпро, Калинова, 116")
        self.text(1, bot.SETTINGS)
        rows = self.sent()[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual([r[0]["text"][0] for r in rows[:-1]], ["✅", "✅", "✅", "❌", "❌"])
        self.assertEqual(self.press(1, "t:push", 9), "Збережено")
        self.assertEqual(self.api[-1], ("unsub", 1))
        self.assertFalse(self.bot.chat(1)["push"])
        method, params = self.calls[-2]
        self.assertEqual((method, params["message_id"]), ("editMessageText", 9))
        self.assertTrue(params["reply_markup"]["inline_keyboard"][0][0]["text"].startswith("❌"))
        self.press(1, "t:push")
        self.assertEqual(self.api[-1][0], "sub")
        self.press(1, "t:on15")
        self.assertTrue(self.bot.chat(1)["remind"]["on15"])

    def test_stop_and_start_again(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.press(1, "t:on15")
        c = self.bot.chat(1)
        menu, status, saved = c["menu_msg"], c["status_msg"], list(c["saved"])
        remind = dict(c["remind"])
        before = len(self.calls)
        self.text(1, "/stop")
        self.assertEqual(self.api[-1], ("unsub", 1))
        self.assertFalse(c["push"] or any(c["remind"].values()))
        self.assertEqual(c["stopped"], {"push": True, "remind": remind})  # для /start
        self.assertEqual(c["saved"], saved)
        self.assertFalse(c.get("menu_msg") or c.get("status_msg"))
        gone = [p["message_id"] for m, p in self.calls[before:] if m == "deleteMessage"]
        self.assertEqual(sorted(gone), sorted([menu, status]))
        reply = self.sent()[-1]
        self.assertEqual((reply["text"], reply["reply_markup"]), (bot.STOPPED, {"remove_keyboard": True}))
        # поки зупинено: на все — підказка про /start, без запитів до сервера й фонових оновлень
        n_api, before = len(self.api), len(self.calls)
        self.text(1, bot.MY_ADDRESSES)
        self.assertEqual(self.sent()[-1]["text"], bot.STOPPED)
        self.assertEqual(self.press(1, f"r:{self.pid()}"), bot.STOPPED)
        self.bot.refresh_status(1)
        self.bot.tick(at("09:45"))
        c["seen"] = [[50, 0]]
        self.bot.sweep(10 ** 9)
        self.assertEqual(len(self.api), n_api)
        self.assertFalse([m for m, _ in self.calls[before:] if m not in ("sendMessage", "answerCallbackQuery")])
        # /start — усе як було
        self.text(1, "/start")
        self.assertNotIn("stopped", c)
        self.assertEqual((c["push"], c["remind"]), (True, remind))
        self.assertEqual(self.api[-1][0], "lookup")
        self.assertIn(("sub", 1, saved[0]["address"], saved[0]["provider"]), self.api)
        self.assertTrue(c["menu_msg"] and c["status_msg"])
        self.assertEqual(self.calls[-1][0], "pinChatMessage")

    def test_delete_moves_active(self):
        self.text(1, bot.DELETE_ADDRESS)
        self.assertIn("немає", self.sent()[-1]["text"])
        self.add(1, "a", "перша")
        self.add(1, "b", "друга")
        self.text(1, bot.DELETE_ADDRESS)
        self.assertEqual(self.sent()[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"], f"d:{self.pid()}")
        self.assertIn("Видалено", self.press(1, f"d:{self.pid()}", 8))  # активна «друга»
        self.assertEqual(self.api[-1], ("sub", 1, "перша", "dtek"))
        self.assertEqual(self.bot.chat(1)["notify"]["address"], "перша")
        self.assertEqual(self.calls[-2][0], "editMessageText")
        self.press(1, f"d:{self.pid()}")
        self.assertEqual(self.api[-1], ("unsub", 1))
        self.assertIsNone(self.bot.chat(1)["notify"])
        self.assertIn("вже немає", self.press(1, "r:0000000000"))

    def two_addresses(self):
        """Чат 1: активна «друга», ще є «перша»; відповідь сайту — за запитаною адресою. → номер статусу."""
        self.add(1, "a", "перша")
        self.add(1, "b", "друга")
        real = self.bot.lookup
        self.bot.lookup = lambda address, *a, **k: dict(real(address, *a, **k), address=address)
        return self.bot.chat(1)["status_msg"]

    def captions(self, message_id, since=0):
        return [p["media"]["caption"] for m, p in self.calls[since:]
                if m == "editMessageMedia" and p["message_id"] == message_id]

    def test_delete_active_shows_next_address_in_status(self):
        status = self.two_addresses()
        n, asked = len(self.calls), len(self.api)
        self.press(1, f"d:{self.pid()}", 8)
        self.assertIn("перша", self.captions(status, n)[-1])
        self.assertIn("Черга", self.captions(status, n)[-1])
        self.assertEqual(self.bot.chat(1)["status_msg"], status)  # той самий, другого немає
        self.assertNotIn("sendPhoto", [m for m, _ in self.calls[n:]])
        self.assertEqual([a[0] for a in self.api[asked:]], ["unsub", "lookup", "sub"])

    def test_delete_active_with_site_down_leaves_no_old_address(self):
        status = self.two_addresses()
        self.lookup_reply = bot.ApiError("Сайт недоступний")
        def subscribe(*a):
            raise bot.ApiError("Сайт недоступний")
        self.bot.subscribe = subscribe
        n = len(self.calls)
        with mock.patch.object(bot, "now_kyiv", lambda: at("15:00")):
            self.assertIn("Видалено", self.press(1, f"d:{self.pid()}", 8))
            shown = [p for m, p in self.calls[n:] if m == "editMessageMedia"]
            self.assertIn("перша", shown[-1]["media"]["caption"])
            self.assertNotIn("друга", shown[-1]["media"]["caption"])
            self.assertEqual(shown[-1]["chart"], bot.render_blank())  # і картинка вже не від старої адреси
            self.assertEqual(self.bot.status_due[1], at("15:02"))
            self.assertTrue(self.bot.chat(1)["resub"])  # підпише щогодинна звірка
            self.lookup_reply = SAMPLE  # сайт ожив
            self.bot.refresh_due(at("15:03"))
        self.assertIn("Черга", self.captions(status, n)[-1])

    def test_delete_answers_before_site(self):
        self.two_addresses()
        del self.bot.background  # справжній потік
        release, real = threading.Event(), self.bot.lookup
        def slow(*a, **k):
            release.wait(5)
            return real(*a, **k)
        self.bot.lookup = slow
        before = set(threading.enumerate())
        self.bot.handle({"callback_query": {"id": "q", "data": f"d:{self.pid()}",
                                            "message": {"chat": {"id": 1}, "message_id": 8}}})
        self.assertIn("answerCallbackQuery", [m for m, _ in self.calls])  # сайт ще не відповів
        self.assertNotIn("sub", [a[0] for a in self.api[-1:]])
        release.set()
        for t in set(threading.enumerate()) - before:
            t.join(5)
        self.assertEqual(self.api[-1], ("sub", 1, "перша", "dtek"))

    def test_delete_last_address_removes_status(self):
        for old in (False, True):  # old — статус старший за 48 год: видалити не можна
            with self.subTest(old=old):
                self.bot.state.clear()
                self.add(1, "a", "перша")
                c = self.bot.chat(1)
                status, menu = c["status_msg"], c["menu_msg"]
                if old:
                    self.tg_error["deleteMessage"] = "Bad Request: message can't be deleted"
                n = len(self.calls)
                self.press(1, f"d:{self.pid()}", 8)
                self.tg_error.clear()
                done = [m for m, p in self.calls[n:] if p.get("message_id") == status]
                self.assertEqual(done, ["deleteMessage"] + ["unpinChatMessage", "editMessageReplyMarkup"] * old)
                self.assertNotIn("status_msg", c)
                self.assertEqual(c["menu_msg"], menu)
                self.add(1, "b", "друга")
                self.assertNotIn(c["status_msg"], (None, status))
                self.assertEqual(self.calls[-1], ("pinChatMessage", {"chat_id": 1, "message_id": c["status_msg"],
                                                                     "disable_notification": True}))

    def test_delete_keeps_address_added_meanwhile(self):
        self.add(1, "a", "перша")
        new = {"address": "нова", "provider": "dtek"}
        def unsubscribe(chat_id):
            self.bot.chat(1)["saved"].insert(0, new)
            self.bot.chat(1)["notify"] = new
        self.bot.unsubscribe = self.bot.subscribe = lambda c, *a: unsubscribe(c)
        self.bot.delete(1, self.bot.chat(1)["saved"][0])
        self.assertEqual((self.bot.chat(1)["saved"], self.bot.chat(1)["notify"]), ([new], new))

    def test_stop_while_subscribing_next_address(self):
        self.two_addresses()
        def subscribe(chat_id, address, provider):
            self.api.append(("sub", chat_id, address, provider))
            self.text(1, "/stop")
        self.bot.subscribe = subscribe
        self.press(1, f"d:{self.pid()}", 8)
        self.assertEqual(self.api[-1], ("unsub", 1))  # підписка не лишилась на сервері

    def test_stop_during_lookup_silences_chat(self):
        def reminder():
            self.bot.cache.clear()
            self.bot.tick(at("09:30"))
        actions = {"refresh": lambda: self.bot.refresh_status(1), "button": lambda: self.bot.on_button(1, self.status, f"r:{self.pid()}"),
                   "select": lambda: self.bot.on_button(1, 7, f"s:{self.pid(i=1)}"), "add": lambda: self.add(1, "c"),
                   "clear": lambda: self.text(1, "/clear"), "reminder": reminder}
        for name, action in actions.items():
            for reply in (SAMPLE, bot.ApiError("Сайт недоступний")):
                with self.subTest(name, ok=reply is SAMPLE):
                    self.bot.state.clear()
                    self.bot.refreshed.clear()
                    self.bot.retry.clear()
                    self.lookup_reply = SAMPLE
                    self.add(1, "a", "перша")
                    self.add(1, "b", "друга")
                    c = self.bot.chat(1)
                    self.status, real = c["status_msg"], self.bot.lookup
                    def lookup(*a, **k):
                        self.bot.lookup = real
                        self.text(1, "/stop")
                        self.stopped_at = len(self.calls)
                        self.lookup_reply = reply
                        return real(*a, **k)
                    self.bot.lookup = lookup
                    with contextlib.redirect_stdout(io.StringIO()):
                        action()
                    self.bot.lookup = real
                    self.assertEqual(self.calls[self.stopped_at:], [])  # після «Бота зупинено» — тиша
                    self.assertFalse(c.get("status_msg") or c.get("menu_msg"))
                    self.assertTrue(c["stopped"])

    def test_two_simultaneous_stops_keep_settings(self):
        self.add(1, "a", "перша")
        self.bot.toggle(1, "on30")
        c = self.bot.chat(1)
        remind, both = dict(c["remind"]), threading.Barrier(2)
        self.bot.unsubscribe = lambda chat_id: both.wait(5)  # обидва /stop пройшли перевірку «ще не зупинено»
        threads = [threading.Thread(target=self.text, args=(1, "/stop")) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(c["stopped"], {"push": True, "remind": remind})
        self.assertEqual([p["text"] for p in self.sent()].count(bot.STOPPED), 1)
        self.text(1, "/start")
        self.assertEqual((c["push"], c["remind"]), (True, remind))

    def test_chat_forgotten_during_stop(self):
        self.add(1, "a", "перша")
        def unsubscribe(chat_id):
            self.bot.state.pop("1", None)
        self.bot.unsubscribe = unsubscribe
        n = len(self.calls)
        self.text(1, "/stop")
        self.assertEqual((self.bot.state, self.calls[n:]), ({}, []))

    def test_stop_waits_for_status_being_written(self):
        self.two_addresses()
        c, tg, threads = self.bot.chat(1), self.bot.tg, []
        def slow(method, **params):
            if method == "editMessageMedia" and not threads:
                threads.append(threading.Thread(target=self.text, args=(1, "/stop")))
                threads[0].start()
                threads[0].join(0.3)
            return tg(method, **params)
        self.bot.tg = slow
        self.lookup_reply = dict(SAMPLE, emergency=True)
        self.bot.refresh_status(1)
        threads[0].join(5)
        self.assertEqual(self.sent()[-1]["text"], bot.STOPPED)
        self.assertEqual(self.calls[-1][0], "sendMessage")  # після «Бота зупинено» — нічого
        self.assertFalse(c.get("status_msg") or c.get("menu_msg"))

    def test_address_changed_during_refresh(self):
        self.two_addresses()
        real = self.bot.lookup
        for reply in (SAMPLE, bot.ApiError("немає вулиці", "address")):
            with self.subTest(ok=reply is SAMPLE):
                first = self.bot.chat(1)["saved"][1]["address"]
                def lookup(*a, **k):
                    self.bot.lookup = real
                    self.bot.on_button(1, 7, f"s:{self.pid(i=1)}")
                    self.seen = len(self.calls)
                    self.due = self.bot.status_due[1]
                    self.lookup_reply = reply
                    return real(*a, **k)
                self.bot.lookup = lookup
                self.bot.refresh_status(1)
                self.lookup_reply = SAMPLE
                self.assertEqual(self.calls[self.seen:], [])
                self.assertIn(first, self.sent()[-1]["text"])
                self.assertLessEqual(self.bot.status_due[1], self.due)  # оновлення нової адреси не відкладено

    def test_address_changed_during_refresh_is_shown_next_pass(self):
        status = self.two_addresses()
        real, now = self.bot.lookup, at("15:00")
        def lookup(*a, **k):
            self.bot.lookup = real
            c = self.bot.chat(1)
            c["notify"] = c["saved"][1]  # новий статус ще не встигли показати
            return real(*a, **k)
        self.bot.lookup = lookup
        with mock.patch.object(bot, "now_kyiv", lambda: now):
            self.bot.refresh_status(1)
            self.bot.refresh_due(now)
        self.assertIn("перша", self.captions(status)[-1])

    def test_chat_forgotten_during_lookup_is_not_recreated(self):
        self.add(1, "a", "перша")
        real = self.bot.lookup
        def lookup(*a, **k):
            with contextlib.redirect_stdout(io.StringIO()):
                self.bot.forget(1)
            return real(*a, **k)
        self.bot.lookup = lookup
        self.bot.refresh_status(1)
        self.assertEqual(self.bot.state, {})

    def test_reminder_sent_once_and_previous_kept(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.bot.cache[1] = (at("08:50"), SAMPLE)
        lookups = len(self.api)
        self.bot.tick(at("09:00"))  # нічого не пора, графік свіжий — без запиту
        self.assertEqual(len(self.api), lookups)
        self.assertFalse([m for m, _ in self.calls if m == "deleteMessage"])
        n = len(self.sent())
        self.bot.tick(at("09:30"))
        self.assertEqual(len(self.api), lookups + 1)  # перед нагадуванням — свіжий графік
        self.assertEqual(len(self.sent()), n + 1)
        self.assertIn("Через 30 хвилин вимкнуть світло (о 10:00)", self.sent()[-1]["text"])
        self.bot.tick(at("09:31"))  # уже надіслане не повторюється
        self.assertEqual(len(self.sent()), n + 1)
        self.bot.tick(at("09:45"))
        self.assertIn("Через 15 хвилин", self.sent()[-1]["text"])
        self.assertFalse([m for m, _ in self.calls if m.startswith("deleteMessage")])  # попереднє лишається в чаті

    def test_server_errors_back_off_and_reminder_still_sent(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.bot.cache.clear()
        self.lookup_reply = bot.ApiError("На сторінці немає DisconSchedule", "site")
        lookups = lambda: len([a for a in self.api if a[0] == "lookup"])
        start, out = lookups(), io.StringIO()
        with contextlib.redirect_stdout(out):
            for minute in range(0, 16):  # 09:14..09:29:30 щокола (30 с); пауза росте 30 с → 1 → 2 → 4 хв
                for sec in (0, 30):
                    self.bot.tick(at("09:14") + timedelta(minutes=minute, seconds=sec))
        tries = lookups() - start
        self.assertLessEqual(tries, 7)  # а не 32
        self.assertLessEqual(out.getvalue().count("\n"), 4)  # перша помилка + зведення раз на 5 хв (а не 32 рядки)
        self.lookup_reply = SAMPLE  # сайт ожив до 09:30 — нагадування за 30 хв встигає (найдовша пауза 4 хв)
        n = len(self.sent())
        with contextlib.redirect_stdout(out):
            for sec in range(0, 300, 30):
                self.bot.tick(at("09:30") + timedelta(seconds=sec))
        self.assertEqual(len(self.sent()), n + 1)
        self.assertIn("Через", self.sent()[-1]["text"])
        self.assertNotIn(1, self.bot.retry)  # вдала відповідь — знову звичайний ритм
        self.assertIn("знову відповідає", out.getvalue())

    def test_reminder_from_last_known_schedule_when_server_down(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.assertEqual(self.bot.chat(1)["last_lookup"]["group"], SAMPLE["group"])  # останній відомий — у файлі
        restarted = bot.Bot(self.bot.tg, self.bot.state_file, lambda *a, **k: (_ for _ in ()).throw(bot.ApiError("down", "site")),
                            lambda *a: None, lambda *a: None)  # перезапуск: кешу в пам'яті немає, сайт не відповідає
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            restarted.tick(at("09:30"))
        self.assertIn("Через 30 хвилин вимкнуть світло (о 10:00)", self.sent()[-1]["text"])
        self.assertIn(1, restarted.retry)  # помилка все одно рахується: пауза між повторами, журнал
        self.assertIn("down", out.getvalue())
        # графік лише на інші дні — за ним не нагадуємо
        n = len(self.sent())
        with contextlib.redirect_stdout(out):
            restarted.tick(at("09:30", 15) + timedelta(days=1))
        self.assertEqual(len(self.sent()), n)
        # активна адреса видалена — збережений графік теж
        self.bot.delete(1, self.bot.chat(1)["saved"][0])
        self.assertNotIn("last_lookup", self.bot.chat(1))

    def fake_server(self, subs, reply_address=None):
        """Підписки сервера: GET читає subs, POST записує (і, як сервер, віддає написання адреси)."""
        def subscribe(chat_id, address, provider):
            self.api.append(("sub", chat_id, address, provider))
            subs[chat_id] = {"subscribed": True, "address": reply_address or address, "provider": provider}
            return dict(SAMPLE, address=reply_address or address, provider=provider)
        def unsubscribe(chat_id):
            self.api.append(("unsub", chat_id))
            subs.pop(chat_id, None)
        self.bot.subscribe, self.bot.unsubscribe = subscribe, unsubscribe
        self.bot.subscription = lambda chat_id: subs.get(chat_id, {"subscribed": False, "address": None, "provider": None})

    def sync(self):
        return self.bot.sync_subscriptions(pause=0, gap=0)

    def test_sync_subscriptions(self):
        for chat in (1, 2, 3, 4):
            self.add(chat, "Дніпро, Калинова, 116")
        self.bot.toggle(3, "push")  # сповіщення вимкнено — не звіряємо
        address = self.bot.chat(1)["notify"]["address"]
        subs = {1: {"subscribed": True, "address": address, "provider": "dtek"},  # усе збігається
                4: {"subscribed": True, "address": "м. Дніпро, вул. Інша, 1", "provider": "dtek"}}  # інша адреса
        self.fake_server(subs)
        self.api.clear()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.sync(), (3, 2, 0))
        self.assertEqual(sorted(a[:2] for a in self.api), [("sub", 2), ("sub", 4)])  # підписки немає; інша адреса
        self.assertIn("перевірено 3, відновлено 2, не вдалося 0", out.getvalue())
        self.assertNotIn("Калинова", out.getvalue())
        self.assertEqual(self.sync(), (3, 0, 0))  # далі — без зайвих POST
        # сервер не відповідає / GET ще не викладено — тихо, нічого не робимо
        def down(chat_id):
            raise bot.ApiError("Not Found", "server")
        self.bot.subscription, out = down, io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertIsNone(self.sync())
        self.assertEqual(out.getvalue(), "")

    def test_sync_adopts_server_spelling(self):
        self.add(1, "Дніпро, Калинова, 116")
        c = self.bot.chat(1)
        c["notify"]["address"] = c["saved"][0]["address"] = "Дніпро, Калинова, 116"  # старий запис: не з відповіді
        server = "м. Дніпро, вул. Калинова, 116"
        subs = {1: {"subscribed": True, "address": server, "provider": "dtek"}}
        self.fake_server(subs, reply_address=server)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.sync(), (1, 1, 0))  # раз — і беремо написання сервера
        self.assertEqual((c["notify"]["address"], c["saved"][0]["address"]), (server, server))
        self.assertEqual(self.sync(), (1, 0, 0))  # а не POST щогодини

    def test_push_turned_off_during_sync_post(self):
        self.add(1, "Дніпро, Калинова, 116")
        subs = {}
        self.fake_server(subs)
        post = self.bot.subscribe
        def slow_post(chat_id, address, provider):  # поки POST ішов — користувач вимкнув сповіщення
            result = post(chat_id, address, provider)
            self.bot.chat(1)["push"] = False
            return result
        self.bot.subscribe = slow_post
        with contextlib.redirect_stdout(io.StringIO()):
            self.sync()
        self.assertEqual(self.api[-1], ("unsub", 1))
        self.assertNotIn(1, subs)  # зайвої підписки на сервері не лишилось

    def test_failed_subscribe_is_retried_by_sync(self):
        subs = {}
        self.fake_server(subs)
        post = self.bot.subscribe
        failing = [1]
        def subscribe(c, a, p):
            if failing:
                raise bot.ApiError("Сайт недоступний", "site")
            return post(c, a, p)
        self.bot.subscribe = subscribe
        self.add(1, "Дніпро, Калинова, 116")
        self.assertIn("Не вдалося увімкнути", self.status_text())
        self.assertTrue(self.bot.chat(1)["resub"])
        subs[1] = {"subscribed": True, "address": "стара", "provider": "dtek"}  # сервер має попередню адресу
        failing.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.sync(), (1, 1, 0))
        self.assertNotIn("resub", self.bot.chat(1))
        self.assertEqual(self.sync(), (1, 0, 0))

    def test_blocked_chat_forgotten_on_status_refresh(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.lookup_reply = dict(SAMPLE, emergency=True)  # інший вміст — статус правиться
        for method in ("editMessageMedia", "editMessageText", "editMessageCaption", "sendPhoto", "sendMessage", "getChat"):
            self.tg_error[method] = "Forbidden: bot was blocked by the user"
        with contextlib.redirect_stdout(io.StringIO()):
            self.bot.refresh_status(1)
        self.assertNotIn("1", self.bot.state)  # забуто — звірка більше не підпише
        self.assertEqual(self.api[-1], ("unsub", 1))

    def test_reminder_retried_after_telegram_error(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.bot.cache[1] = (at("09:29"), SAMPLE)
        self.tg_error["sendMessage"] = "Too Many Requests: retry after 5"
        with contextlib.redirect_stdout(io.StringIO()):
            self.bot.tick(at("09:30"))
        self.assertEqual(self.bot.chat(1)["fired"], [])  # не надіслано — не позначено
        del self.tg_error["sendMessage"]
        self.bot.tick(at("09:30") + timedelta(seconds=30))
        self.assertIn("Через 30 хвилин", self.sent()[-1]["text"])

    def test_reminder_retried_after_telegram_timeout(self):
        for error in (TimeoutError("timed out"), ConnectionResetError("reset"), http.client.IncompleteRead(b"")):
            with self.subTest(type(error).__name__):
                self.bot.state.clear()
                self.add(1, "Дніпро, Калинова, 116")
                self.add(2, "Дніпро, Калинова, 116")
                self.bot.cache.update({1: (at("09:29"), SAMPLE), 2: (at("09:29"), SAMPLE)})
                self.tg_error["sendMessage"] = error
                n = len(self.calls)
                with contextlib.redirect_stdout(io.StringIO()):
                    self.bot.tick(at("09:30"))
                tried = [p["chat_id"] for m, p in self.calls[n:] if m == "sendMessage"]
                self.assertEqual(tried, [1, 2])  # збій у першого не зупинив другого
                self.assertEqual(self.bot.retry, {})  # це не збій сервера графіків — без паузи за адресою
                del self.tg_error["sendMessage"]
                n = len(self.sent())
                self.bot.tick(at("09:30") + timedelta(seconds=30))
                self.assertEqual([p["chat_id"] for p in self.sent()[n:]], [1, 2])

    def test_address_or_rate_error_does_not_mark_site_down(self):
        for kind in ("address", "rate"):
            with self.subTest(kind):
                self.bot.state.clear()
                self.bot.retry.clear()
                self.lookup_reply = SAMPLE
                self.add(1, "Дніпро, Калинова, 116")
                self.add(2, "Дніпро, Калинова, 116")
                self.bot.cache.clear()
                asked = []
                def lookup(address, provider, user, timeout=None):
                    asked.append(user)
                    if user == "tg-1":
                        raise bot.ApiError("помилка", kind)
                    return dict(SAMPLE, emergency=True)  # у місті вже екстрені — нагадувати не можна
                with mock.patch.object(self.bot, "lookup", lookup), contextlib.redirect_stdout(io.StringIO()):
                    n = len(self.sent())
                    self.bot.tick(at("09:30"))
                self.assertEqual(asked, ["tg-1", "tg-2"])
                self.assertNotIn(2, [p["chat_id"] for p in self.sent()[n:]])

    def test_status_retried_soon_and_hung_site_asked_once(self):
        for chat in (1, 2, 3):
            self.add(chat, "Дніпро, Калинова, 116")
        now = at("16:31")
        self.bot.status_due = {1: now - timedelta(seconds=3), 2: now - timedelta(seconds=2), 3: now - timedelta(seconds=1)}
        asked, down = [], {"tg-1", "tg-2", "tg-3"}
        def lookup(address, provider, user, timeout=None):
            asked.append(user)
            if user in down:
                raise bot.ApiError("Сервер графіків недоступний. Спробуйте пізніше")
            return SAMPLE
        self.bot.lookup = lookup
        def run(t):
            asked.clear()
            with mock.patch.object(bot, "now_kyiv", lambda: t + timedelta(seconds=20)):  # запит тривав 20 с
                self.bot.refresh_due(t)
            return list(asked)
        self.assertEqual(run(now), ["tg-1"])  # сайт завис — чекаємо один раз, а не за кожен чат
        self.assertEqual(run(now + timedelta(seconds=30)), [])
        down = {"tg-1"}  # погана лише адреса чату 1 — вона не блокує решту
        self.assertEqual(run(now + timedelta(minutes=2, seconds=30)), ["tg-2", "tg-3", "tg-1"])
        down = set()
        self.assertEqual(run(now + timedelta(minutes=5)), ["tg-1"])  # сайт ожив — статус оновлено
        self.assertGreater(self.bot.status_due[1], now + timedelta(hours=1))

    def test_status_retried_after_failed_push_refresh(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.bot.status_due[1] = at("19:00")
        with mock.patch.object(bot, "now_kyiv", lambda: at("16:40")):
            self.lookup_reply = bot.ApiError("недоступний")
            self.bot.refresh_status(1)  # хук після push
            self.assertLessEqual(self.bot.status_due[1], at("16:42"))
            self.lookup_reply = bot.ApiError("зачекайте", "rate", 300)
            self.bot.refresh_status(1)
            self.assertEqual(self.bot.status_due[1], at("16:45"))  # ліміт — не раніше Retry-After
            self.lookup_reply = bot.ApiError("немає вулиці", "address")
            self.bot.refresh_status(1)
            self.assertEqual(self.bot.status_due[1], at("17:10"))

    def test_status_network_error_does_not_stop_other_chats(self):
        for chat in (1, 2, 3):
            self.add(chat, "Дніпро, Калинова, 116")
        self.lookup_reply = dict(SAMPLE, emergency=True)  # інший вміст — статус правиться
        now, tg, edited = at("16:31"), self.bot.tg, []
        self.bot.status_due = {c: now - timedelta(seconds=4 - c) for c in (1, 2, 3)}
        def flaky(method, **params):
            if method == "editMessageMedia":
                if params["chat_id"] == 1:
                    raise TimeoutError("timed out")
                edited.append(params["chat_id"])
            return tg(method, **params)
        self.bot.tg = flaky
        n = len(self.calls)
        with mock.patch.object(bot, "now_kyiv", lambda: now), contextlib.redirect_stdout(io.StringIO()):
            self.bot.refresh_due(now)
        self.assertEqual(edited, [2, 3])
        self.assertEqual(self.bot.status_due[1], now + timedelta(minutes=2))
        self.assertNotIn("sendPhoto", [m for m, _ in self.calls[n:]])  # тайм-аут — не «видалено»: другого статусу немає

    def sweep_against(self, sent, now, fail_batch=None, stuck=()):
        """Очистка чату 1 проти Telegram з правилами його сервера: пачка — все або нічого, відсутні пропускає,
        старше 48 год не видаляється. sent: {номер: час}. → (що лишилось у чаті, журнал)"""
        self.bot.state.clear()
        self.bot.chat(1)["seen"] = [[i, t] for i, t in sorted(sent.items())]
        left, batches = dict(sent), []
        blocked = lambda i: i in left and (i in stuck or left[i] <= now - 48 * 3600)

        def tg(method, chat_id, message_ids=None, message_id=None):
            if method == "deleteMessages":
                batches.append(message_ids)
                if len(batches) == 1 and fail_batch == "silent":  # не зміг прочитати повідомлення — «успіх» без видалення
                    return True
                if any(map(blocked, message_ids)):
                    raise bot.TgError("Bad Request: message can't be deleted for everyone", 400)
                for i in message_ids:
                    left.pop(i, None)
                return True
            if message_id not in left:
                raise bot.TgError("Bad Request: message to delete not found", 400)
            if blocked(message_id):
                raise bot.TgError("Bad Request: message can't be deleted for everyone", 400)
            del left[message_id]
        log = io.StringIO()
        with mock.patch.object(self.bot, "tg", tg), contextlib.redirect_stdout(log):
            self.bot.sweep(now)
        return sorted(left), log.getvalue()

    def test_sweep_goes_on_past_undeletable_message(self):
        now = 2_000_000_000
        sent = {i: now - 45 * 3600 + i for i in (1000, 1001, 1100, 1190, 1200)}  # діапазон понад 100 номерів
        left, log = self.sweep_against(sent, now, stuck={1190})  # невидаленне — в першій пачці
        self.assertEqual(left, [1190])
        self.assertIn("чатів 1, перевірено повідомлень 5, видалено 4, не видалено 1 (", log)
        self.assertEqual(len(log.splitlines()), 1)

    def test_sweep_checks_what_batch_silently_skipped(self):
        now = 2_000_000_000
        left, log = self.sweep_against({i: now - 45 * 3600 + i for i in (10, 11, 20)}, now, fail_batch="silent")
        self.assertEqual(left, [])
        self.assertIn("видалено 3, не видалено 0", log)

    def test_dead_chat_stops_after_first_batch(self):
        n = len(self.calls)
        self.tg_error["deleteMessages"] = self.tg_error["deleteMessage"] = "Bad Request: chat not found"
        self.bot.delete_ids(1, list(range(1000, 0, -1)))
        self.assertEqual(len(self.calls) - n, 101)

    def test_second_pass_an_hour_later_covers_same_messages(self):
        day, now = 24 * 3600, 2_000_000_000
        self.bot.chat(1)["seen"] = [[10, now - 2 * day + 7200], [20, now]]
        for _ in range(2):
            n = len(self.calls)
            with contextlib.redirect_stdout(io.StringIO()):
                self.bot.sweep(now)
            self.assertEqual([p["message_id"] for m, p in self.calls[n:] if m == "deleteMessage"], [10])

    def test_sweep_error_does_not_stop_other_chats_and_is_retried(self):
        day, now = 24 * 3600, 2_000_000_000
        for error in (TimeoutError("timed out"), "429"):
            with self.subTest(str(error)):
                self.bot.state.clear()
                for chat in (1, 2, 3):
                    self.bot.chat(chat).update(seen=[[10, now - 2 * day + 7200], [20, now]])
                if error == "429":
                    error = bot.TgError("Too Many Requests: retry after 5", 429)
                tg = self.bot.tg
                def flaky(method, **params):
                    if params["chat_id"] == 1:
                        raise error
                    return tg(method, **params)
                n = len(self.calls)
                finished = set()
                batches = lambda: [p for m, p in self.calls[n:] if m == "deleteMessages"]
                with mock.patch.object(self.bot, "tg", flaky), contextlib.redirect_stdout(io.StringIO()):
                    self.assertFalse(self.bot.sweep(now, finished))
                self.assertEqual([p["chat_id"] for p in batches()], [2, 3])
                c = self.bot.chat(1)
                self.assertEqual((c.get("swept", 0), len(c["seen"])), (0, 2))  # не видалено — не позначено
                n = len(self.calls)
                self.assertTrue(self.bot.sweep(now, finished))  # решту чатів цього проходу не повторює
                self.assertEqual([(p["chat_id"], p["message_ids"][0]) for p in batches()], [(1, 9)])

    def test_failed_sweep_repeats_same_night(self):
        results = [False, True, True]
        self.bot.sweep = lambda now_ts, finished: results.pop(0)
        self.bot.sweep_due(at("03:59"))
        self.assertEqual(len(results), 3)
        self.bot.sweep_due(at("04:00"))
        self.bot.sweep_due(at("04:05"))  # пауза SWEEP_RETRY
        self.assertEqual(len(results), 2)
        self.bot.sweep_due(at("04:10"))
        self.bot.sweep_due(at("04:30"))  # уже вдалося — до другого проходу
        self.assertEqual(len(results), 1)
        self.bot.sweep_due(at("05:00"))
        self.bot.sweep_due(at("05:30"))
        self.bot.sweep_due(at("23:00"))  # до завтра
        self.assertEqual(results, [])

    def test_slow_site_waits_once_per_pass(self):
        for chat in (1, 2, 3):
            self.add(chat, "Дніпро, Калинова, 116")
        self.bot.cache.clear()
        timeouts = []
        def hanging(address, provider, user, timeout=None):
            timeouts.append(timeout)
            raise bot.ApiError("Сервер графіків недоступний. Спробуйте пізніше")
        self.bot.lookup = hanging
        n = len(self.sent())
        with contextlib.redirect_stdout(io.StringIO()):
            self.bot.tick(at("09:30"))
        self.assertEqual(timeouts, [bot.BG_TIMEOUT])  # один запит із коротким тайм-аутом, решта — без очікування
        self.assertEqual(len(self.sent()), n + 3)  # усім трьом — за збереженим графіком

    def test_no_reminder_when_fresh_schedule_says_emergency(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.bot.cache[1] = (at("09:00"), SAMPLE)  # старий графік: о 10:00 вимкнення
        self.lookup_reply = dict(SAMPLE, emergency=True)
        n = len(self.sent())
        self.bot.tick(at("09:45"))
        self.assertEqual(len(self.sent()), n)

    def test_reminders_off_no_lookup(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.text(1, "/stop")
        n = len(self.api)
        self.bot.tick(at("09:45"))
        self.assertEqual(len(self.api), n)

    def test_button_answered_even_on_crash(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.bot.lookup = None  # будь-яка несподівана помилка
        with self.assertRaises(TypeError):
            self.bot.handle({"callback_query": {"id": "q", "data": f"r:{self.pid()}",
                                                "message": {"chat": {"id": 1}, "message_id": 1}}})
        self.assertEqual(self.calls[-1][0], "answerCallbackQuery")

    def test_commands_and_long_text(self):
        self.text(1, "/start")
        self.assertEqual([p.get("reply_markup") for p in self.sent()], [None, bot.KEYBOARD])  # довідка, «Меню»
        first = self.bot.chat(1)["menu_msg"]
        self.text(1, "/start")  # нове меню (старе могли видалити — кнопки повертаються), старе видаляється
        self.assertNotEqual(self.bot.chat(1)["menu_msg"], first)
        self.assertIn(("deleteMessage", {"chat_id": 1, "message_id": first}), self.calls)
        self.text(1, "/nope")
        self.assertIn("Невідома команда", self.sent()[-1]["text"])
        self.text(1, bot.ADD_ADDRESS)
        self.text(1, "x" * 201)
        self.assertIn("задовга", self.sent()[-1]["text"])
        self.text(2, "/addresses")
        self.assertIn("немає", self.sent()[-1]["text"])
        self.assertFalse([a for a in self.api if a[0] == "lookup"])

    def test_select_from_list_makes_active(self):
        self.add(1, "a", "перша")
        self.add(1, "b", "друга")
        self.text(1, bot.MY_ADDRESSES)
        rows = self.sent()[-1]["reply_markup"]["inline_keyboard"]
        self.assertTrue(rows[0][0]["text"].startswith("🔔 друга"))
        self.lookup_reply = dict(SAMPLE, address="перша")
        self.press(1, rows[1][0]["callback_data"])
        c = self.bot.chat(1)
        self.assertEqual(c["notify"]["address"], "перша")
        self.assertEqual([p["address"] for p in c["saved"]], ["перша", "друга"])
        self.assertEqual(self.api[-1], ("sub", 1, "перша", "dtek"))
        self.assertIn("Тепер це активна адреса", self.status_text())
        n = len(self.api)
        self.press(1, rows[1][0]["callback_data"])  # уже активна — без повторної підписки
        self.assertEqual(self.api[-1][0], "lookup")
        self.assertEqual(len(self.api), n + 1)
        self.assertNotIn("Тепер це активна", self.status_text())
        self.press(1, "t:push")  # сповіщення від сервера вимкнено — вибір адреси не підписує
        self.press(1, rows[0][0]["callback_data"])
        self.assertEqual(self.bot.chat(1)["notify"]["address"], "друга")
        self.assertNotEqual(self.api[-1][0], "sub")

    def clear(self, chat, last_id):
        self.bot.handle({"message": {"chat": {"id": chat}, "text": "/clear", "message_id": last_id}})

    def deleted(self, chat):
        out = []
        for m, p in self.calls:
            if p.get("chat_id") == chat and m == "deleteMessages":
                out += p["message_ids"]
            elif p.get("chat_id") == chat and m == "deleteMessage":
                out.append(p["message_id"])
        return out

    def test_refresh_status_edits_pinned(self):
        self.add(1, "Дніпро, Калинова, 116")
        status = self.bot.chat(1)["status_msg"]
        self.lookup_reply = dict(SAMPLE, emergency=True)
        self.bot.refresh_status(1)
        method, params = next((m, p) for m, p in reversed(self.calls) if m.startswith("edit"))
        self.assertEqual((method, params["message_id"]), ("editMessageMedia", status))
        self.assertIn("Екстрені відключення", params["media"]["caption"])
        self.tg_error["editMessageMedia"] = "Bad Request: message is not modified"
        self.bot.refresh_status(1)  # без винятків
        n = len(self.calls)
        self.bot.refresh_status(99)  # невідомий чат — нічого, і стан не росте
        self.assertEqual(len(self.calls), n)
        self.assertNotIn("99", self.bot.state)

    def test_hook(self):
        refreshed = []

        class FakeBot:
            def refresh_status(self, chat_id):
                refreshed.append(chat_id)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), bot.make_hook(FakeBot()))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{srv.server_port}"

            def post(path, body):
                req = urllib.request.Request(url + path, data=body, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return r.status
                except urllib.error.HTTPError as e:
                    with e:
                        return e.code
            self.assertEqual(post("/api/changed", b'{"chat_id": -123}'), 200)
            self.assertEqual(post("/api/changed", b'{"chat_id": "x"}'), 400)
            self.assertEqual(post("/api/changed", b'nope'), 400)
            self.assertEqual(post("/other", b'{"chat_id": 1}'), 404)
            for _ in range(50):
                if refreshed:
                    break
                time.sleep(0.02)
            self.assertEqual(refreshed, [-123])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_status_without_picture(self):
        self.bot.chart = lambda r: None  # немає Pillow чи графіка
        self.add(1, "Дніпро, Калинова, 116")
        self.assertEqual([m for m, _ in self.calls if m in ("sendPhoto", "sendMessage")][-1], "sendMessage")
        self.bot.chart = bot.render_chart
        self.bot.state["1"]["notify"]["address"] = "x"
        long = dict(SAMPLE, address_notice="я" * 1100)  # підпис понад 1024 — лише текст
        text, png = self.bot.status_content(long)
        self.assertIsNone(png)
        text, png = self.bot.status_content(SAMPLE)
        self.assertTrue(png.startswith(b"\x89PNG"))

    def test_blocked_bot_forgets_chat(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.add(2, "Дніпро, Калинова, 116")
        self.bot.handle({"my_chat_member": {"chat": {"id": 1}, "new_chat_member": {"status": "kicked"}}})
        self.assertNotIn("1", self.bot.state)
        self.assertEqual(self.api[-1], ("unsub", 1))
        self.assertNotIn("1", json.loads(self.bot.state_file.read_text(encoding="utf-8")))
        self.bot.handle({"my_chat_member": {"chat": {"id": 2}, "new_chat_member": {"status": "member"}}})
        self.assertIn("2", self.bot.state)  # розблокував / запустив — нічого не чіпаємо
        # подія загубилась: Telegram відмовив у нагадуванні — теж відв'язуємо
        self.bot.cache[2] = (at("09:44"), SAMPLE)
        self.tg_error["sendMessage"] = "Forbidden: bot was blocked by the user"
        self.bot.tick(at("09:45"))
        self.assertNotIn("2", self.bot.state)
        self.assertEqual(self.api[-1], ("unsub", 2))
        # інші помилки Telegram — не відв'язують
        del self.tg_error["sendMessage"]
        self.add(3, "Дніпро, Калинова, 116")
        self.bot.cache[3] = (at("09:44"), SAMPLE)
        self.tg_error["sendMessage"] = "Too Many Requests: retry after 5"
        self.bot.tick(at("09:45"))
        self.assertIn("3", self.bot.state)

    def test_old_state_is_compatible(self):
        place = {"address": "м. Дніпро, вул. Калинова, 116", "provider": "dtek"}
        self.bot.state_file.write_text(json.dumps({"1": {"provider": "dtek", "saved": [place], "notify": place}}),
                                       encoding="utf-8")
        c = bot.Bot(lambda *a, **k: None, self.bot.state_file).chat(1)
        self.assertTrue(c["push"])
        self.assertTrue(c["remind"]["off15"])
        # після /stop старої версії: notify None, адреси є → активна перша, push вимкнено
        self.bot.state_file.write_text(json.dumps({"1": {"provider": "dtek", "saved": [place], "notify": None}}),
                                       encoding="utf-8")
        c = bot.Bot(lambda *a, **k: None, self.bot.state_file).chat(1)
        self.assertEqual((c["notify"], c["push"]), (place, False))

    def pins(self, chat):
        return [p["message_id"] for m, p in self.calls if m == "pinChatMessage" and p["chat_id"] == chat]

    def test_old_keyboard_replaced_once_with_menu(self):
        self.text(1, bot.MY_ADDRESSES)
        menu = self.sent()[0]
        self.assertEqual((menu["text"], menu["reply_markup"]), (bot.MENU_TEXT, bot.KEYBOARD))
        self.assertEqual(self.pins(1), [])  # меню не закріплюється
        n = len(self.sent())
        self.text(1, bot.MY_ADDRESSES)
        self.assertEqual(len(self.sent()), n + 1)  # удруге — без нового «Меню»

    def test_select_moves_active_up_and_posts_schedule(self):
        """Видалене з телефона повідомлення для бота «на місці» (правки вдаються) — тож графік завжди новий."""
        old = self.two_addresses()
        c = self.bot.chat(1)
        self.text(1, bot.MY_ADDRESSES)
        list_id, second = self.msg_id, self.sent()[-1]["reply_markup"]["inline_keyboard"][1][0]
        n = len(self.calls)
        self.lookup_reply = dict(SAMPLE, address="перша")
        self.press(1, second["callback_data"], list_id)
        new = self.calls[n:]
        rows = [p["reply_markup"]["inline_keyboard"] for m, p in new
                if m == "editMessageText" and p["message_id"] == list_id][-1]
        self.assertEqual(rows[0][0]["text"], "🔔 " + second["text"])  # обрана — перша і з 🔔
        self.assertFalse(rows[1][0]["text"].startswith("🔔"))
        self.assertEqual(rows[-1][0]["text"], "❌ Скасувати")
        self.assertIn("перша", [p for m, p in new if m == "sendPhoto"][-1]["caption"])
        self.assertNotEqual(c["status_msg"], old)
        self.assertIn(("deleteMessage", {"chat_id": 1, "message_id": old}), new)
        self.assertEqual(self.pins(1)[-1], c["status_msg"])
        # статус старший за 48 год, видалити не можна: правиться на місці, зайвого не лишається
        old = c["status_msg"]
        self.tg_error["deleteMessage"] = "Bad Request: message can't be deleted for everyone"
        n = len(self.calls)
        self.assertIn("ще раз", self.press(1, f"s:{self.pid(i=1)}", list_id))
        self.assertNotIn("sendPhoto", [m for m, _ in self.calls[n:]])
        self.assertIn("друга", self.captions(old)[-1])
        self.assertEqual((c["status_msg"], self.pins(1)[-1]), (old, old))
        # обрали вже активну — графіка не видно (видалили з телефона): новий, старий — без графіка й кнопки
        self.assertIsNone(self.press(1, f"s:{self.pid()}", list_id))
        self.assertNotEqual(c["status_msg"], old)
        self.assertIn("друга", self.sent()[-1]["text"])
        stub = [p for m, p in self.calls if m == "editMessageMedia" and p["message_id"] == old][-1]
        self.assertEqual((stub["media"]["caption"], stub["reply_markup"]), (bot.OLD_STATUS, {"inline_keyboard": []}))

    def failing(self, method, error, times=1):
        """Обгортка tg: перші times викликів method — помилка."""
        real, left = self.bot.tg, [times]

        def tg(m, **params):
            if m == method and left[0]:
                left[0] -= 1
                raise error
            return real(m, **params)
        return mock.patch.object(self.bot, "tg", tg)

    def test_select_failed_status_is_retried_at_once(self):
        self.two_addresses()
        with self.failing("sendPhoto", TimeoutError("timed out")), self.assertRaises(TimeoutError):
            self.press(1, f"s:{self.pid(i=1)}")
        self.bot.refresh_due(bot.now_kyiv() + timedelta(seconds=1))
        self.assertIn("перша", self.status_text())  # закріплений — уже про нову адресу

    def test_select_shows_schedule_when_list_edit_fails(self):
        self.two_addresses()
        with self.failing("editMessageText", TimeoutError("timed out")):
            self.press(1, f"s:{self.pid(i=1)}")
        self.assertIn("перша", self.sent()[-1]["text"])

    def test_parallel_selects_leave_list_with_real_active(self):
        self.two_addresses()
        self.add(1, "c", "третя")
        c, real, threads = self.bot.chat(1), self.bot.tg, []
        a, b = self.pid(i=1), self.pid(i=2)

        def tg(method, **params):
            if method == "editMessageText" and not threads:  # поки список малюється для «а», обирають «б»
                threads.append(threading.Thread(target=self.bot.on_button, args=(1, 7, f"s:{b}")))
                threads[0].start()
                threads[0].join(0.3)
            return real(method, **params)
        self.bot.tg = tg
        self.bot.on_button(1, 7, f"s:{a}")
        threads[0].join(5)
        rows = [p["reply_markup"]["inline_keyboard"] for m, p in self.calls
                if m == "editMessageText" and p["message_id"] == 7][-1]
        self.assertEqual(rows[0][0]["callback_data"], f"s:{b}")
        self.assertIn(c["notify"]["address"], rows[0][0]["text"])

    def test_old_status_removed_when_pin_fails(self):
        old = self.two_addresses()
        with self.failing("pinChatMessage", TimeoutError("timed out")), self.assertRaises(TimeoutError):
            self.press(1, f"s:{self.pid(i=1)}")
        self.assertIn(("deleteMessage", {"chat_id": 1, "message_id": old}), self.calls)

    @mock.patch.object(bot, "REFRESH_COOLDOWN", 0)
    def test_refresh_of_replaced_status_does_nothing(self):
        old = self.two_addresses()
        real = self.bot.lookup

        def lookup(*a, **k):
            self.bot.lookup = real
            self.bot.on_button(1, 7, f"s:{self.pid(i=1)}")
            self.seen = len(self.calls)
            return real(*a, **k)
        self.bot.lookup = lookup
        self.assertEqual(self.bot.on_button(1, old, f"r:{self.pid()}"), "Адресу вже змінено")
        self.assertEqual(self.calls[self.seen:], [])

    def test_select_site_error_keeps_active(self):
        self.two_addresses()
        active = self.bot.chat(1)["notify"]
        self.lookup_reply = bot.ApiError("Сайт ДТЕК недоступний", "site")
        n = len(self.calls)
        self.assertEqual(self.press(1, f"s:{self.pid(i=1)}"), "⚠️ Сайт ДТЕК недоступний")  # плашка
        self.assertEqual(self.bot.chat(1)["notify"], active)
        self.assertEqual([m for m, _ in self.calls[n:]], ["sendChatAction", "answerCallbackQuery"])  # у чаті — нічого

    # --- сайт чи сервер не відповідає
    @mock.patch.object(bot, "SLOW_AFTER", 0.05)
    def test_button_is_answered_before_slow_site_replies(self):
        self.two_addresses()
        real, n = self.bot.lookup, len(self.calls)
        answers = lambda: [p.get("text") for m, p in self.calls[n:] if m == "answerCallbackQuery"]

        def lookup(*a, **k):
            for _ in range(100):
                if answers():
                    break
                bot.time.sleep(0.02)
            self.early = answers()
            return real(*a, **k)
        self.bot.lookup = lookup
        self.bot.handle({"callback_query": {"id": "q", "data": f"s:{self.pid(i=1)}",
                                            "message": {"chat": {"id": 1}, "message_id": 7}}})
        self.assertEqual(self.early, [bot.SLOW])
        self.assertEqual(answers(), [bot.SLOW])  # відповідь на кнопку — одна
        self.assertIn("перша", self.sent()[-1]["text"])  # а дію доведено до кінця
        self.assertLessEqual(len(bot.SLOW), 200)

    def test_add_without_site_shows_vanishing_notice(self):
        later = []
        self.bot.later = lambda seconds, target, *args: later.append((seconds, target, args)) or mock.Mock()
        self.lookup_reply = bot.ApiError("Сайт ДТЕК тимчасово не відповідає", "site")
        self.add(1, "Дніпро, Калинова, 116")
        self.assertEqual(self.sent()[-1]["text"], "⚠️ Сайт ДТЕК тимчасово не відповідає")
        self.assertTrue(self.sent()[-1]["disable_notification"])
        self.assertTrue(self.bot.chat(1)["awaiting"])  # можна одразу надіслати ще раз
        notice = self.msg_id
        seconds, target, args = later[-1]
        self.assertEqual(seconds, bot.NOTICE_FOR)
        target(*args)
        self.assertEqual(self.calls[-1], ("deleteMessage", {"chat_id": 1, "message_id": notice}))

    def test_push_can_be_enabled_without_site(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.press(1, "t:push")
        c = self.bot.chat(1)
        self.assertFalse(c["push"])
        self.bot.subscribe = mock.Mock(side_effect=bot.ApiError("Сайт не відповідає", "site"))
        self.assertIn("Збережено. Сайт", self.press(1, "t:push"))
        self.assertEqual((c["push"], c["resub"]), (True, True))  # підпише щогодинна звірка

    def test_known_reminder_is_sent_during_retry_pause(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.lookup_reply = bot.ApiError("down", "site")
        self.bot.retry[1] = (at("09:34"), 3)  # пауза 4 хв після помилок
        asked = len(self.api)
        self.bot.tick(at("09:30"))
        self.assertIn("Через 30 хвилин вимкнуть світло", self.sent()[-1]["text"])
        self.assertEqual((len(self.api), self.bot.retry[1]), (asked, (at("09:34"), 3)))  # сервер не питали, пауза триває

    def test_status_comes_itself_after_start_without_site(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.text(1, "/stop")
        self.lookup_reply = bot.ApiError("Сайт не відповідає", "site")
        self.text(1, "/start")
        c = self.bot.chat(1)
        self.assertFalse(c.get("status_msg"))
        self.lookup_reply = SAMPLE
        self.bot.refresh_due(bot.now_kyiv() + timedelta(seconds=1))
        self.assertTrue(c["status_msg"])
        self.assertEqual(self.pins(1)[-1], c["status_msg"])

    def test_new_address_posts_new_status(self):
        self.add(1, "a", "перша")
        c = self.bot.chat(1)
        first = c["status_msg"]
        self.assertEqual(self.pins(1), [first])  # закріплено лише статус
        n = len([m for m, _ in self.calls if m in ("sendMessage", "sendPhoto")])
        self.add(1, "b", "друга")
        self.assertNotEqual(c["status_msg"], first)
        self.assertIn(("deleteMessage", {"chat_id": 1, "message_id": first}), self.calls)
        self.assertIn("друга", self.status_text())
        sends = [m for m, _ in self.calls if m in ("sendMessage", "sendPhoto")]
        self.assertEqual(len(sends), n + 2)  # підказка «➕» і новий статус
        self.assertEqual(self.pins(1)[-1], c["status_msg"])

    def test_refresh_repins_unpinned_and_recreates_deleted(self):
        self.add(1, "Дніпро, Калинова, 116")
        c = self.bot.chat(1)
        status = c["status_msg"]
        self.lookup_reply = dict(SAMPLE, emergency=True)
        self.bot.refresh_status(1)  # getChat не бачить закріпленого статусу — закріплюємо знову
        self.assertEqual(self.calls[-1][0], "pinChatMessage")
        self.assertEqual(self.calls[-1][1]["message_id"], status)
        for method in ("editMessageMedia", "editMessageText", "editMessageCaption"):
            self.tg_error[method] = "Bad Request: message to edit not found"
        self.lookup_reply = SAMPLE
        self.bot.refresh_status(1)  # видалений — новий, без звуку
        self.assertNotEqual(c["status_msg"], status)
        photo = [p for m, p in self.calls if m == "sendPhoto"][-1]
        self.assertTrue(photo["disable_notification"])

    def status_text(self):
        """Останній вміст статусу: надісланий (фото/текст) чи виправлений на місці."""
        for m, p in reversed(self.calls):
            if m == "editMessageMedia":
                return p["media"]["caption"]
            if m in ("sendPhoto", "editMessageCaption"):
                return p["caption"]
            if m == "editMessageText" or (m == "sendMessage" and "Черга" in p.get("text", "")):
                return p["text"]

    def test_clear_keeps_menu_and_posts_new_status(self):
        self.add(1, "Дніпро, Калинова, 116")
        c = self.bot.chat(1)
        menu, status = c["menu_msg"], c["status_msg"]
        self.msg_id = 300
        before = len(self.calls)
        self.bot.handle({"message": {"chat": {"id": 1}, "text": bot.CLEAN, "message_id": 250}})
        methods = [m for m, _ in self.calls[before:]]
        self.assertNotIn("sendMessage", methods)
        self.assertEqual(methods.count("sendPhoto"), 1)  # видалений з телефона бот не бачить — статус завжди новий
        self.assertNotIn("unpinAllChatMessages", methods)
        pins = [p["message_id"] for m, p in self.calls[before:] if m == "pinChatMessage"]
        self.assertEqual((pins, c["menu_msg"], c["status_msg"]), ([301], menu, 301))
        gone = self.deleted(1)
        self.assertFalse({menu, 301} & set(gone))
        self.assertLessEqual({250, status}, set(gone))  # натиснута кнопка й старий статус
        self.assertEqual(max(gone), 304)  # +службові «закріплено»

    def test_clear_and_add_edit_status_older_than_48h(self):
        status = self.two_addresses()
        self.tg_error["deleteMessage"] = "Bad Request: message can't be deleted for everyone"
        n = len(self.calls)
        self.clear(1, 250)
        self.add(1, "c")
        self.assertNotIn("sendPhoto", [m for m, _ in self.calls[n:]])
        self.assertEqual(self.bot.chat(1)["status_msg"], status)
        self.assertNotIn(status, [i for m, p in self.calls if m == "deleteMessages" for i in p["message_ids"]])
        self.assertFalse([p for p in self.captions(status) if p == bot.OLD_STATUS])

    def test_clear_does_not_delete_status_of_parallel_select(self):
        self.two_addresses()
        c, real, threads = self.bot.chat(1), self.bot.tg, []

        def tg(method, **params):
            if method == "deleteMessages" and not threads:  # «🧹» уже видаляє, а користувач обирає адресу
                threads.append(threading.Thread(target=self.bot.on_button, args=(1, 7, f"s:{self.pid(i=1)}")))
                threads[0].start()
                threads[0].join(0.3)
            return real(method, **params)
        self.bot.tg = tg
        self.clear(1, 100)
        threads[0].join(5)
        self.assertIn("перша", self.status_text())
        shown = [i for i, (m, p) in enumerate(self.calls) if m == "pinChatMessage" and p["message_id"] == c["status_msg"]][-1]
        self.calls = self.calls[shown:]  # до появи статусу його номер у пачці нешкідливий
        self.assertNotIn(c["status_msg"], self.deleted(1))

    def test_clear_recreates_deleted_status(self):
        self.add(1, "Дніпро, Калинова, 116")
        c = self.bot.chat(1)
        menu, old_status = c["menu_msg"], c["status_msg"]
        self.tg_error["pinChatMessage"] = "Bad Request: message to pin not found"  # статус видалено
        before = len(self.calls)
        self.bot.handle({"message": {"chat": {"id": 1}, "text": bot.CLEAN, "message_id": 250}})
        del self.tg_error["pinChatMessage"]
        sent = [m for m, p in self.calls[before:] if m in ("sendMessage", "sendPhoto")]
        self.assertEqual(sent, ["sendPhoto"])  # лише новий статус; меню на місці
        self.assertEqual(c["menu_msg"], menu)
        self.assertNotEqual(c["status_msg"], old_status)

    def test_new_keyboard_sends_new_menu_keeps_status(self):
        self.add(1, "Дніпро, Калинова, 116")
        c = self.bot.chat(1)
        menu, status = c["menu_msg"], c["status_msg"]
        c["keyboard"] = bot.KEYBOARD_VERSION - 1  # бот оновився — інші кнопки
        before = len(self.calls)
        self.text(1, "привіт")
        sent = [p for m, p in self.calls[before:] if m in ("sendMessage", "sendPhoto")]
        self.assertEqual(sent[0]["reply_markup"], bot.KEYBOARD)
        self.assertEqual(c["status_msg"], status)  # статус не чіпаємо
        self.assertIn(("deleteMessage", {"chat_id": 1, "message_id": menu}), self.calls)

    def test_close_button_under_menus(self):
        self.add(1, "Дніпро, Калинова, 116")
        for screen in (bot.MY_ADDRESSES, bot.SETTINGS, bot.DELETE_ADDRESS):
            self.text(1, screen)
            self.assertEqual(self.sent()[-1]["reply_markup"]["inline_keyboard"][-1][0]["callback_data"], "x:close")
        self.text(1, bot.ADD_ADDRESS)
        self.assertIsNone(self.press(1, "x:close", 160))  # ❌ під меню — без підказки, введення адреси не скасовує
        self.assertIn(("deleteMessage", {"chat_id": 1, "message_id": 160}), self.calls)
        self.assertTrue(self.bot.chat(1)["awaiting"])

    # --- «❌» видаляє і повідомлення користувача, що відкрило екран
    def say(self, message_id, text):
        """Повідомлення користувача з номером → (номер, клавіатура) відповіді бота."""
        self.msg_id = message_id
        self.bot.handle({"message": {"chat": {"id": 1}, "text": text, "message_id": message_id}})
        return self.msg_id, self.sent()[-1].get("reply_markup")

    def tap(self, message_id, markup, data=None):
        """Натиснути кнопку (без data — «❌») → (видалені повідомлення, клавіатура після перемальовування)."""
        data = data or markup["inline_keyboard"][-1][0]["callback_data"]
        n = len(self.calls)
        self.bot.handle({"callback_query": {"id": "q", "data": data, "message": {
            "chat": {"id": 1}, "message_id": message_id, "reply_markup": markup}}})
        self.assertEqual(self.calls[-1][0], "answerCallbackQuery")
        gone = []
        for method, params in self.calls[n:]:
            if method.startswith("deleteMessage"):
                self.assertEqual(params["chat_id"], 1)
                gone += params.get("message_ids") or [params["message_id"]]
            elif method == "editMessageText":
                markup = params["reply_markup"]
        return sorted(gone), markup

    def test_cancel_deletes_opening_message(self):
        self.add(1, "Дніпро, Калинова, 116")
        for i, opener in enumerate((bot.MY_ADDRESSES, bot.SETTINGS, bot.DELETE_ADDRESS, bot.ADD_ADDRESS,
                                    "/addresses", "/settings", "/delete", "/add")):
            user = 1000 + i * 100
            screen, markup = self.say(user, opener)
            self.say(user + 50, bot.SETTINGS)  # між відкриттям і «❌» — інший екран
            self.assertEqual(self.tap(screen, markup)[0], [user, screen], opener)

    def test_cancel_after_redraw_and_restart(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.add(1, "Дніпро, Пчілки, 5", "м. Дніпро, вул. Пчілки, 5")
        for user, opener, data in ((1000, bot.SETTINGS, "t:off15"), (1100, bot.DELETE_ADDRESS, f"d:{self.pid(i=1)}"),
                                   (1200, bot.ADD_ADDRESS, "p:cek")):
            screen, markup = self.say(user, opener)
            _, markup = self.tap(screen, markup, data)
            old = self.bot
            self.bot = bot.Bot(old.tg, old.state_file, old.lookup, old.subscribe, old.unsubscribe)
            self.assertEqual(self.tap(screen, markup)[0], [user, screen], opener)

    def test_cancel_deletes_whole_address_input(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.lookup_reply = bot.ApiError("Вулицю не знайдено", "address")
        for button in (0, 1, 2):  # «❌» під підказкою, під першою чи другою помилкою — однаково
            base = 1000 * (button + 1)
            prompt = self.say(base, bot.ADD_ADDRESS)
            long, _ = self.say(base + 10, "а" * 201)
            error1 = self.say(base + 20, "нісенітниця")
            self.bot.track(1, base + 25)  # push сервера посеред введення — не чіпати
            error2 = self.say(base + 30, "ще одна")
            self.assertEqual(self.tap(*(prompt, error1, error2)[button])[0],
                             [base, prompt[0], base + 10, long, base + 20, error1[0], base + 30, error2[0]])
            self.assertFalse(self.bot.chat(1)["awaiting"])
        prompt = self.say(5000, bot.ADD_ADDRESS)
        error = self.say(5010, "нісенітниця")
        self.lookup_reply = SAMPLE
        self.say(5020, "Дніпро, Калинова, 116")  # введення завершено — кожна «❌» прибирає лише свою пару
        self.assertEqual(self.tap(*error)[0], [5010, error[0]])
        self.assertEqual(self.tap(*prompt)[0], [5000, prompt[0]])

    def during_search(self, action, reply=SAMPLE):
        """Один раз виконати action, поки бот чекає відповідь сайту."""
        real = self.bot.lookup

        def lookup(*args, **kwargs):
            self.bot.lookup, self.lookup_reply = real, reply
            action()
            self.lookup_reply = reply
            return real(*args, **kwargs)
        self.bot.lookup = lookup

    def toast(self):
        return [p for m, p in self.calls if m == "answerCallbackQuery"][-1].get("text")

    def test_cancel_during_search(self):
        self.add(1, "Дніпро, Калинова, 116")
        before = json.dumps(self.bot.chat(1)["saved"])
        other = dict(SAMPLE, address="м. Дніпро, вул. Пчілки, 5")
        for base, reply in ((1000, other), (2000, bot.ApiError("Вулицю не знайдено", "address")),
                            (3000, SAMPLE),  # та сама активна адреса — статус теж не чіпати
                            (4000, other)):
            prompt = self.say(base, bot.ADD_ADDRESS)
            gone = []

            def cancel():
                if base == 4000:
                    self.say(base + 20, bot.SETTINGS)  # відкрив інший екран, а потім скасував
                gone.extend(self.tap(*prompt)[0])
                self.n = len(self.calls), len(self.api)
            self.during_search(cancel, reply)
            self.say(base + 10, "Дніпро, Пчілки, 5")
            self.assertEqual(gone, [base, prompt[0], base + 10])
            self.assertEqual(self.toast(), "Додавання адреси скасовано")
            self.assertEqual(self.calls[self.n[0]:], [])  # ні статусу, ні помилки
            self.assertEqual([a[0] for a in self.api[self.n[1]:]], ["lookup"])  # і без підписки
            self.assertEqual(json.dumps(self.bot.chat(1)["saved"]), before)
            self.assertFalse(self.bot.chat(1)["awaiting"])
            self.assertEqual(self.bot.searches, {1: []})

    def test_second_input_during_search(self):
        self.add(1, "Дніпро, Калинова, 116")
        other = dict(SAMPLE, address="м. Дніпро, вул. Пчілки, 5")
        for cancelled in (True, False):  # перше введення скасували або ні — друге живе далі
            base = 1000 if cancelled else 2000
            prompt, second = self.say(base, bot.ADD_ADDRESS), []

            def again():
                second.extend(self.say(base + 20, bot.ADD_ADDRESS))
                if cancelled:
                    self.assertEqual(self.tap(*prompt)[0], [base, prompt[0], base + 10])
                    self.assertEqual(self.toast(), "Додавання адреси скасовано")
            self.during_search(again, other)
            self.say(base + 10, "Дніпро, Пчілки, 5")
            self.assertEqual(len(self.bot.chat(1)["saved"]), 1 if cancelled else 2)
            self.assertEqual(self.bot.chat(1)["awaiting"], [base + 20, second[0]])
            self.assertEqual(self.tap(*prompt)[0], [base, prompt[0]])  # перше вже закінчено
            self.assertEqual(self.toast(), "Введення адреси вже завершено")
            self.assertEqual(self.tap(*second)[0], [base + 20, second[0]])
            self.assertEqual(self.toast(), "Додавання адреси скасовано")

    def test_other_screen_or_stop_during_search(self):
        other = dict(SAMPLE, address="м. Дніпро, вул. Пчілки, 5")
        self.say(1000, bot.ADD_ADDRESS)
        self.during_search(lambda: self.say(1020, bot.SETTINGS), other)
        self.say(1010, "Дніпро, Пчілки, 5")  # інший екран — не скасування: адреса додається
        self.assertEqual(self.bot.chat(1)["notify"]["address"], other["address"])
        self.say(1100, bot.ADD_ADDRESS)
        self.during_search(lambda: self.say(1120, "/stop"))
        n = len(self.sent())
        self.say(1110, "Дніпро, Калинова, 116")
        self.assertEqual([p["text"] for p in self.sent()[n:]], [bot.STOPPED])
        self.assertEqual(len(self.bot.chat(1)["saved"]), 1)

    def test_cancel_during_search_old_state(self):
        self.bot.chat(1)["awaiting"] = True  # стан і кнопка старої версії
        self.during_search(lambda: self.press(1, "x:", 700))
        self.say(800, "Дніпро, Калинова, 116")
        self.assertEqual(self.toast(), "Додавання адреси скасовано")
        self.assertEqual(self.bot.chat(1)["saved"], [])

    def test_cancel_while_subscribing_or_sending_error(self):
        prompt = self.say(1000, bot.ADD_ADDRESS)
        self.bot.subscribe = lambda *a: self.tap(*prompt)  # адресу вже записано
        self.say(1010, "Дніпро, Калинова, 116")
        self.assertEqual(self.toast(), "Введення адреси вже завершено")
        self.assertEqual(len(self.bot.chat(1)["saved"]), 1)
        prompt = self.say(1100, bot.ADD_ADDRESS)
        real, gone = self.bot.send_late, []
        thread = threading.Thread(target=lambda: gone.extend(self.tap(*prompt)[0]))

        def send_late(*args):  # «❌» між перевіркою і надсиланням помилки: чекає й прибирає і її
            thread.start()
            time.sleep(0.2)
            return real(*args)
        self.bot.send_late = send_late
        self.lookup_reply = bot.ApiError("Вулицю не знайдено", "address")
        error, _ = self.say(1110, "нісенітниця")
        thread.join(5)
        self.assertEqual(gone, [1100, prompt[0], 1110, error])

    def test_cancel_old_buttons_and_errors(self):
        self.add(1, "Дніпро, Калинова, 116")
        for data in ("x:", "x:close", "x:close:abc", "x:close:-5", "x::1.5"):  # без номера або не число
            self.assertEqual(self.tap(700, {"inline_keyboard": [[{"text": "❌", "callback_data": data}]]})[0], [700], data)
        self.bot.chat(1)["awaiting"] = True  # стан старої версії
        self.lookup_reply = bot.ApiError("Вулицю не знайдено", "address")
        error = self.say(800, "нісенітниця")
        self.assertEqual(self.tap(*error)[0], [800, error[0]])
        for e in (bot.TgError("Bad Request: message can't be deleted"), bot.TgError("Too Many Requests", 429), TimeoutError()):
            screen, markup = self.say(900, bot.SETTINGS)
            self.tg_error = {"deleteMessages": e}  # повідомлення користувача не видаляється — екран однаково закрито
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertIn(screen, self.tap(screen, markup)[0])
            self.tg_error = {}

    def test_deleted_menu_comes_back(self):
        self.add(1, "Дніпро, Калинова, 116")
        c = self.bot.chat(1)
        menu = c["menu_msg"]
        self.lookup_reply = dict(SAMPLE, emergency=True)
        self.bot.refresh_status(1)  # меню на місці (у фейку правка вдається) — нового немає
        self.assertEqual(c["menu_msg"], menu)
        self.tg_error["editMessageText"] = "Bad Request: message to edit not found"  # користувач видалив «Меню»
        self.lookup_reply = SAMPLE
        before = len(self.calls)
        self.bot.refresh_status(1)
        self.assertNotEqual(c["menu_msg"], menu)
        self.assertEqual([p.get("reply_markup") for m, p in self.calls[before:] if m == "sendMessage"], [bot.KEYBOARD])
        menu = c["menu_msg"]
        self.bot.handle({"message": {"chat": {"id": 1}, "text": "/clear", "message_id": 250}})  # і через /clear
        self.assertNotEqual(c["menu_msg"], menu)
        self.tg_error["editMessageText"] = "Bad Request: message can't be edited"  # меню є
        menu = c["menu_msg"]
        self.text(1, "/help")
        self.assertEqual(c["menu_msg"], menu)

    def test_help_lists_all_commands(self):
        self.text(1, "/help")
        help_text = self.sent()[0]["text"]
        for cmd in ("/start", "/help", "/add", "/addresses", "/delete", "/settings", "/clear", "/stop"):
            self.assertIn(f"\n{cmd} — ", help_text)
        for button in (bot.ADD_ADDRESS, bot.MY_ADDRESSES, bot.SETTINGS, bot.DELETE_ADDRESS, bot.CLEAN):
            self.assertIn(f"\n«{button}» — ", help_text)  # кожна кнопка — з нового рядка

    def test_clear_works_without_site(self):
        self.add(1, "Дніпро, Калинова, 116")
        c = self.bot.chat(1)
        menu, status = c["menu_msg"], c["status_msg"]
        self.lookup_reply = bot.ApiError("Сервер графіків недоступний", "site")
        n = len(self.sent())
        self.clear(1, 260)
        self.assertEqual(len(self.sent()), n)  # жодних повідомлень про помилку
        self.assertLessEqual({102, 260}, set(self.deleted(1)))
        self.assertFalse({menu, status} & set(self.deleted(1)))
        self.assertEqual((c["menu_msg"], c["status_msg"]), (menu, status))
        self.assertLessEqual(self.bot.status_due[1], bot.now_kyiv())  # статус оновиться сам, щойно сайт відповість

    def test_clear_errors_and_no_address(self):
        self.add(1, "Дніпро, Калинова, 116")
        self.lookup_reply = SAMPLE
        self.tg_error["deleteMessages"] = self.tg_error["deleteMessage"] = "Bad Request: message can't be deleted"
        self.clear(1, 270)
        singles = [p["message_id"] for m, p in self.calls if m == "deleteMessage"]
        self.assertEqual(len(singles), 101)  # старий статус + пачка з помилкою поштучно, далі стоп
        del self.tg_error["deleteMessages"], self.tg_error["deleteMessage"]
        self.clear(2, 50)  # без адреси: «Меню» і підказка лишаються
        c = self.bot.chat(2)
        self.assertIn("Адрес немає", self.sent()[-1]["text"])
        self.assertFalse({c["menu_msg"], c["status_msg"]} & set(self.deleted(2)))



if __name__ == "__main__":
    unittest.main()
