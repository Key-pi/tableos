"""Errors to the platform owner in Telegram (PQ-039, owner 2026-12-12: «Тебе в
Telegram через бот платформы» until Botera Hub exists).

A readable message — what, where, in which code, when, how many times —
with no tokens and no guests' data; the same error at most once in
``ERROR_REPORT_WINDOW`` seconds, the next one says how many times it
repeated meanwhile.
"""

from __future__ import annotations

import logging
from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import path

from core.logging import error_reports
from core.logging.error_reports import TelegramErrorHandler, scrub

FAKE_TOKEN = "123456:TEST-PLATFORM-TOKEN-placeholder-0000000000"  # not a real token
OWNER_CHAT = "4242"


def broken_view(request):
    raise ValueError("price for 380671234567 failed")


urlpatterns = [path("broken/", broken_view)]


class ReportsFixture:
    def setUp(self):
        super().setUp()
        cache.clear()
        self.sent: list[tuple[str, str, str]] = []
        patcher = mock.patch.object(
            error_reports, "post_message",
            side_effect=lambda token, chat, text: self.sent.append((token, chat, text)),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.handler = next(handler for handler in logging.getLogger().handlers
                            if isinstance(handler, TelegramErrorHandler))
        for handler in logging.getLogger().handlers:  # quiet console, the reports stay
            if not isinstance(handler, TelegramErrorHandler):
                self.addCleanup(handler.setLevel, handler.level)
                handler.setLevel(logging.CRITICAL)

    def texts(self) -> list[str]:
        self.handler.flush()
        return [text for _token, _chat, text in self.sent]


@override_settings(PLATFORM_BOT_TOKEN=FAKE_TOKEN, PLATFORM_OWNER_TELEGRAM_ID=OWNER_CHAT,
                   ROOT_URLCONF="tests.core.test_error_reports", ERROR_REPORTS_ENABLED=True)
class RequestErrorTests(ReportsFixture, TestCase):
    def test_a_failed_page(self):
        response = Client(raise_request_exception=False).get("/broken/?initData=secret&x=1")
        self.assertEqual(response.status_code, 500)
        (text,) = self.texts()
        self.assertEqual(self.sent[0][:2], (FAKE_TOKEN, OWNER_CHAT))
        self.assertIn("GET /broken/", text)
        self.assertNotIn("initData", text)  # the query string stays out
        self.assertIn("ValueError", text)
        self.assertIn("tests/core/test_error_reports.py", text)
        self.assertIn("broken_view", text)
        self.assertNotIn("380671234567", text)  # a guest's phone

    def test_the_same_error_once_then_with_a_count(self):
        client = Client(raise_request_exception=False)
        for _attempt in range(3):
            client.get("/broken/")
        self.assertEqual(len(self.texts()), 1)
        cache.delete(error_reports.seen_key(self.last_fingerprint()))  # the window is over
        client.get("/broken/")
        texts = self.texts()
        self.assertEqual(len(texts), 2)
        self.assertNotIn("ещё", texts[0])
        self.assertIn("ещё 2 раз", texts[1])  # the two kept back meanwhile

    def last_fingerprint(self) -> str:
        return self.handler.last_fingerprint

    @override_settings(LANGUAGE_CODE="uk")
    def test_in_the_platforms_language(self):
        Client(raise_request_exception=False).get("/broken/")
        (text,) = self.texts()
        self.assertIn("Помилка", text)  # the platform's language is Ukrainian


@override_settings(ERROR_REPORTS_ENABLED=True)
class SourcesTests(ReportsFixture, TestCase):
    """Where it happened, said in words."""

    @override_settings(PLATFORM_BOT_TOKEN=FAKE_TOKEN, PLATFORM_OWNER_TELEGRAM_ID=OWNER_CHAT)
    def test_a_background_task(self):
        try:
            raise KeyError("partner")
        except KeyError:
            logging.getLogger("celery.app.trace").error(
                "Task %(name)s[%(id)s] raised unexpected: %(exc)s",
                {"name": "apps.menu.tasks.read_stock", "id": "abc", "exc": "KeyError"},
                exc_info=True,
                extra={"data": {"name": "apps.menu.tasks.read_stock", "id": "abc"}},
            )
        (text,) = self.texts()
        self.assertIn("apps.menu.tasks.read_stock", text)
        self.assertIn("KeyError", text)

    @override_settings(PLATFORM_BOT_TOKEN=FAKE_TOKEN, PLATFORM_OWNER_TELEGRAM_ID=OWNER_CHAT)
    def test_a_bot_update(self):
        try:
            raise RuntimeError("handler failed")
        except RuntimeError as exc:
            logging.getLogger("aiogram.event").exception(
                "Cause exception while process update id=%d by bot id=%d\n%s: %s",
                77, 555000, exc.__class__.__name__, exc,
            )
        (text,) = self.texts()
        self.assertIn("555000", text)
        self.assertIn("RuntimeError", text)

    @override_settings(PLATFORM_BOT_TOKEN=FAKE_TOKEN, PLATFORM_OWNER_TELEGRAM_ID=OWNER_CHAT)
    def test_an_update_of_a_running_bot_names_it(self):
        import asyncio
        from types import SimpleNamespace

        from bot.supervisor import BotSupervisor

        supervisor = BotSupervisor(scan=lambda: None, bot_factory=lambda token: None)
        broken = mock.AsyncMock(side_effect=RuntimeError("handler failed"))
        with mock.patch.object(supervisor.dispatcher, "feed_update", broken):
            asyncio.run(supervisor._handle(SimpleNamespace(id=555000),
                                           SimpleNamespace(update_id=7), "night_owl_bot"))
        (text,) = self.texts()
        self.assertIn("@night_owl_bot", text)
        self.assertIn("RuntimeError: handler failed", text)

    @override_settings(PLATFORM_BOT_TOKEN=FAKE_TOKEN, PLATFORM_OWNER_TELEGRAM_ID=OWNER_CHAT)
    def test_an_error_without_an_exception(self):
        logging.getLogger("apps.integrations.poster.tasks").error("Poster did not answer: %s",
                                                                   "timeout")
        (text,) = self.texts()
        self.assertIn("Poster did not answer: timeout", text)
        self.assertIn("apps.integrations.poster.tasks", text)

    @override_settings(PLATFORM_BOT_TOKEN=FAKE_TOKEN, PLATFORM_OWNER_TELEGRAM_ID=OWNER_CHAT)
    def test_warnings_and_unknown_hosts_are_not_sent(self):
        logging.getLogger("apps.menu").warning("just a warning")
        logging.getLogger("django.security.DisallowedHost").error("Invalid HTTP_HOST header")
        self.assertEqual(self.texts(), [])

    def test_nothing_without_the_platform_bot(self):
        with override_settings(PLATFORM_BOT_TOKEN="", PLATFORM_OWNER_TELEGRAM_ID=OWNER_CHAT):
            logging.getLogger("apps.menu").error("no bot")
        with override_settings(PLATFORM_BOT_TOKEN=FAKE_TOKEN, PLATFORM_OWNER_TELEGRAM_ID=""):
            logging.getLogger("apps.menu").error("no chat")
        with override_settings(PLATFORM_BOT_TOKEN=FAKE_TOKEN, PLATFORM_OWNER_TELEGRAM_ID=OWNER_CHAT,
                               ERROR_REPORTS_ENABLED=False):
            logging.getLogger("apps.menu").error("switched off")
        self.assertEqual(self.texts(), [])

    @override_settings(PLATFORM_BOT_TOKEN=FAKE_TOKEN, PLATFORM_OWNER_TELEGRAM_ID=OWNER_CHAT)
    def test_a_failed_send_is_not_reported_again(self):
        error_reports.post_message.side_effect = OSError("Telegram is down")
        with self.assertLogs("core.logging.error_reports", level="WARNING"):
            logging.getLogger("apps.menu").error("first")
            self.handler.flush()
        error_reports.post_message.side_effect = (
            lambda token, chat, text: self.sent.append((token, chat, text)))
        logging.getLogger("apps.menu").error("second")
        texts = self.texts()
        self.assertEqual(len(texts), 1)  # no report about the report
        self.assertIn("second", texts[0])

    @override_settings(PLATFORM_BOT_TOKEN=FAKE_TOKEN, PLATFORM_OWNER_TELEGRAM_ID=OWNER_CHAT,
                       LANGUAGE_CODE="uk")
    def test_in_the_platforms_language_whoever_was_served(self):
        from django.utils import translation

        with translation.override("en"):  # a guest of an English-speaking bot was served
            logging.getLogger("apps.menu").error("boom")
        (text,) = self.texts()
        self.assertIn("Помилка", text)

    @override_settings(PLATFORM_BOT_TOKEN=FAKE_TOKEN, PLATFORM_OWNER_TELEGRAM_ID=OWNER_CHAT)
    def test_our_line_not_the_librarys(self):
        import json

        try:
            json.loads("{")
        except ValueError:
            logging.getLogger("apps.menu").exception("could not read")
        (text,) = self.texts()
        self.assertIn("tests/core/test_error_reports.py", text)
        self.assertIn("test_our_line_not_the_librarys", text)
        self.assertNotIn("decoder.py", text)

    @override_settings(PLATFORM_BOT_TOKEN=FAKE_TOKEN, PLATFORM_OWNER_TELEGRAM_ID=OWNER_CHAT)
    def test_html_is_escaped(self):
        logging.getLogger("apps.menu").error("bad <b>name</b> & co")
        (text,) = self.texts()
        self.assertIn("&lt;b&gt;name&lt;/b&gt; &amp; co", text)


class ScrubTests(SimpleTestCase):
    def test_secrets_and_guests_data_are_hidden(self):
        dirty = (
            f"https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage failed; "
            "token=abc123&password=qwerty; mail anna@example.com; phone +38 (067) 123-45-67; "
            'DETAIL: Key (code)=(ANNA-777) already exists.'
        )
        clean = scrub(dirty)
        for secret in ("TEST-PLATFORM-TOKEN", "abc123", "qwerty", "anna@example.com",
                       "123-45-67", "ANNA-777"):
            self.assertNotIn(secret, clean)
        self.assertIn("sendMessage failed", clean)
        self.assertLessEqual(len(scrub("x" * 5000)), error_reports.MAX_TEXT + 1)


class SendTests(SimpleTestCase):
    def test_the_platform_bot_sends_html(self):
        import json

        with mock.patch("urllib.request.urlopen") as urlopen:
            error_reports.post_message(FAKE_TOKEN, OWNER_CHAT, "<b>x</b>")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url,
                         f"https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage")
        body = json.loads(request.data)
        self.assertEqual((body["chat_id"], body["text"], body["parse_mode"]),
                         (OWNER_CHAT, "<b>x</b>", "HTML"))


class WorkerLoggingTests(SimpleTestCase):
    def test_off_in_tests_unless_switched_on(self):
        self.assertFalse(settings.ERROR_REPORTS_ENABLED)

    def test_celery_keeps_the_handler(self):
        # Celery would replace the root logger's handlers in a worker.
        self.assertFalse(settings.CELERY_WORKER_HIJACK_ROOT_LOGGER)
        self.assertTrue(any(isinstance(handler, TelegramErrorHandler)
                            for handler in logging.getLogger().handlers))
