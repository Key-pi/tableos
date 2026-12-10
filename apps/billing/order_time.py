"""When a pickup or delivery order is wanted (PQ-063, step 1; owner
2026-12-09, docs/architecture/DELIVERY.md, PICKUP.md).

The guest picks «Как можно скорее» — while the module is open — or a day
and a time within the module's hours (``OpeningHours``, its own or the
common ones). What the guest may pick is the module's settings
(``PartnerBotSettings.<pickup|delivery>_*``):

- ``time_choice`` — whether a time may be chosen at all;
- ``time_step`` — times are its multiples from midnight (15 minutes: 12:00,
  12:15…);
- ``lead_minutes`` — the first time is not sooner than this from now, the
  time to cook (or to cook and drive);
- ``days_ahead`` — 0 is today only, 1 today and tomorrow…;
- ``when_closed`` — while closed, a time after opening may be ordered;
  otherwise nothing is.

A time travels as its code: ``YYMMDDHHMM`` in the venue's local time (short
enough for a Telegram button); ``ASAP`` (``now``) is «как можно скорее». A
code is checked again when the order is placed: the list may have moved on.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone

from apps.partners.models import Partner, PartnerBotSettings
from apps.partners.opening_hours import intervals_for, is_open_at
from core.i18n import N_, _

ASAP = "now"
SLOT_RE = re.compile(r"^\d{10}$")
WEEKDAYS = (N_("Пн"), N_("Вт"), N_("Ср"), N_("Чт"), N_("Пт"), N_("Сб"), N_("Вс"))


@dataclass(frozen=True)
class TimeRules:
    choice: bool
    step: int
    lead: int
    days_ahead: int
    when_closed: bool


# The model's defaults, for a venue that has no settings row.
DEFAULT_RULES = {
    "pickup": TimeRules(choice=True, step=15, lead=20, days_ahead=1, when_closed=False),
    "delivery": TimeRules(choice=True, step=15, lead=60, days_ahead=1, when_closed=False),
}


@dataclass(frozen=True)
class TimeOptions:
    asap: bool
    # ((day, (moment, …)), …): each day that has a time, in order.
    days: tuple[tuple[date, tuple[datetime, ...]], ...] = ()

    def codes(self, partner: Partner) -> tuple[str, ...]:
        codes = (ASAP,) if self.asap else ()
        return codes + tuple(
            slot_code(partner, moment) for _day, moments in self.days for moment in moments
        )


def time_rules(partner: Partner, channel: str) -> TimeRules:
    settings = PartnerBotSettings.objects.filter(partner=partner).first()
    if settings is None or channel not in DEFAULT_RULES:
        return DEFAULT_RULES.get(channel, DEFAULT_RULES["pickup"])
    return TimeRules(
        choice=getattr(settings, f"{channel}_time_choice"),
        step=getattr(settings, f"{channel}_time_step"),
        lead=getattr(settings, f"{channel}_lead_minutes"),
        days_ahead=getattr(settings, f"{channel}_days_ahead"),
        when_closed=getattr(settings, f"{channel}_when_closed"),
    )


def _zone(partner: Partner) -> ZoneInfo:
    return ZoneInfo(partner.timezone)


def time_options(
    partner: Partner, channel: str, now: datetime | None = None, *, lead: int | None = None
) -> TimeOptions:
    """What the guest may pick now: «как можно скорее» and the times by day.
    ``lead`` replaces the module's: a delivery zone's time (PQ-063, step 2)."""

    now = now or timezone.now()
    rules = time_rules(partner, channel)
    if lead is not None:
        rules = replace(rules, lead=lead)
    intervals = intervals_for(partner, channel)
    open_now = is_open_at(partner, now, intervals=intervals)
    if not (rules.choice and (open_now or rules.when_closed)):
        return TimeOptions(asap=open_now)
    zone = _zone(partner)
    earliest = now + timedelta(minutes=rules.lead)
    today = now.astimezone(zone).date()
    step = max(rules.step, 1)
    days = []
    for offset in range(rules.days_ahead + 1):
        day = today + timedelta(days=offset)
        moments = tuple(
            moment
            for minute in range(0, 24 * 60, step)
            if (moment := datetime(day.year, day.month, day.day, minute // 60, minute % 60,
                                   tzinfo=zone)) >= earliest
            and is_open_at(partner, moment, intervals=intervals)
        )
        if moments:
            days.append((day, moments))
    return TimeOptions(asap=open_now, days=tuple(days))


def slot_code(partner: Partner, moment: datetime) -> str:
    return moment.astimezone(_zone(partner)).strftime("%y%m%d%H%M")


def slot_moment(partner: Partner, code: str) -> datetime | None:
    """The moment of a time's code; None for anything else (``now`` too)."""

    if not SLOT_RE.fullmatch(code or ""):
        return None
    try:
        local = datetime.strptime(code, "%y%m%d%H%M")
    except ValueError:
        return None
    return local.replace(tzinfo=_zone(partner))


def day_label(partner: Partner, day: date, now: datetime | None = None) -> str:
    today = (now or timezone.now()).astimezone(_zone(partner)).date()
    if day == today:
        return _("Сегодня")
    if day == today + timedelta(days=1):
        return _("Завтра")
    return f"{_(WEEKDAYS[day.weekday()])} {day:%d.%m}"


def slot_label(partner: Partner, code: str, now: datetime | None = None) -> str:
    """«Как можно скорее», «Сегодня, 14:30», «Завтра, 10:00», «Сб 24.10, 10:00»."""

    moment = slot_moment(partner, code)
    if moment is None:
        return _("Как можно скорее")
    return f"{day_label(partner, moment.date(), now)}, {moment:%H:%M}"


def moment_label(partner: Partner, moment: datetime, now: datetime | None = None) -> str:
    """For staff, the register and the guest's history, read later too: the
    time today, the date added on another day — never «завтра»."""

    local = moment.astimezone(_zone(partner))
    today = (now or timezone.now()).astimezone(_zone(partner)).date()
    if local.date() == today:
        return _("к {time}", time=f"{local:%H:%M}")
    return _("к {time}, {day}", time=f"{local:%H:%M}",
             day=f"{_(WEEKDAYS[local.weekday()]).lower()} {local:%d.%m}")
