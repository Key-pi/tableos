"""The timesheet (PQ-066, step 2; owner 2026-12-11).

An employee presses «Начать смену» and «Закончить смену» in «Рабочий режим»
of the bot or on the staff screen; a ``WorkPeriod`` keeps when they came and
went. It belongs to the shift of the schedule it falls in (from an hour
before its start until its end) or is «вне графика» — pressing without a
shift is allowed. «Опоздал» — later than the shift's start by more than the
venue's ``late_after_minutes``.

A forgotten «Закончить»: an hour after the shift's end by the schedule the
employee is reminded, four hours after it the period is closed by itself at
that end (``auto_closed``); without a shift — reminded after 12 hours,
closed after 16 at 12 hours (``close_forgotten_periods``, beat).

The owner and managers (the right «Персонал» to change) correct a period or
add a forgotten one in Admin «Табель», always with a reason; the history
stays (``WorkPeriodEdit``), and the payroll takes the corrected hours.

Locks: the employee's ``EmployeeProfile`` (``no_key``) → their ``WorkPeriod``
rows — two presses or a press and a correction do not cross. The
automatic close and its reminder claim the row with a conditional
``UPDATE``.

Notifications by the shift (step 3, ``only_on_shift``): orders, statuses,
guest calls, bill requests and a new visit go to those on shift; the owner
and managers get them always; when none of the others is on shift —
everyone, as before. With «Официанты по столам» (PQ-067) those of a table
go to the waiter on shift whose shift has it; a table no such waiter has —
to all the waiters on shift.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from apps.employees.schedule import (
    day_label,
    employee_name,
    may_plan_shifts,
    places_label,
    schedule_on,
    venue_zone,
    waiters_by_tables,
)
from core.i18n import _

EARLY = timedelta(hours=1)  # a shift is «yours» from an hour before its start
REMIND_END_AFTER = timedelta(hours=1)
CLOSE_AFTER = timedelta(hours=4)
OFF_SCHEDULE_REMIND = timedelta(hours=12)
OFF_SCHEDULE_CLOSE = timedelta(hours=16)
OFF_SCHEDULE_LENGTH = timedelta(hours=12)


class TimesheetError(Exception):
    """The mark cannot be made; the message is for the person."""


def late_after(partner_id) -> int:
    from apps.partners.models import PartnerBotSettings

    minutes = PartnerBotSettings.objects.filter(partner_id=partner_id).values_list(
        "late_after_minutes", flat=True,
    ).first()
    return 5 if minutes is None else minutes


def late_minutes(period, allowed: int) -> int:
    """Minutes late for the shift (0 — on time, or no shift)."""

    shift = period.shift
    if shift is None or period.started_at <= shift.starts_at:
        return 0
    minutes = int((period.started_at - shift.starts_at).total_seconds() // 60)
    return minutes if minutes > allowed else 0


def hours_of(period, *, now=None) -> float:
    end = period.ended_at or now or timezone.now()
    return max(0.0, (end - period.started_at).total_seconds() / 3600)


def _locked_employee(partner_id, employee_id):
    from apps.employees.models import EmployeeProfile

    employee = EmployeeProfile.objects.select_for_update(no_key=True).filter(
        pk=employee_id, partner_id=partner_id,
    ).select_related("user").first()
    if employee is None:
        raise TimesheetError(_("Это сотрудник другого заведения."))
    return employee


def _shift_at(employee, moment: datetime):
    """The shift of the schedule ``moment`` falls in, from an hour before its
    start until its end; the nearest start wins."""

    from apps.employees.models import StaffShift

    shifts = StaffShift.objects.filter(
        employee=employee, starts_at__lte=moment + EARLY, ends_at__gt=moment,
    )
    return min(shifts, key=lambda shift: abs((shift.starts_at - moment).total_seconds()),
               default=None)


def open_period(employee):
    from apps.employees.models import WorkPeriod

    return WorkPeriod.objects.filter(employee=employee, ended_at__isnull=True).first()


def clock_in(*, partner_id, employee_id, now=None):
    """«Начать смену»: a new open period, linked to the shift it falls in."""

    from apps.employees.models import WorkPeriod

    now = now or timezone.now()
    if not schedule_on(partner_id):
        raise TimesheetError(_("Модуль «Графики сотрудников» выключен."))
    with transaction.atomic():
        employee = _locked_employee(partner_id, employee_id)
        if not (employee.is_active and employee.user.is_active):
            raise TimesheetError(_("Сотрудник не активен."))
        current = open_period(employee)
        if current is not None:
            zone = venue_zone(employee.partner)
            raise TimesheetError(_("Смена уже начата в {time}.",
                                   time=f"{current.started_at.astimezone(zone):%H:%M}"))
        return WorkPeriod.objects.create(
            partner_id=partner_id, employee=employee, shift=_shift_at(employee, now),
            started_at=now,
        )


def clock_out(*, partner_id, employee_id, now=None):
    """«Закончить смену»: the open period ends now."""

    from apps.employees.models import WorkPeriod

    now = now or timezone.now()
    with transaction.atomic():
        employee = _locked_employee(partner_id, employee_id)
        period = WorkPeriod.objects.select_for_update().filter(
            employee=employee, ended_at__isnull=True,
        ).first()
        if period is None:
            raise TimesheetError(_("Смена не начата."))
        period.ended_at = max(now, period.started_at + timedelta(minutes=1))
        period.save(update_fields=["ended_at", "updated_at"])
        return period


def clock_message(period, *, started: bool) -> str:
    """What the employee is told after a press."""

    zone = venue_zone(period.partner)
    if started:
        text = _("Смена начата в {time}.", time=f"{period.started_at.astimezone(zone):%H:%M}")
        late = late_minutes(period, late_after(period.partner_id))
        if late:
            text += " " + _("Опоздание — {minutes} мин.", minutes=late)
        if period.shift_id is None:
            text += " " + _("Смены в графике сейчас нет — отмечено «вне графика».")
        if schedule_on(period.partner_id) and not _always_notified(period.employee):
            text += " " + _("Пока вы на смене, вам приходят заказы и вызовы гостей.")
        places = (places_label(period.shift) if period.shift_id is not None
                  and waiters_by_tables(period.partner_id) else "")
        if places:
            text += " " + _("Ваши столы: {places}.", places=places)
        return text
    return _("Смена закончена в {time}: {hours} ч.",
             time=f"{period.ended_at.astimezone(zone):%H:%M}",
             hours=f"{hours_of(period):.1f}".rstrip("0").rstrip("."))


# --- notifications by the shift (step 3) ----------------------------------------------

# Get orders and calls on shift or not (owner 2026-12-11).
ALWAYS_NOTIFIED_ROLES = ("owner", "manager")


def _always_notified_q() -> Q:
    return (Q(user__role__in=ALWAYS_NOTIFIED_ROLES)
            | Q(user__admin_access_profile__is_partner_owner=True))


def _always_notified(employee) -> bool:
    profile = getattr(employee.user, "admin_access_profile", None)
    return (employee.user.role in ALWAYS_NOTIFIED_ROLES
            or bool(profile and profile.is_partner_owner))


def only_on_shift(recipients, partner_id, *, table_id=None):
    """Of these staff (a queryset of ``EmployeeProfile``) — the owner,
    managers and those on shift (an open ``WorkPeriod``). When none of the
    others among them is on shift — all of them, as before: an order is never
    left without anyone. Without the module — all of them.

    ``table_id`` — the event is of this table: with «Официанты по столам»
    the waiters are narrowed to its own (``_waiters_of_table``).

    Narrow ``recipients`` to who would get it (role, switches, way of
    ordering) first: «on shift» is counted among them."""

    if not schedule_on(partner_id):
        return recipients
    from apps.employees.models import WorkPeriod

    on_shift = Q(Exists(WorkPeriod.objects.filter(
        employee=OuterRef("pk"), partner_id=partner_id, ended_at__isnull=True,
    )))
    if recipients.filter(on_shift).exclude(_always_notified_q()).exists():
        recipients = recipients.filter(on_shift | _always_notified_q())
    if table_id is not None and waiters_by_tables(partner_id):
        recipients = _waiters_of_table(recipients, partner_id, table_id)
    return recipients


WAITER_ROLE = "waiter"


def _waiters_of_table(recipients, partner_id, table_id):
    """PQ-067: the waiters on shift whose shift has the table (itself or its
    hall) stay; the other waiters go. No such waiter among ``recipients`` —
    all stay. Other roles, the owner and managers — as they are."""

    from apps.employees.models import WorkPeriod

    serves = Q(Exists(WorkPeriod.objects.filter(
        employee=OuterRef("pk"), partner_id=partner_id, ended_at__isnull=True,
    ).filter(Q(shift__tables=table_id) | Q(shift__halls__tables=table_id))))
    waiter = Q(user__role=WAITER_ROLE)
    if not recipients.filter(waiter & serves).exclude(_always_notified_q()).exists():
        return recipients
    return recipients.filter(~waiter | serves | _always_notified_q())


# --- forgotten «Закончить» ------------------------------------------------------------


def _deadlines(period) -> tuple[datetime, datetime, datetime]:
    """(remind at, close at, the end it is closed with)."""

    if period.shift is not None:
        end = max(period.shift.ends_at, period.started_at + timedelta(minutes=1))
        return end + REMIND_END_AFTER, end + CLOSE_AFTER, end
    return (period.started_at + OFF_SCHEDULE_REMIND, period.started_at + OFF_SCHEDULE_CLOSE,
            period.started_at + OFF_SCHEDULE_LENGTH)


def close_forgotten_periods(*, now=None) -> tuple[int, int]:
    """Remind of a forgotten «Закончить смену», then close the period by
    itself; each once (a conditional ``UPDATE`` claims it). Returns
    (reminded, closed)."""

    from apps.employees.models import WorkPeriod
    from apps.partners.models import PartnerBotSettings

    now = now or timezone.now()
    partners = list(PartnerBotSettings.objects.filter(
        module_staff_schedule_enabled=True,
    ).values_list("partner_id", flat=True))
    reminded = closed = 0
    for period in WorkPeriod.objects.filter(
        partner_id__in=partners, ended_at__isnull=True,
    ).select_related("shift", "partner"):
        remind_at, close_at, end = _deadlines(period)
        if now >= close_at:
            with transaction.atomic():
                if WorkPeriod.objects.filter(pk=period.pk, ended_at__isnull=True).update(
                    ended_at=end, auto_closed=True, updated_at=now,
                ):
                    _tell(period.pk, closed=True)
                    closed += 1
        elif now >= remind_at and period.end_reminded_at is None:
            with transaction.atomic():
                if WorkPeriod.objects.filter(
                    pk=period.pk, ended_at__isnull=True, end_reminded_at__isnull=True,
                ).update(end_reminded_at=now):
                    _tell(period.pk, closed=False)
                    reminded += 1
    return reminded, closed


def _tell(period_id, *, closed: bool) -> None:
    from apps.employees.models import WorkPeriod
    from apps.notifications.models import StaffNotification
    from apps.notifications.services import deliver_staff_notification
    from apps.partners.languages import speaking_to_employee

    period = WorkPeriod.objects.select_related(
        "partner", "shift", "employee", "employee__user",
    ).get(pk=period_id)
    employee = period.employee
    if not (employee.is_active and employee.telegram_account_id
            and employee.bot_notifications_enabled):
        return
    zone = venue_zone(period.partner)
    with speaking_to_employee(employee):
        if closed:
            message = _("Вы не нажали «Закончить смену» — смена закрыта сама в {time}. "
                        "Если ушли в другое время, скажите менеджеру.",
                        time=f"{period.ended_at.astimezone(zone):%H:%M}")
        else:
            message = _("Вы на смене с {time}. Если уже ушли — нажмите «Закончить смену» в "
                        "«Рабочем режиме».",
                        time=f"{period.started_at.astimezone(zone):%H:%M}")
        notification = StaffNotification.objects.create(
            partner_id=period.partner_id, employee=employee,
            category=StaffNotification.Category.SCHEDULE, title=_("Смена"), message=message,
        )
    deliver_staff_notification(notification)


# --- corrections ----------------------------------------------------------------------


def _check_corrector(user, partner_id) -> None:
    if not may_plan_shifts(user, partner_id):
        raise TimesheetError(_("Табель правят владелец и менеджер (право «Персонал»)."))
    if not schedule_on(partner_id):
        raise TimesheetError(_("Модуль «Графики сотрудников» выключен."))


def _check_times(started_at: datetime, ended_at: datetime | None, reason: str,
                 now: datetime) -> str:
    """``ended_at`` None — a mark still open keeps going (only its start is
    put right, review 2026-12-11)."""

    reason = (reason or "").strip()
    if not reason:
        raise TimesheetError(_("Напишите причину исправления."))
    if ended_at is None:
        if started_at > now + timedelta(minutes=1):
            raise TimesheetError(_("Приход не может быть в будущем."))
        return reason[:200]
    if ended_at <= started_at:
        raise TimesheetError(_("Уход должен быть позже прихода."))
    if ended_at > now + timedelta(minutes=1):
        raise TimesheetError(_("Уход не может быть в будущем."))
    if ended_at - started_at > timedelta(hours=24):
        raise TimesheetError(_("Отметка — не больше 24 часов."))
    return reason[:200]


def _crossing(employee, started_at, ended_at, *, exclude=None):
    """Another mark of the employee in the time; ``ended_at`` None — up to now
    and on."""

    from apps.employees.models import WorkPeriod

    others = WorkPeriod.objects.filter(employee=employee).filter(
        Q(ended_at__gt=started_at) | Q(ended_at__isnull=True),
    )
    if ended_at is not None:
        others = others.filter(started_at__lt=ended_at)
    if exclude is not None:
        others = others.exclude(pk=exclude)
    return others.first()


def edit_period(*, partner_id, user, period_id, started_at, ended_at, reason, now=None):
    """Correct when the employee came and went; the reason and what was
    before stay in ``WorkPeriodEdit``."""

    from apps.employees.models import WorkPeriod, WorkPeriodEdit

    now = now or timezone.now()
    _check_corrector(user, partner_id)
    reason = _check_times(started_at, ended_at, reason, now)
    found = WorkPeriod.objects.filter(pk=period_id, partner_id=partner_id).values_list(
        "employee_id", flat=True,
    ).first()
    if found is None:
        raise TimesheetError(_("Отметка не найдена."))
    with transaction.atomic():
        employee = _locked_employee(partner_id, found)
        period = WorkPeriod.objects.select_for_update().get(pk=period_id)
        if ended_at is None and period.ended_at is not None:
            raise TimesheetError(_("Сотрудник уже ушёл — укажите, когда."))
        if _crossing(employee, started_at, ended_at, exclude=period.pk) is not None:
            raise TimesheetError(_("Пересекается с другой отметкой этого сотрудника."))
        WorkPeriodEdit.objects.create(
            partner_id=partner_id, period=period, actor=user if getattr(user, "pk", None) else None,
            started_before=period.started_at, ended_before=period.ended_at,
            started_after=started_at, ended_after=ended_at, reason=reason,
        )
        if period.started_at != started_at:
            period.shift = _shift_at(employee, started_at)
        period.started_at, period.ended_at = started_at, ended_at
        period.save(update_fields=["shift", "started_at", "ended_at", "updated_at"])
        return period


def add_period(*, partner_id, user, employee_id, started_at, ended_at, reason, now=None):
    """A forgotten mark added by a manager, with its reason."""

    from apps.employees.models import WorkPeriod, WorkPeriodEdit

    now = now or timezone.now()
    _check_corrector(user, partner_id)
    if ended_at is None:
        raise TimesheetError(_("Укажите, когда сотрудник ушёл."))
    reason = _check_times(started_at, ended_at, reason, now)
    with transaction.atomic():
        employee = _locked_employee(partner_id, employee_id)
        if _crossing(employee, started_at, ended_at) is not None:
            raise TimesheetError(_("Пересекается с другой отметкой этого сотрудника."))
        period = WorkPeriod.objects.create(
            partner_id=partner_id, employee=employee, shift=_shift_at(employee, started_at),
            started_at=started_at, ended_at=ended_at,
        )
        WorkPeriodEdit.objects.create(
            partner_id=partner_id, period=period, actor=user if getattr(user, "pk", None) else None,
            started_after=started_at, ended_after=ended_at, reason=reason,
        )
        return period


# --- the week -------------------------------------------------------------------------


@dataclass
class SheetRow:
    employee: object
    name: str
    days: list  # seven dicts: {"shifts": [...], "periods": [...]}
    planned: float
    worked: float


def week_sheet(partner, week: date, *, now=None) -> list[SheetRow]:
    """The schedule and the marks of a week, by the day each starts on; an
    open mark counts until now."""

    from apps.employees.models import EmployeeProfile, StaffShift, WorkPeriod

    now = now or timezone.now()
    zone = venue_zone(partner)
    start = datetime.combine(week, time.min, tzinfo=zone)
    end = start + timedelta(days=7)
    shifts: dict = {}
    for shift in StaffShift.objects.filter(partner_id=partner.pk, starts_at__gte=start,
                                           starts_at__lt=end):
        shifts.setdefault(shift.employee_id, []).append(shift)
    periods: dict = {}
    for period in WorkPeriod.objects.filter(
        partner_id=partner.pk, started_at__gte=start, started_at__lt=end,
    ).select_related("shift").prefetch_related("edits").order_by("started_at"):
        periods.setdefault(period.employee_id, []).append(period)
    allowed = late_after(partner.pk)
    rows = []
    for employee in sorted(EmployeeProfile.objects.filter(partner_id=partner.pk)
                           .select_related("user"), key=lambda item: employee_name(item).lower()):
        own_shifts, own_periods = shifts.get(employee.pk, []), periods.get(employee.pk, [])
        if not (employee.is_active and employee.user.is_active) and not (own_shifts or own_periods):
            continue
        days = [{"shifts": [], "periods": []} for _unused in range(7)]
        for shift in own_shifts:
            days[(shift.starts_at.astimezone(zone).date() - week).days]["shifts"].append(shift)
        for period in own_periods:
            period.late = late_minutes(period, allowed)
            days[(period.started_at.astimezone(zone).date() - week).days]["periods"].append(period)
        rows.append(SheetRow(
            employee, employee_name(employee), days,
            round(sum((shift.ends_at - shift.starts_at).total_seconds() / 3600
                      for shift in own_shifts), 2),
            round(sum(hours_of(period, now=now) for period in own_periods), 2),
        ))
    return rows


def status_line(employee, *, now=None) -> str:
    """«На смене с 09:03» for the bot and the screen; "" when not."""

    period = open_period(employee)
    if period is None:
        return ""
    zone = venue_zone(employee.partner)
    local = period.started_at.astimezone(zone)
    today = (now or timezone.now()).astimezone(zone).date()
    when = f"{local:%H:%M}" if local.date() == today else f"{day_label(local, zone)} {local:%H:%M}"
    return _("На смене с {time}", time=when)
