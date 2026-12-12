"""«🗓 Мой график» in work mode (PQ-066; owner 2026-12-11).

Step 1: the employee's own shifts of today and the next two weeks, as the
owner or a manager set them in Admin. Step 2: «▶️ Начать смену» and
«⏹ Закончить смену» on the same screen — the timesheet
(``apps/employees/timesheet.py``). The module «Графики сотрудников» shows
the button.

Callbacks: ``staffsched``, ``staffclock:in``, ``staffclock:out``.
"""

from __future__ import annotations

import re

from aiogram import Bot, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from asgiref.sync import sync_to_async

from apps.employees.schedule import SHOWN_DAYS, shift_lines
from apps.employees.timesheet import (
    TimesheetError,
    clock_in,
    clock_message,
    clock_out,
    open_period,
    status_line,
)
from apps.orders.services import OrderFlowError
from bot.handlers.staff import _resolve_staff_employee_from_callback, _safe_edit_message_text
from bot.utils.html import escape_html
from core.i18n import _

router = Router(name="staff_schedule")

SCHEDULE_CALLBACK = "staffsched"
CLOCK_IN, CLOCK_OUT = "staffclock:in", "staffclock:out"
# Telegram takes up to 200 characters in the answer to a button; longer is
# refused (review 2026-12-11). The whole note is on the screen.
ANSWER_LIMIT = 200
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def fit_answer(text: str, limit: int = ANSWER_LIMIT) -> str:
    """The first whole sentences that fit; one sentence too long is cut."""

    if len(text) <= limit:
        return text
    kept = ""
    for sentence in _SENTENCE_END.split(text):
        longer = f"{kept} {sentence}" if kept else sentence
        if len(longer) > limit:
            break
        kept = longer
    return kept or text[:limit - 1] + "…"


def render_schedule(lines: list[dict], status: str = "", note: str = "") -> str:
    text = [_("<b>🗓 Мой график</b> · {days} дней", days=SHOWN_DAYS)]
    if note:
        text.append(escape_html(note))
    if status:
        text.append(f"▶ {escape_html(status)}")
    if not lines:
        text.append(_("Смен пока нет."))
    for line in lines:
        row = f"{escape_html(line['day'])} · {escape_html(line['time'])}"
        if line["note"]:
            row += f" · {escape_html(line['note'])}"
        if line.get("tables"):
            row += f" · {escape_html(line['tables'])}"
        if line["now"]:
            row = _("▶ {row} — сейчас", row=row)
        text.append(row)
    return "\n".join(text)


def schedule_markup(on_shift: bool) -> InlineKeyboardMarkup:
    clock = (InlineKeyboardButton(text=_("⏹ Закончить смену"), callback_data=CLOCK_OUT)
             if on_shift else
             InlineKeyboardButton(text=_("▶️ Начать смену"), callback_data=CLOCK_IN))
    return InlineKeyboardMarkup(inline_keyboard=[
        [clock],
        [InlineKeyboardButton(text=_("Обновить"), callback_data=SCHEDULE_CALLBACK),
         InlineKeyboardButton(text=_("← Рабочий режим"), callback_data="staffhome")],
    ])


def _screen(employee, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    on_shift = open_period(employee) is not None
    text = render_schedule(shift_lines(employee), status_line(employee), note)
    return text, schedule_markup(on_shift)


async def _employee(callback: CallbackQuery, bot: Bot):
    try:
        _partner, employee = await _resolve_staff_employee_from_callback(callback, bot)
    except OrderFlowError as exc:
        await callback.answer(str(exc), show_alert=True)
        return None
    if not employee.bot_content.supports_staff_schedule():
        await callback.answer(_("Модуль «Графики сотрудников» выключен."), show_alert=True)
        return None
    return employee


@router.callback_query(lambda c: c.data == SCHEDULE_CALLBACK)
async def schedule_handler(callback: CallbackQuery, bot: Bot) -> None:
    employee = await _employee(callback, bot)
    if employee is None:
        return
    text, markup = await sync_to_async(_screen)(employee)
    await _safe_edit_message_text(callback.message, text, reply_markup=markup)
    await callback.answer()


@router.callback_query(lambda c: c.data in (CLOCK_IN, CLOCK_OUT))
async def clock_handler(callback: CallbackQuery, bot: Bot) -> None:
    employee = await _employee(callback, bot)
    if employee is None:
        return
    started = callback.data == CLOCK_IN
    press = clock_in if started else clock_out
    try:
        period = await sync_to_async(press)(partner_id=employee.partner_id,
                                            employee_id=employee.pk)
    except TimesheetError as exc:
        await callback.answer(str(exc), show_alert=True)
        text, markup = await sync_to_async(_screen)(employee)
        await _safe_edit_message_text(callback.message, text, reply_markup=markup)
        return
    note = await sync_to_async(clock_message)(period, started=started)
    text, markup = await sync_to_async(_screen)(employee, note)
    await _safe_edit_message_text(callback.message, text, reply_markup=markup)
    await callback.answer(fit_answer(note))
