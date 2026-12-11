"""Payroll (PQ-066, step 4; owner 2026-12-11).

«Персонал» → «Зарплата» in Admin, for those with the right «Персонал», only
with the module «Графики сотрудников». For a period of the venue's days:

* hours — the closed timesheet marks begun in the period (after any
  correction; a night shift counts on the day it began; a mark still open is
  not counted, only shown) × the hourly rate of the employee's card;
* the percent — of the money payments the employee made himself
  (``Payment.created_by``, paid, not bonuses), by the time they were paid;
* refunds — money given back in the period is taken back from whoever
  earned the percent for that bill (owner: «кому за это насчитало плюс, с того
  и вычитаем»), not from whoever did the refund: by each one's share of the
  bill's money payments. A refund lands in the period it was made — a payroll
  already paid is not rewritten.

The rates are those of the employee's card now. Read only: nothing here
writes, so no locks.
"""

from __future__ import annotations

import io
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Q

from apps.employees.schedule import employee_name, venue_zone
from core.i18n import _

CENT = Decimal("0.01")
HUNDRED = Decimal("100")


def _money(value) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass
class PayrollRow:
    employee: object
    name: str
    hourly_rate: Decimal
    commission_rate: Decimal
    seconds: float = 0.0
    open_marks: int = 0
    sales: Decimal = field(default_factory=lambda: Decimal("0"))
    refunded: Decimal = field(default_factory=lambda: Decimal("0"))

    @property
    def hours(self) -> Decimal:
        return _money(Decimal(str(self.seconds)) / Decimal(3600))

    @property
    def for_hours(self) -> Decimal:
        return _money(self.hours * self.hourly_rate)

    @property
    def commission(self) -> Decimal:
        return _money(_money(self.sales) * self.commission_rate / HUNDRED)

    @property
    def refund_cut(self) -> Decimal:
        return _money(_money(self.refunded) * self.commission_rate / HUNDRED)

    @property
    def total(self) -> Decimal:
        return self.for_hours + self.commission - self.refund_cut

    def busy(self) -> bool:
        return bool(self.seconds or self.open_marks or self.sales or self.refunded)


def period_bounds(partner, first: date, last: date) -> tuple[datetime, datetime]:
    """From the start of ``first`` to the end of ``last`` — the venue's days."""

    zone = venue_zone(partner)
    return (datetime.combine(first, time.min, tzinfo=zone),
            datetime.combine(last + timedelta(days=1), time.min, tzinfo=zone))


def presets(today: date) -> dict[str, tuple[date, date]]:
    """The quick periods: this and last week (Monday to Sunday), this and
    last month."""

    monday = today - timedelta(days=today.weekday())
    month = today.replace(day=1)
    previous_month = (month - timedelta(days=1)).replace(day=1)
    next_month = (month + timedelta(days=32)).replace(day=1)
    return {
        "this_week": (monday, monday + timedelta(days=6)),
        "last_week": (monday - timedelta(days=7), monday - timedelta(days=1)),
        "this_month": (month, next_month - timedelta(days=1)),
        "last_month": (previous_month, month - timedelta(days=1)),
    }


def payroll(partner, first: date, last: date) -> list[PayrollRow]:
    """One row per employee of the venue: the active ones, and anyone else
    with hours, payments or refunds in the period."""

    from apps.billing.models import Payment, Refund
    from apps.employees.models import EmployeeProfile, WorkPeriod

    start, end = period_bounds(partner, first, last)
    employees = list(EmployeeProfile.objects.filter(partner_id=partner.pk).select_related("user"))
    rows = {employee.pk: PayrollRow(employee=employee, name=employee_name(employee),
                                    hourly_rate=employee.hourly_rate,
                                    commission_rate=employee.commission_rate)
            for employee in employees}
    by_user = {employee.user_id: rows[employee.pk] for employee in employees}

    for period in WorkPeriod.objects.filter(partner_id=partner.pk, started_at__gte=start,
                                            started_at__lt=end):
        row = rows.get(period.employee_id)
        if row is None:
            continue
        if period.ended_at is None:
            row.open_marks += 1
        else:
            row.seconds += max(0.0, (period.ended_at - period.started_at).total_seconds())

    money = Q(status=Payment.Status.PAID) & ~Q(method=Payment.Method.BONUSES)
    paid_in_period = (Q(paid_at__gte=start, paid_at__lt=end)
                      | Q(paid_at__isnull=True, created_at__gte=start, created_at__lt=end))
    for payment in Payment.objects.filter(money & paid_in_period, partner_id=partner.pk,
                                          created_by__isnull=False):
        row = by_user.get(payment.created_by_id)
        if row is not None:
            row.sales += payment.amount

    refunds = list(Refund.objects.filter(partner_id=partner.pk, created_at__gte=start,
                                         created_at__lt=end, money_amount__gt=0))
    shares: dict = defaultdict(lambda: defaultdict(Decimal))
    for payment in Payment.objects.filter(money, partner_id=partner.pk,
                                          bill_id__in={refund.bill_id for refund in refunds}):
        shares[payment.bill_id][payment.created_by_id] += payment.amount
    for refund in refunds:
        paid = shares.get(refund.bill_id, {})
        whole = sum(paid.values(), Decimal("0"))
        if not whole:
            continue
        for user_id, amount in paid.items():
            row = by_user.get(user_id)
            if row is not None:
                row.refunded += _money(refund.money_amount * amount / whole)

    return sorted((row for row in rows.values() if row.employee.is_active or row.busy()),
                  key=lambda row: row.name.lower())


# --- the file -----------------------------------------------------------------------------


def columns() -> list[str]:
    return [_("Сотрудник"), _("Часы"), _("Ставка в час"), _("За часы"), _("Оплаты"),
            _("Процент с продаж"), _("С продаж"), _("Возвраты"), _("Минус с возвратов"),
            _("Итого")]


def cells(row: PayrollRow) -> list:
    return [row.name, row.hours, row.hourly_rate, row.for_hours, _money(row.sales),
            row.commission_rate, row.commission, _money(row.refunded), row.refund_cut,
            row.total]


def totals(rows: list[PayrollRow]) -> list:
    """The «Всего» row, in the columns of ``cells``; rates are not summed."""

    def whole(values):
        return sum(values, Decimal("0"))

    return [_("Всего"), whole(row.hours for row in rows), None,
            whole(row.for_hours for row in rows), whole(_money(row.sales) for row in rows), None,
            whole(row.commission for row in rows), whole(_money(row.refunded) for row in rows),
            whole(row.refund_cut for row in rows), whole(row.total for row in rows)]


def payroll_file(partner, first: date, last: date) -> bytes:
    """The payroll as an Excel file: one row per employee, then the total."""

    from openpyxl import Workbook

    rows = payroll(partner, first, last)
    book = Workbook()
    sheet = book.active
    sheet.title = _("Зарплата")[:31]
    sheet.append([_("Зарплата {first} – {last}", first=f"{first:%d.%m.%Y}",
                    last=f"{last:%d.%m.%Y}")])
    sheet.append(columns())
    for row in rows:
        sheet.append(cells(row))
        name = sheet.cell(row=sheet.max_row, column=1)
        name.value, name.data_type = str(row.name), "s"  # «=…» stays text
    sheet.append(totals(rows))
    sheet.freeze_panes = "B3"
    sheet.column_dimensions["A"].width = 28
    for letter in "BCDEFGHIJ":
        sheet.column_dimensions[letter].width = 14
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()
