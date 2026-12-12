"""Errors to the platform owner in Telegram (PQ-039; owner 2026-12-12: «Тебе в
Telegram через бот платформы» until Botera Hub takes them).

``TelegramErrorHandler`` sits on the root logger (``core/logging/config.py``)
of every process — web, bot, Celery (``CELERY_WORKER_HIJACK_ROOT_LOGGER``
off, so a worker keeps it). An ``ERROR`` record becomes one readable
message: what happened, where (a page, a bot by its @name — the venue —, a
background task, a module),
in which line of our code, when; through the platform bot
(``PLATFORM_BOT_TOKEN``) to ``PLATFORM_OWNER_TELEGRAM_ID``. Without them,
and in tests (``ERROR_REPORTS_ENABLED``), nothing is sent.

- Nothing secret and no guests' data: bot tokens, ``token=``/``password=``
  values, e-mails, phone numbers and the values in database details are cut
  (``scrub``); a page is named without its query string (Mini App
  ``initData`` travels there).
- The same error (its type and our line, or the logger and its text) is sent
  at most once in ``ERROR_REPORT_WINDOW`` seconds; the next message says how
  many times it repeated meanwhile. The counts live in the cache (Redis in
  production — shared by the processes).
- Sending is done by one thread per process, off the request, the bot and
  the task (no network inside a database transaction); its queue is bounded,
  extra messages are dropped. A failed send is a warning of this module's
  logger, never a new report.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import queue
import re
import threading
import time
import traceback
import urllib.request
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

MAX_TEXT = 600
QUEUE_SIZE = 50
_ROOT = Path(__file__).resolve().parents[2]
_SKIPPED_LOGGERS = ("django.security.DisallowedHost",)

_SECRETS = (
    # A bot token, also glued to «bot» in a Telegram address.
    (re.compile(r"(?<!\d)\d{5,}:[A-Za-z0-9_-]{30,}"), "<token>"),
    (re.compile(r"(?i)\b(token|password|secret|api_key|key|initdata|hash)=([^&\s;,]+)"),
     r"\1=***"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "***@***"),
    (re.compile(r"=\([^)]*\)"), "=(…)"),
    (re.compile(r"\+?\d[\d\s()\-]{7,}\d"), "***"),
)


def scrub(text: str) -> str:
    """Tokens, passwords, e-mails, phones and database values cut out."""

    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "…"


def seen_key(fingerprint: str) -> str:
    return f"error-report:seen:{fingerprint}"


def _count_key(fingerprint: str) -> str:
    return f"error-report:count:{fingerprint}"


def post_message(token: str, chat_id: str, text: str) -> None:
    """``sendMessage`` of the platform bot; raises on failure."""

    data = json.dumps({"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                       "disable_web_page_preview": True}).encode()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=data,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
        response.read()


def _our_frame(exc_info) -> traceback.FrameSummary | None:
    """The innermost frame of our code (not of a library)."""

    if not exc_info or exc_info[1] is None:
        return None
    found = None
    for frame in traceback.extract_tb(exc_info[2]):
        path = Path(frame.filename)
        if "site-packages" in path.parts or not path.is_relative_to(_ROOT):
            continue
        found = frame
    return found


def _where(record) -> str:
    """Where, said in words (in the active language)."""

    from core.i18n import gettext as _

    request = getattr(record, "request", None)
    if record.name == "django.request" and request is not None:
        return _("Страница: {method} {path}", method=getattr(request, "method", ""),
                 path=getattr(request, "path", ""))
    data = getattr(record, "data", None)
    if record.name.startswith("celery") and isinstance(data, dict) and data.get("name"):
        return _("Фоновая задача: {name}", name=data["name"])
    if getattr(record, "bot_username", ""):
        return _("Бот @{bot}", bot=record.bot_username)
    if record.name == "aiogram.event" and isinstance(record.args, tuple) \
            and len(record.args) >= 2:
        return _("Бот (Telegram ID бота {bot})", bot=record.args[1])
    return _("Модуль: {name}", name=record.name)


class TelegramErrorHandler(logging.Handler):
    """See the module. Each process has one sending thread, started on the
    first report (and again after a fork)."""

    def __init__(self, level=logging.ERROR):
        super().__init__(level)
        self._queue: queue.Queue = queue.Queue(maxsize=QUEUE_SIZE)
        self._thread: threading.Thread | None = None
        self._pid: int | None = None
        self.last_fingerprint = ""
        self._local_seen: dict[str, float] = {}

    # The logging side --------------------------------------------------

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == __name__ or record.name.startswith(_SKIPPED_LOGGERS):
            return
        token = getattr(settings, "PLATFORM_BOT_TOKEN", "")
        chat_id = getattr(settings, "PLATFORM_OWNER_TELEGRAM_ID", "")
        if not (token and chat_id and getattr(settings, "ERROR_REPORTS_ENABLED", True)):
            return
        try:
            fingerprint = self._fingerprint(record)
            self.last_fingerprint = fingerprint
            repeated = self._first_in_window(fingerprint)
            if repeated is None:
                return
            self._enqueue(token, str(chat_id), self._render(record, repeated))
        except Exception:  # noqa: BLE001 — a report must never break the caller
            logger.warning("Could not prepare an error report.", exc_info=True)

    def _fingerprint(self, record) -> str:
        frame = _our_frame(record.exc_info)
        if record.exc_info and record.exc_info[0] is not None:
            place = f"{frame.filename}:{frame.lineno}" if frame else record.name
            key = f"{record.exc_info[0].__name__}|{place}"
        else:
            key = f"{record.name}|{record.msg}"
        return hashlib.sha1(key.encode(), usedforsecurity=False).hexdigest()[:16]

    def _first_in_window(self, fingerprint: str) -> int | None:
        """``None`` — the same error was reported lately: only counted. Else
        how many times it came meanwhile (0 — new)."""

        from django.core.cache import cache

        window = getattr(settings, "ERROR_REPORT_WINDOW", 1800)
        try:
            if cache.add(seen_key(fingerprint), 1, timeout=window):
                repeated = cache.get(_count_key(fingerprint)) or 0
                cache.delete(_count_key(fingerprint))
                return repeated
            try:
                cache.incr(_count_key(fingerprint))
            except ValueError:  # the first repeat
                cache.add(_count_key(fingerprint), 1, timeout=window * 48)
            return None
        except Exception:  # noqa: BLE001 — the cache (Redis) is down: this process alone
            now = time.monotonic()
            last = self._local_seen.get(fingerprint)
            if last is not None and now - last < window:
                return None
            self._local_seen[fingerprint] = now
            return 0

    def _render(self, record, repeated: int) -> str:
        from core.i18n import default_language, texts
        from core.i18n import gettext as _

        exc = record.exc_info[1] if record.exc_info else None
        what = f"{type(exc).__name__}: {exc}" if exc is not None else record.getMessage()
        frame = _our_frame(record.exc_info)
        moment = datetime.fromtimestamp(record.created, tz=timezone.get_default_timezone())
        with texts(default_language()):
            lines = [
                "⚠️ <b>" + html.escape(_("Ошибка в Botera Shop")) + "</b>",
                html.escape(_where(record)),
                html.escape(_("Что: {what}", what=scrub(what))),
            ]
            if frame is not None:
                place = Path(frame.filename).resolve().relative_to(_ROOT)
                lines.append(html.escape(_("Код: {place}:{line}, {function}",
                                           place=place.as_posix(), line=frame.lineno,
                                           function=frame.name)))
            lines.append(html.escape(_("Когда: {moment}", moment=f"{moment:%d.%m %H:%M}")))
            if repeated:
                lines.append(html.escape(_(
                    "Это не впервые: ещё {count} раз(а) с прошлого сообщения об этой ошибке.",
                    count=repeated)))
        return "\n".join(lines)

    # The sending side --------------------------------------------------

    def _enqueue(self, token: str, chat_id: str, text: str) -> None:
        if self._pid != os.getpid() or self._thread is None or not self._thread.is_alive():
            self._queue = queue.Queue(maxsize=QUEUE_SIZE)
            self._pid = os.getpid()
            self._thread = threading.Thread(target=self._send_all, name="error-reports",
                                            daemon=True)
            self._thread.start()
        try:
            self._queue.put_nowait((token, chat_id, text))
        except queue.Full:
            pass  # a flood: what is queued says enough

    def _send_all(self) -> None:
        while True:
            token, chat_id, text = self._queue.get()
            try:
                post_message(token, chat_id, text)
            except Exception:  # noqa: BLE001
                logger.warning("Could not send an error report to Telegram.", exc_info=True)
            finally:
                self._queue.task_done()

    def flush(self, timeout: float = 5.0) -> None:
        """Wait, up to ``timeout`` seconds, until the queued reports are sent
        (tests, shutdown)."""

        if self._pid != os.getpid():
            return
        deadline = time.monotonic() + timeout
        with self._queue.all_tasks_done:
            while self._queue.unfinished_tasks:
                left = deadline - time.monotonic()
                if left <= 0:
                    return
                self._queue.all_tasks_done.wait(left)
