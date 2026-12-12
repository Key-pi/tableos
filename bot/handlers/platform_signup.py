"""Sign-up in the platform bot (PQ-045, step 3; owner 2026-12-12: «Бот платформы в
Shop, потом переедет в Hub», «Создаёт в @BotFather и присылает токен, мы
ведём по шагам»).

The platform bot (``PLATFORM_BOT_TOKEN``) is not a venue's bot: it has its
own dispatcher (``bot/platform_bot.py``) and runs in the first bot process
(``bot/supervisor.py``). Here:

- /start — what Botera Shop is, «🚀 Подключить бизнес» and, for each business
  the person owns, «🔐 Admin — <название>» (a one-time link for 15 minutes,
  as in work mode);
- the business's name, then the steps in @BotFather and the token; the
  message with the token is deleted from the chat at once;
- the rules are ``apps/partners/onboarding.py:sign_up_business``: the first
  business works at once, the next ones wait for the platform owner, who
  gets «✅ Разрешить» / «✖️ Отклонить» here (only their Telegram ID decides).

Every text in the person's Telegram language; the platform owner's — in the
platform's language. Callbacks: ``plat:…``.
"""

from __future__ import annotations

import asyncio
import logging
from uuid import UUID

from aiogram import Bot, F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)
from asgiref.sync import sync_to_async
from django.conf import settings

from apps.partners.onboarding import (
    BusinessError,
    check_sign_up,
    decide_business_request,
    fetch_bot_username,
    owned_businesses,
    owner_profile,
    pending_request_token,
    sign_up_business,
)
from apps.users.admin_login import AdminLoginError, admin_login_url, issue_admin_login_link
from bot.utils.html import escape_html
from core.i18n import _, default_language, normalize_language, texts

logger = logging.getLogger(__name__)
router = Router(name="platform_signup")

NEW = "plat:new"
CANCEL = "plat:cancel"
ADMIN_PREFIX = "plat:admin:"
ALLOW_PREFIX = "plat:ok:"
REFUSE_PREFIX = "plat:no:"
BOTFATHER_URL = "https://t.me/BotFather"


class SignUpSteps(StatesGroup):
    name = State()
    token = State()


def language_of(user) -> str:
    return normalize_language(getattr(user, "language_code", "") or "") or default_language()


def _cancel_row() -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton(text=_("Отмена"), callback_data=CANCEL)]


def start_screen(telegram_id: int) -> tuple[str, InlineKeyboardMarkup]:
    businesses = owned_businesses(telegram_id)
    lines = [
        _("<b>Botera Shop</b> — свой Telegram-бот для вашего бизнеса: меню, заказы, "
          "доставка, бонусы гостей и работа персонала."),
        "",
        _("Подключение — пара минут: название бизнеса и бот, которого вы создадите "
          "в @BotFather."),
    ]
    rows = [[InlineKeyboardButton(text=_("🚀 Подключить бизнес"), callback_data=NEW)]]
    if businesses:
        lines += ["", _("Ваши бизнесы:")]
        for partner in businesses:
            lines.append(f"• {escape_html(partner.name)}")
            rows.append([InlineKeyboardButton(
                text=_("🔐 Admin — {name}", name=partner.name)[:64],
                callback_data=f"{ADMIN_PREFIX}{partner.id.hex}",
            )])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(CommandStart())
async def start_handler(message: Message, state: FSMContext) -> None:
    await state.clear()
    text, markup = await sync_to_async(start_screen)(message.from_user.id)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data == NEW)
async def new_business_handler(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SignUpSteps.name)
    await callback.message.answer(
        _("Как называется ваш бизнес? Напишите одним сообщением — так его увидят гости."),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[_cancel_row()]),
    )
    await callback.answer()


@router.callback_query(F.data == CANCEL)
async def cancel_handler(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.message.answer(_("Хорошо, отменили. /start — начать заново."))
    await callback.answer()


@router.message(SignUpSteps.name, F.text)
async def name_handler(message: Message, state: FSMContext) -> None:
    name = message.text.strip()
    if not name or len(name) > 255 or name.startswith("/"):
        await message.answer(_("Укажите название бизнеса (до 255 знаков)."))
        return
    await state.update_data(name=name)
    await state.set_state(SignUpSteps.token)
    await message.answer(
        _(
            "Теперь бот для ваших гостей. Его создаёт сам Telegram, в @BotFather:\n"
            "1. Откройте @BotFather и отправьте /newbot.\n"
            "2. Напишите имя бота — его увидят гости (например, «{name}»).\n"
            "3. Придумайте адрес латиницей, в конце — bot (например, my_cafe_bot).\n"
            "4. BotFather пришлёт токен — строку вида 123456789:AA… Скопируйте её и "
            "отправьте сюда.\n\n"
            "Токен — ключ от бота: не показывайте его никому, кроме нас. Сообщение с "
            "токеном мы сразу удалим из чата.",
            name=escape_html(name),
        ),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=_("Открыть @BotFather"), url=BOTFATHER_URL)],
            _cancel_row(),
        ]),
    )


@router.message(SignUpSteps.token, F.text)
async def token_handler(message: Message, state: FSMContext, bot: Bot) -> None:
    token = message.text.strip()
    # The key of the bot leaves the chat at once (a bot may delete what it was
    # sent in a private chat).
    try:
        await message.delete()
    except Exception:  # noqa: BLE001 — too old or already gone: nothing to do
        logger.info("Token message not deleted")
    data = await state.get_data()
    user = message.from_user
    try:
        name, token = check_sign_up(name=data.get("name", ""), bot_token=token,
                                    telegram_id=user.id)
        username = await asyncio.to_thread(fetch_bot_username, token)
        result = await sync_to_async(sign_up_business)(
            name=name, bot_token=token, telegram_id=user.id,
            first_name=user.first_name or "", last_name=user.last_name or "",
            language=language_of(user), bot_username=username,
        )
    except BusinessError as exc:
        await message.answer(
            _("{error}\n\nПроверьте токен и отправьте его ещё раз или нажмите «Отмена».",
              error=escape_html(str(exc))),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[_cancel_row()]),
        )
        return
    await state.clear()
    if result.business is not None:
        partner, bot_instance = result.business.partner, result.business.bot
        text, markup = _created_message(partner, bot_instance.username)
        await message.answer(text, reply_markup=markup)
        return
    await message.answer(_(
        "Заявка отправлена. У вас уже есть бизнес, поэтому следующий подключает "
        "владелец Botera — мы напишем сюда, как только он решит."
    ))
    await _ask_platform_owner(bot, result.request)


def _created_message(partner, username: str) -> tuple[str, InlineKeyboardMarkup]:
    text = _(
        "✅ Готово! «{name}» подключён, бот @{bot} уже работает.\n\n"
        "Что дальше:\n"
        "1. Откройте Admin — включите нужные модули и добавьте меню; на стартовой "
        "странице есть список «что ещё настроить».\n"
        "2. Откройте своего бота @{bot} и нажмите «Start» — так его увидят гости; "
        "рабочий режим — команда /staff.\n\n"
        "Войти в Admin можно и потом — здесь, через /start.",
        name=escape_html(partner.name), bot=escape_html(username),
    )
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=_("🔐 Войти в Admin"), callback_data=f"{ADMIN_PREFIX}{partner.id.hex}",
    )]])
    return text, markup


async def _ask_platform_owner(bot: Bot, request) -> None:
    chat_id = settings.PLATFORM_OWNER_TELEGRAM_ID
    if not chat_id:
        return
    owned = await sync_to_async(owned_businesses)(request.telegram_account.telegram_id)
    with texts(default_language()):
        person = " ".join(part for part in (request.first_name, request.last_name) if part)
        text = _(
            "<b>Заявка на бизнес</b>\n{name}\nБот: @{bot}\nОт: {person}, Telegram ID "
            "{telegram_id}\nУже владеет: {owned}",
            name=escape_html(request.name), bot=escape_html(request.bot_username),
            person=escape_html(person or "—"),
            telegram_id=request.telegram_account.telegram_id,
            owned=escape_html(", ".join(partner.name for partner in owned) or "—"),
        )
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=_("✅ Разрешить"),
                                 callback_data=f"{ALLOW_PREFIX}{request.pk.hex}"),
            InlineKeyboardButton(text=_("✖️ Отклонить"),
                                 callback_data=f"{REFUSE_PREFIX}{request.pk.hex}"),
        ]])
    await bot.send_message(chat_id, text, reply_markup=markup)


@router.callback_query(F.data.startswith(ADMIN_PREFIX))
async def admin_handler(callback: CallbackQuery) -> None:
    try:
        partner_id = UUID(callback.data.removeprefix(ADMIN_PREFIX))
        employee = await sync_to_async(owner_profile)(callback.from_user.id, partner_id)
        if employee is None:
            raise AdminLoginError(_("Это не ваш бизнес."))
        raw = await sync_to_async(issue_admin_login_link)(partner_id=employee.partner_id,
                                                          employee=employee)
    except ValueError:  # not a UUID: not a button of ours
        await callback.answer(_("Это не ваш бизнес."), show_alert=True)
        return
    except AdminLoginError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    url = await sync_to_async(admin_login_url)(raw)
    note = _("Ссылка одноразовая и действует 15 минут. Не пересылайте её: "
             "кто откроет — войдёт под вашим именем.")
    if url.startswith("https://"):
        text = _("<b>Вход в Admin</b>\n{note}", note=note)
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=_("🔐 Открыть Admin"), url=url)],
        ])
    else:  # Telegram takes only public HTTPS addresses in buttons
        text = _("<b>Вход в Admin</b>\n{link}\n\n{note}", link=escape_html(url), note=note)
        markup = None
    await callback.message.answer(
        text, reply_markup=markup, link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    await callback.answer()


@router.callback_query(F.data.startswith(ALLOW_PREFIX) | F.data.startswith(REFUSE_PREFIX))
async def decision_handler(callback: CallbackQuery, bot: Bot) -> None:
    approve = callback.data.startswith(ALLOW_PREFIX)
    try:
        request_id = UUID(callback.data.split(":", 2)[2])
        username = None
        if approve:
            token = await sync_to_async(pending_request_token)(
                request_id=request_id, decided_by=callback.from_user.id)
            if token:
                username = await asyncio.to_thread(fetch_bot_username, token)
        decision = await sync_to_async(decide_business_request)(
            request_id=request_id, approve=approve, decided_by=callback.from_user.id,
            bot_username=username,
        )
    except ValueError:  # not a UUID
        await callback.answer(_("Заявка не найдена."), show_alert=True)
        return
    except BusinessError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    request = decision.request
    verdict = _("✅ Разрешено") if approve else _("✖️ Отклонено")
    await callback.message.edit_text(f"{callback.message.html_text}\n\n<b>{verdict}</b>",
                                     reply_markup=None)
    await callback.answer()
    applicant = request.telegram_account.telegram_id
    try:
        with texts(request.language or default_language()):
            if decision.business is not None:
                text, markup = _created_message(decision.business.partner,
                                                decision.business.bot.username)
                text = _("Владелец Botera разрешил новый бизнес.") + "\n\n" + text
            else:
                text, markup = _("Заявку на «{name}» владелец Botera отклонил.",
                                 name=escape_html(request.name)), None
        await bot.send_message(applicant, text, reply_markup=markup)
    except Exception:  # noqa: BLE001 — the decision stands; the person sees it in /start
        logger.warning("The applicant was not told about the decision", exc_info=True)


@router.message()
async def anything_else_handler(message: Message, state: FSMContext) -> None:
    """Out of the steps (or a sticker in them): the start screen again."""

    if await state.get_state() is not None:
        await message.answer(_("Отправьте текстом, пожалуйста, или нажмите «Отмена»."),
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=[_cancel_row()]))
        return
    text, markup = await sync_to_async(start_screen)(message.from_user.id)
    await message.answer(text, reply_markup=markup)
