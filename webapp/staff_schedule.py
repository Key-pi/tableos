"""«Мой график» on the staff screen (PQ-066, step 1).

The employee's own shifts of today and the next two weeks, the same as in
the bot; read by ``apps/employees/schedule.py``. Only while the module
«Графики сотрудников» is on.
"""

from __future__ import annotations

from apps.employees.schedule import shift_lines
from core.i18n import N_
from webapp.context import WebAppDenied
from webapp.staff_context import StaffRequest
from webapp.staff_views import staff_api


@staff_api("GET")
def schedule_view(request, staff: StaffRequest, body: dict) -> dict:
    if not staff.content.supports_staff_schedule():
        raise WebAppDenied(403, N_("Модуль «Графики сотрудников» выключен."), code="module_off")
    return {"shifts": shift_lines(staff.employee)}
