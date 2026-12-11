"""Shifts of the staff (PQ-066, step 1; owner 2026-12-11).

The owner and managers (Admin right «Персонал» to change) set the shifts of
the week in Admin; the employee sees their own in «Рабочий режим» of the
bot and on the staff screen and is reminded of a shift the evening before
(``REMIND_AT`` in the venue's time). The module «Графики сотрудников»
(``module_staff_schedule_enabled``) turns all of it on.

A shift is a day and two times in the venue's time: an end not after the
start is the next day (a night shift, so at most 24 hours), and an
employee's shifts do not overlap. Locks: the employee's ``EmployeeProfile``
(``no_key``) → their ``StaffShift`` rows — two managers cannot put two
overlapping shifts at once.

With the venue setting «Официанты по столам» (PQ-067) a shift also has the
tables and whole halls the waiter serves (``tables``, ``halls``) — the
notifications of a table go to its waiter on shift
(``apps/employees/timesheet.py:only_on_shift``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from core.i18n import N_, _

REMIND_AT = time(18, 0)  # the evening before (owner 2026-12-11: «накануне»)
SHOWN_DAYS = 14  # «Мой график»: today and the next two weeks
WEEKDAYS = (N_("пн"), N_("вт"), N_("ср"), N_("чт"), N_("пт"), N_("сб"), N_("вс"))


class ScheduleError(Exception):
    """The shift cannot be set; the message is for the person."""


def schedule_on(partner_id) -> bool:
    from apps.partners.models import PartnerBotSettings

    return PartnerBotSettings.objects.filter(
        partner_id=partner_id, module_staff_schedule_enabled=True,
    ).exists()


def may_plan_shifts(user, partner_id) -> bool:
    """An active platform admin, or someone of this venue with the right
    «Персонал» to change (the owner, a manager)."""

    from apps.partners.networks import acts_for_partner
    from apps.users.constants import AdminSection

    if user is None or not getattr(user, "is_active", False):
        return False
    if user.is_superuser:
        return True
    if not acts_for_partner(user, partner_id):
        return False
    profile = getattr(user, "admin_access_profile", None)
    return profile is not None and profile.has_section_permission(AdminSection.EMPLOYEES,
                                                                  "change")


def venue_zone(partner) -> ZoneInfo:
    return ZoneInfo(getattr(partner, "timezone", "") or settings.TIME_ZONE)


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def shift_bounds(partner, day: date, start: time, end: time) -> tuple[datetime, datetime]:
    """The day and times in the venue's time; an end not after the start is
    the next day."""

    zone = venue_zone(partner)
    starts = datetime.combine(day, start, tzinfo=zone)
    ends = datetime.combine(day, end, tzinfo=zone)
    if ends <= starts:
        ends += timedelta(days=1)
    return starts, ends


def employee_name(employee) -> str:
    user = employee.user
    return user.get_full_name().strip() or user.username


def day_label(moment: datetime, zone: ZoneInfo) -> str:
    local = moment.astimezone(zone)
    return f"{_(WEEKDAYS[local.weekday()])} {local:%d.%m}"


def time_label(shift, zone: ZoneInfo) -> str:
    return f"{shift.starts_at.astimezone(zone):%H:%M}–{shift.ends_at.astimezone(zone):%H:%M}"


def hours(shift) -> float:
    return (shift.ends_at - shift.starts_at).total_seconds() / 3600


# --- setting shifts ----------------------------------------------------------------------


def _venue(partner_id):
    from apps.partners.models import Partner

    return Partner.objects.get(pk=partner_id)


def _check_planner(user, partner_id) -> None:
    if not may_plan_shifts(user, partner_id):
        raise ScheduleError(_("Смены ставят владелец и менеджер (право «Персонал»)."))
    if not schedule_on(partner_id):
        raise ScheduleError(_("Модуль «Графики сотрудников» выключен."))


def _locked_employee(partner_id, employee_id, *, also=None):
    """The employee the shift is put to, locked and active; ``also`` — the
    one a moved shift had: both are locked by id in one statement, so two
    moves the opposite ways do not deadlock (review 2026-12-11)."""

    from apps.employees.models import EmployeeProfile

    ids = {employee_id} | ({also} if also is not None else set())
    locked = {
        employee.pk: employee
        for employee in EmployeeProfile.objects.select_for_update(no_key=True)
        .filter(pk__in=ids, partner_id=partner_id).select_related("user").order_by("pk")
    }
    employee = next((found for pk, found in locked.items() if str(pk) == str(employee_id)),
                    None)
    if employee is None:
        raise ScheduleError(_("Это сотрудник другого заведения."))
    if not (employee.is_active and employee.user.is_active):
        raise ScheduleError(_("Сотрудник не активен — смену ему не поставить."))
    return employee


def _overlap(employee, starts: datetime, ends: datetime, *, exclude=None):
    from apps.employees.models import StaffShift

    clash = StaffShift.objects.filter(employee=employee, starts_at__lt=ends, ends_at__gt=starts)
    if exclude is not None:
        clash = clash.exclude(pk=exclude)
    return clash.order_by("starts_at").first()


def _venue_places(partner_id, tables, halls) -> tuple[list | None, list | None]:
    """The ids of the tables and halls, all of this venue; ``None`` — not given."""

    from apps.tables.models import Hall, Table

    found = []
    for model, ids in ((Table, tables), (Hall, halls)):
        if ids is None:
            found.append(None)
            continue
        ids = list(dict.fromkeys(ids))
        own = list(model.objects.filter(partner_id=partner_id, pk__in=ids)
                   .values_list("pk", flat=True))
        if len(own) != len(ids):
            raise ScheduleError(_("Стол или зал другого заведения."))
        found.append(own)
    return found[0], found[1]


def save_shift(*, partner_id, user, employee_id, day: date, start: time, end: time,
               note: str = "", shift_id=None, tables=None, halls=None):
    """Put a new shift or change one; the employee's other shifts must not
    overlap it. ``tables`` and ``halls`` — ids of the venue's tables and
    halls the waiter serves (PQ-067); ``None`` keeps those the shift has."""

    from apps.employees.models import StaffShift

    _check_planner(user, partner_id)
    partner = _venue(partner_id)
    starts, ends = shift_bounds(partner, day, start, end)
    note = (note or "").strip()[:120]
    tables, halls = _venue_places(partner_id, tables, halls)
    with transaction.atomic():
        had = None
        if shift_id is not None:
            had = StaffShift.objects.filter(pk=shift_id, partner_id=partner_id).values_list(
                "employee_id", flat=True,
            ).first()
            if had is None:
                raise ScheduleError(_("Смена не найдена."))
        # Moved to another employee: theirs is locked too, both by id.
        employee = _locked_employee(partner_id, employee_id, also=had)
        shift = None
        if shift_id is not None:
            shift = StaffShift.objects.select_for_update().filter(
                pk=shift_id, partner_id=partner_id,
            ).first()
            if shift is None:
                raise ScheduleError(_("Смена не найдена."))
            if shift.employee_id not in (employee.pk, had):
                raise ScheduleError(_("Смену только что изменили — откройте её заново."))
        clash = _overlap(employee, starts, ends, exclude=shift.pk if shift else None)
        if clash is not None:
            zone = venue_zone(partner)
            raise ScheduleError(_("Пересекается со сменой {day} {time}.",
                                  day=day_label(clash.starts_at, zone),
                                  time=time_label(clash, zone)))
        if shift is None:
            shift = StaffShift.objects.create(
                partner_id=partner_id, employee=employee, starts_at=starts, ends_at=ends,
                note=note, created_by=user if getattr(user, "pk", None) else None,
            )
        else:
            moved = shift.starts_at != starts
            shift.employee, shift.starts_at, shift.ends_at = employee, starts, ends
            shift.note = note
            fields = ["employee", "starts_at", "ends_at", "note", "updated_at"]
            if moved:
                shift.reminded_at = None  # a new time is reminded again
                fields.append("reminded_at")
            shift.save(update_fields=fields)
        if tables is not None:
            shift.tables.set(tables)
        if halls is not None:
            shift.halls.set(halls)
        return shift


def delete_shift(*, partner_id, user, shift_id) -> None:
    from apps.employees.models import StaffShift, WorkPeriod

    _check_planner(user, partner_id)
    with transaction.atomic():
        shift = StaffShift.objects.select_for_update().filter(
            pk=shift_id, partner_id=partner_id,
        ).first()
        if shift is None:
            raise ScheduleError(_("Смена не найдена."))
        # Owner 2026-12-11 (review): the marks of a shift keep it — deleted,
        # they would turn «вне графика» and lose the lateness. Checked under
        # the shift's lock: a mark taken meanwhile is seen.
        if WorkPeriod.objects.filter(shift=shift).exists():
            raise ScheduleError(_(
                "По этой смене уже есть отметки в табеле — её нельзя удалить. Поправьте "
                "время смены или отметки в «Табеле»."
            ))
        shift.delete()


def copy_week(*, partner_id, user, week: date) -> tuple[int, int]:
    """The shifts of the week before ``week`` (its Monday) into it, a week
    later; one that would overlap a shift already there, or of an employee
    no longer active, is skipped. Returns (copied, skipped)."""

    from apps.employees.models import StaffShift

    _check_planner(user, partner_id)
    partner = _venue(partner_id)
    zone = venue_zone(partner)
    start = datetime.combine(week - timedelta(days=7), time.min, tzinfo=zone)
    previous = list(StaffShift.objects.filter(
        partner_id=partner_id, starts_at__gte=start, starts_at__lt=start + timedelta(days=7),
    ).order_by("employee_id", "starts_at").prefetch_related("tables", "halls"))
    copied = skipped = 0
    for shift in previous:
        local_start = shift.starts_at.astimezone(zone)
        local_end = shift.ends_at.astimezone(zone)
        try:
            save_shift(partner_id=partner_id, user=user, employee_id=shift.employee_id,
                       day=local_start.date() + timedelta(days=7), start=local_start.time(),
                       end=local_end.time(), note=shift.note,
                       tables=[table.pk for table in shift.tables.all()],
                       halls=[hall.pk for hall in shift.halls.all()])
        except ScheduleError:
            skipped += 1
        else:
            copied += 1
    return copied, skipped


# --- reading ------------------------------------------------------------------------------


def waiters_by_tables(partner_id) -> bool:
    """«Официанты по столам» is on (PQ-067): with the schedule only."""

    from apps.partners.models import PartnerBotSettings

    return PartnerBotSettings.objects.filter(
        partner_id=partner_id, module_staff_schedule_enabled=True, waiters_by_tables=True,
    ).exists()


def places_label(shift) -> str:
    """«№1, №2, Терраса» — the tables, then the halls of a shift."""

    tables = sorted(shift.tables.all(), key=lambda table: table.number)
    halls = sorted(shift.halls.all(), key=lambda hall: (hall.sort_order, hall.name))
    return ", ".join([f"№{table.number}" for table in tables] + [hall.name for hall in halls])


@dataclass
class GridRow:
    employee: object
    name: str
    days: list  # seven lists of shifts
    hours: float


def week_grid(partner, week: date) -> list[GridRow]:
    """The venue's active employees and their shifts of the week, by the day
    a shift starts on."""

    from apps.employees.models import EmployeeProfile, StaffShift

    zone = venue_zone(partner)
    start = datetime.combine(week, time.min, tzinfo=zone)
    shifts = StaffShift.objects.filter(
        partner_id=partner.pk, starts_at__gte=start, starts_at__lt=start + timedelta(days=7),
    ).order_by("starts_at").prefetch_related("tables", "halls")
    by_employee: dict = {}
    for shift in shifts:
        by_employee.setdefault(shift.employee_id, []).append(shift)
    employees = EmployeeProfile.objects.filter(partner_id=partner.pk).select_related("user")
    rows = []
    for employee in sorted(employees, key=lambda item: employee_name(item).lower()):
        own = by_employee.get(employee.pk, [])
        if not (employee.is_active and employee.user.is_active) and not own:
            continue
        days = [[] for _unused in range(7)]
        for shift in own:
            days[(shift.starts_at.astimezone(zone).date() - week).days].append(shift)
        rows.append(GridRow(employee, employee_name(employee), days,
                            round(sum(hours(shift) for shift in own), 2)))
    return rows


def upcoming_shifts(employee, *, now=None, days: int = SHOWN_DAYS) -> list:
    """The employee's shifts not over yet, for the next ``days`` days."""

    from apps.employees.models import StaffShift

    now = now or timezone.now()
    return list(StaffShift.objects.filter(
        employee=employee, ends_at__gt=now, starts_at__lt=now + timedelta(days=days),
    ).order_by("starts_at").prefetch_related("tables", "halls"))


def shift_lines(employee, *, now=None) -> list[dict]:
    """«Мой график» for the bot and the staff screen."""

    zone = venue_zone(employee.partner)
    now = now or timezone.now()
    by_tables = waiters_by_tables(employee.partner_id)
    lines = []
    for shift in upcoming_shifts(employee, now=now):
        places = places_label(shift) if by_tables else ""
        lines.append({
            "day": day_label(shift.starts_at, zone),
            "time": time_label(shift, zone),
            "note": shift.note,
            "tables": _("Столы: {places}", places=places) if places else "",
            "now": shift.starts_at <= now < shift.ends_at,
        })
    return lines


# --- the reminder ------------------------------------------------------------------------


def remind_due_shifts(*, now=None) -> int:
    """Remind employees of a shift the evening before (``REMIND_AT`` the day
    before, in the venue's time), once each: a shift is claimed by
    ``reminded_at`` before its message is queued. A shift put later than
    that is reminded at the next run, until it starts."""

    from apps.employees.models import StaffShift
    from apps.partners.models import PartnerBotSettings

    now = now or timezone.now()
    partners = list(PartnerBotSettings.objects.filter(
        module_staff_schedule_enabled=True,
    ).values_list("partner_id", flat=True))
    if not partners:
        return 0
    due = StaffShift.objects.filter(
        partner_id__in=partners, reminded_at__isnull=True,
        starts_at__gt=now, starts_at__lte=now + timedelta(days=2),
    ).select_related("partner").order_by("starts_at")
    reminded = 0
    for shift in due:
        zone = venue_zone(shift.partner)
        day_before = shift.starts_at.astimezone(zone).date() - timedelta(days=1)
        if now < datetime.combine(day_before, REMIND_AT, tzinfo=zone):
            continue
        with transaction.atomic():
            claimed = StaffShift.objects.filter(
                pk=shift.pk, reminded_at__isnull=True,
            ).update(reminded_at=now)
            if claimed:
                _send_reminder(shift.pk, now)
                reminded += 1
    return reminded


def _send_reminder(shift_id, now) -> None:
    from apps.employees.models import StaffShift
    from apps.notifications.models import StaffNotification
    from apps.notifications.services import deliver_staff_notification
    from apps.partners.languages import speaking_to_employee

    shift = StaffShift.objects.select_related(
        "partner", "employee", "employee__user", "employee__telegram_account",
    ).get(pk=shift_id)
    employee = shift.employee
    if not (employee.is_active and employee.user.is_active and employee.telegram_account_id
            and employee.bot_notifications_enabled):
        return
    zone = venue_zone(shift.partner)
    local = shift.starts_at.astimezone(zone)
    with speaking_to_employee(employee):
        today = now.astimezone(zone).date()  # the reminder's time, not the clock
        when = _("Сегодня") if local.date() == today else _("Завтра")
        notification = StaffNotification.objects.create(
            partner_id=shift.partner_id,
            employee=employee,
            category=StaffNotification.Category.SCHEDULE,
            title=_("Смена"),
            message=_("{when}, {day}, ваша смена {time}{note}.", when=when,
                      day=day_label(shift.starts_at, zone), time=time_label(shift, zone),
                      note=f" · {shift.note}" if shift.note else ""),
        )
    deliver_staff_notification(notification)  # queued after the commit
