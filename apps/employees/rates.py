"""The history of rates (PQ-066, owner 2026-12-11).

A new hourly rate or percent applies from a chosen date; earlier payroll
periods keep the old one and are not recounted. Before the first change the
employee's card (``EmployeeProfile.hourly_rate``, ``commission_rate``) is the
rate; the first change also keeps what applied before as a row «с начала»
(``BEGINNING``). The card always shows the rate in force today.

Only the owner and those with the right «Персонал» to change set rates, and
only the owner sets the owner's (AA-036). Locks: the employee's
``EmployeeProfile`` (``no_key``) → their ``EmployeeRate`` rows — two first
changes at once keep one row «с начала».
"""

from __future__ import annotations

from bisect import bisect_right
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.employees.schedule import may_plan_shifts, venue_zone
from core.i18n import _

BEGINNING = date(2000, 1, 1)
MAX_PERCENT = Decimal("100")


class RatesError(Exception):
    pass


class RateBook:
    """The rates of one employee by day: the history, else the card."""

    def __init__(self, employee, rows):
        self.card = (employee.hourly_rate, employee.commission_rate)
        rows = sorted(rows, key=lambda row: row.valid_from)
        self.days = [row.valid_from for row in rows]
        self.rates = [(row.hourly_rate, row.commission_rate) for row in rows]

    def on(self, day: date) -> tuple[Decimal, Decimal]:
        if not self.days:
            return self.card
        index = bisect_right(self.days, day) - 1
        return self.rates[max(index, 0)]


def books(employees) -> dict:
    """``EmployeeProfile.pk`` → its ``RateBook``, in one query."""

    from apps.employees.models import EmployeeRate

    employees = list(employees)
    rows: dict = {}
    for row in EmployeeRate.objects.filter(employee__in=employees):
        rows.setdefault(row.employee_id, []).append(row)
    return {employee.pk: RateBook(employee, rows.get(employee.pk, ())) for employee in employees}


def rate_on(employee, day: date) -> tuple[Decimal, Decimal]:
    return books([employee])[employee.pk].on(day)


def today_of(partner) -> date:
    return timezone.now().astimezone(venue_zone(partner)).date()


def _is_owner(user) -> bool:
    from apps.users.models import AdminAccessProfile

    return user.role == "owner" or AdminAccessProfile.objects.filter(
        user=user, is_partner_owner=True,
    ).exists()


def change_rates(*, partner_id, employee_id, hourly_rate, commission_rate, valid_from: date,
                 actor):
    """Set the rate and the percent from ``valid_from``; the same date again
    replaces it. Returns the employee."""

    from apps.employees.models import EmployeeProfile, EmployeeRate

    hourly_rate, commission_rate = Decimal(hourly_rate), Decimal(commission_rate)
    if hourly_rate < 0 or not Decimal(0) <= commission_rate <= MAX_PERCENT:
        raise RatesError(_("Ставка — не меньше нуля, процент — от 0 до 100."))
    if not may_plan_shifts(actor, partner_id):
        raise RatesError(_("Ставки меняют владелец и менеджер (право «Персонал»)."))
    with transaction.atomic():
        employee = EmployeeProfile.objects.select_for_update(no_key=True).filter(
            pk=employee_id, partner_id=partner_id,
        ).select_related("user", "partner").first()
        if employee is None:
            raise RatesError(_("Это сотрудник другого заведения."))
        if _is_owner(employee.user) and not (actor.is_superuser or _is_owner(actor)):
            raise RatesError(_("Ставку владельца меняет только владелец."))
        history = EmployeeRate.objects.filter(employee=employee)
        if not history.exists() and valid_from > BEGINNING:
            EmployeeRate.objects.create(
                partner_id=partner_id, employee=employee, valid_from=BEGINNING,
                hourly_rate=employee.hourly_rate, commission_rate=employee.commission_rate,
                created_by=actor if getattr(actor, "pk", None) else None,
            )
        EmployeeRate.objects.update_or_create(
            employee=employee, valid_from=valid_from,
            defaults={"partner_id": partner_id, "hourly_rate": hourly_rate,
                      "commission_rate": commission_rate,
                      "created_by": actor if getattr(actor, "pk", None) else None},
        )
        employee.hourly_rate, employee.commission_rate = rate_on(employee,
                                                                 today_of(employee.partner))
        employee.save(update_fields=["hourly_rate", "commission_rate", "updated_at"])
    return employee
