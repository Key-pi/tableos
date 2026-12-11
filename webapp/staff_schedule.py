"""«Мой график» on the staff screen (PQ-066).

Step 1: the employee's own shifts of today and the next two weeks, the same
as in the bot (``apps/employees/schedule.py``). Step 2: «Начать смену» and
«Закончить смену» (``apps/employees/timesheet.py``). Only while the module
«Графики сотрудников» is on.
"""

from __future__ import annotations

from apps.employees.schedule import shift_lines
from apps.employees.timesheet import (
    TimesheetError,
    clock_in,
    clock_message,
    clock_out,
    open_period,
    status_line,
)
from core.i18n import N_
from webapp.context import WebAppDenied
from webapp.staff_context import StaffRequest
from webapp.staff_views import staff_api


def _module(staff: StaffRequest) -> None:
    if not staff.content.supports_staff_schedule():
        raise WebAppDenied(403, N_("Модуль «Графики сотрудников» выключен."), code="module_off")


def _state(staff: StaffRequest) -> dict:
    return {
        "shifts": shift_lines(staff.employee),
        "status": status_line(staff.employee),
        "on_shift": open_period(staff.employee) is not None,
    }


@staff_api("GET")
def schedule_view(request, staff: StaffRequest, body: dict) -> dict:
    _module(staff)
    return _state(staff)


@staff_api("POST")
def clock_view(request, staff: StaffRequest, body: dict) -> dict:
    """``{"action": "in" | "out"}``."""

    _module(staff)
    action = body.get("action")
    if action not in ("in", "out"):
        raise WebAppDenied(400, N_("Неизвестное действие."))
    press = clock_in if action == "in" else clock_out
    try:
        period = press(partner_id=staff.partner.id, employee_id=staff.employee.pk)
    except TimesheetError as exc:
        raise WebAppDenied(400, str(exc), code="clock") from exc
    return {**_state(staff), "message": clock_message(period, started=action == "in")}
