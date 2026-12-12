"""The platform bot's dispatcher (PQ-045 sign-up; PQ-039 errors go out through
the same bot, ``core/logging/error_reports.py``).

Not a venue's bot: no partner middleware, its own routers, the person's
Telegram language for every update. Run by ``bot/supervisor.py`` in the
first bot process only, while ``PLATFORM_BOT_TOKEN`` is set. Dialog steps
are kept in memory (``MemoryStorage``): after a restart the person presses
/start again.
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage

from bot.handlers.platform_signup import language_of
from bot.handlers.platform_signup import router as signup_router
from core.i18n import texts


class PersonLanguageMiddleware(BaseMiddleware):
    """Texts in the language of whoever sent the update."""

    async def __call__(self, handler: Callable[[Any, dict], Awaitable[Any]], event: Any,
                       data: dict) -> Any:
        with texts(language_of(data.get("event_from_user"))):
            return await handler(event, data)


@functools.cache
def platform_dispatcher() -> Dispatcher:
    """One per process: aiogram routers attach to one dispatcher only."""

    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.update.middleware(PersonLanguageMiddleware())
    dispatcher.include_router(signup_router)
    return dispatcher


def make_platform_bot(token: str) -> Bot:
    return Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
