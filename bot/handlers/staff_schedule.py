"""«🗓 Мой график» in work mode (PQ-066, step 1; owner 2026-12-11).

The employee's own shifts of today and the next two weeks, as the owner or a
manager set them in Admin; the module «Графики сотрудников» shows the
button. Shifts are read by ``apps/employees/schedule.py``.

Callback: ``staffsched``.
"""

from __future__ import annotations

from aiogram import Bot, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from asgiref.sync import sync_to_async

from apps.employees.schedule import SHOWN_DAYS, shift_lines
from apps.orders.services import OrderFlowError
from bot.handlers.staff import _resolve_staff_employee_from_callback, _safe_edit_message_text
from bot.utils.html import escape_html
from core.i18n import _

router = Router(name="staff_schedule")

SCHEDULE_CALLBACK = "staffsched"


def render_schedule(lines: list[dict]) -> str:
    text = [_("<b>🗓 Мой график</b> · {days} дней", days=SHOWN_DAYS)]
    if not lines:
        text.append(_("Смен пока нет."))
    for line in lines:
        row = f"{escape_html(line['day'])} · {escape_html(line['time'])}"
        if line["note"]:
            row += f" · {escape_html(line['note'])}"
        if line["now"]:
            row = _("▶ {row} — сейчас", row=row)
        text.append(row)
    return "\n".join(text)


@router.callback_query(lambda c: c.data == SCHEDULE_CALLBACK)
async def schedule_handler(callback: CallbackQuery, bot: Bot) -> None:
    try:
        _partner, employee = await _resolve_staff_employee_from_callback(callback, bot)
    except OrderFlowError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    if not employee.bot_content.supports_staff_schedule():
        await callback.answer(_("Модуль «Графики сотрудников» выключен."), show_alert=True)
        return
    lines = await sync_to_async(shift_lines)(employee)
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=_("Обновить"), callback_data=SCHEDULE_CALLBACK),
         InlineKeyboardButton(text=_("← Рабочий режим"), callback_data="staffhome")],
    ])
    await _safe_edit_message_text(callback.message, render_schedule(lines), reply_markup=markup)
    await callback.answer()
