"""The timesheet (PQ-066, step 2; owner 2026-12-11): «Начать смену» and
«Закончить смену» in the bot and on the staff screen; a mark belongs to the
shift it falls in or is «вне графика»; «опоздал» — by the venue's own
minutes; a forgotten end is reminded an hour after the shift and closed by
itself four hours after it; a manager corrects or adds a mark with a
reason and the history stays."""

import threading
import time as clock
from concurrent.futures import ThreadPoolExecutor
from datetime import time, timedelta
from unittest import mock, skipUnless

from django.db import close_old_connections, connection
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from apps.employees import timesheet
from apps.employees.models import WorkPeriod, WorkPeriodEdit
from apps.employees.timesheet import (
    TimesheetError,
    add_period,
    clock_in,
    clock_message,
    clock_out,
    close_forgotten_periods,
    edit_period,
    late_minutes,
    status_line,
    week_sheet,
)
from apps.notifications.models import StaffNotification
from apps.partners.models import PartnerBotSettings
from apps.users.constants import AdminAccessPreset
from tests.apps.employees.test_schedule import (
    KYIV,
    MONDAY,
    ScheduleFixture,
    at,
    schedule_module,
    worker,
)
from tests.apps.users.test_admin_navigation import admin_user
from tests.webapp.test_guest_api import make_venue

TUESDAY = MONDAY + timedelta(days=1)


class TimesheetFixture(ScheduleFixture):
    def setUp(self):
        super().setUp()
        self.shift = self.put(self.anna, MONDAY, time(9), time(18))

    def come(self, employee, moment):
        return clock_in(partner_id=self.partner.id, employee_id=employee.pk, now=moment)

    def leave(self, employee, moment):
        return clock_out(partner_id=self.partner.id, employee_id=employee.pk, now=moment)


class ClockTests(TimesheetFixture):
    def test_a_mark_belongs_to_its_shift(self):
        period = self.come(self.anna, at(MONDAY, 8, 10))  # within an hour before
        self.assertEqual(period.shift, self.shift)
        self.assertEqual(late_minutes(period, 5), 0)
        self.leave(self.anna, at(MONDAY, 18, 2))
        period.refresh_from_db()
        self.assertEqual(period.ended_at, at(MONDAY, 18, 2))
        early = self.come(self.anna, at(MONDAY, 7, 50))  # more than an hour before: none
        self.assertIsNone(early.shift)

    def test_after_the_shift_ends_it_is_off_the_schedule(self):
        self.assertIsNone(self.come(self.anna, at(MONDAY, 18, 30)).shift)

    def test_late_by_the_venue_minutes(self):
        period = self.come(self.anna, at(MONDAY, 9, 7))
        self.assertEqual(late_minutes(period, 5), 7)
        self.assertEqual(late_minutes(period, 7), 0)
        self.assertEqual(late_minutes(period, 0), 7)
        self.assertIn("7", clock_message(period, started=True))

    def test_without_a_shift_it_is_off_the_schedule(self):
        period = self.come(self.bohdan, at(MONDAY, 12))
        self.assertIsNone(period.shift)
        self.assertIn("вне графика", clock_message(period, started=True))

    def test_one_open_mark_and_no_end_without_a_start(self):
        self.come(self.anna, at(MONDAY, 9))
        with self.assertRaises(TimesheetError):
            self.come(self.anna, at(MONDAY, 10))
        with self.assertRaises(TimesheetError):
            self.leave(self.bohdan, at(MONDAY, 10))
        self.assertTrue(status_line(self.anna, now=at(MONDAY, 10)).endswith("09:00"))
        self.assertEqual(status_line(self.bohdan), "")

    def test_the_module_another_venue_and_inactive(self):
        other = make_venue("Clock elsewhere")
        schedule_module(other)
        with self.assertRaises(TimesheetError):
            clock_in(partner_id=other.id, employee_id=self.anna.pk, now=at(MONDAY, 9))
        self.bohdan.is_active = False
        self.bohdan.save()
        with self.assertRaises(TimesheetError):
            self.come(self.bohdan, at(MONDAY, 9))
        schedule_module(self.partner, on=False)
        with self.assertRaises(TimesheetError):
            self.come(self.anna, at(MONDAY, 9))
        self.assertFalse(WorkPeriod.objects.exists())


class ForgottenEndTests(TimesheetFixture):
    def test_reminded_then_closed_at_the_shift_end(self):
        period = self.come(self.anna, at(MONDAY, 9))
        self.assertEqual(close_forgotten_periods(now=at(MONDAY, 18, 59)), (0, 0))
        self.assertEqual(close_forgotten_periods(now=at(MONDAY, 19)), (1, 0))
        self.assertEqual(close_forgotten_periods(now=at(MONDAY, 20)), (0, 0))  # once
        self.assertEqual(close_forgotten_periods(now=at(MONDAY, 21, 59)), (0, 0))
        self.assertEqual(close_forgotten_periods(now=at(MONDAY, 22)), (0, 1))
        period.refresh_from_db()
        self.assertEqual((period.ended_at, period.auto_closed), (at(MONDAY, 18), True))
        self.assertEqual(StaffNotification.objects.filter(employee=self.anna).count(), 2)

    def test_off_the_schedule_after_twelve_and_sixteen_hours(self):
        period = self.come(self.bohdan, at(MONDAY, 10))
        self.assertEqual(close_forgotten_periods(now=at(MONDAY, 21, 59)), (0, 0))
        self.assertEqual(close_forgotten_periods(now=at(MONDAY, 22)), (1, 0))
        self.assertEqual(close_forgotten_periods(now=at(TUESDAY, 2)), (0, 1))
        period.refresh_from_db()
        self.assertEqual(period.ended_at, at(MONDAY, 22))

    def test_an_end_pressed_meanwhile_wins(self):
        period = self.come(self.anna, at(MONDAY, 9))
        real = timesheet._deadlines

        def pressed_first(found):
            self.leave(self.anna, at(MONDAY, 21))  # the list was read before
            return real(found)

        with mock.patch.object(timesheet, "_deadlines", side_effect=pressed_first):
            self.assertEqual(close_forgotten_periods(now=at(MONDAY, 22)), (0, 0))
        period.refresh_from_db()
        self.assertEqual((period.ended_at, period.auto_closed), (at(MONDAY, 21), False))

    def test_a_reminder_sent_meanwhile_is_not_repeated(self):
        period = self.come(self.anna, at(MONDAY, 9))
        real = timesheet._deadlines

        def reminded_first(found):
            # Another worker reminded after the list was read.
            WorkPeriod.objects.filter(pk=period.pk).update(end_reminded_at=at(MONDAY, 19))
            return real(found)

        with mock.patch.object(timesheet, "_deadlines", side_effect=reminded_first):
            self.assertEqual(close_forgotten_periods(now=at(MONDAY, 19, 5)), (0, 0))
        self.assertFalse(StaffNotification.objects.filter(employee=self.anna).exists())

    def test_not_without_the_module(self):
        self.come(self.anna, at(MONDAY, 9))
        schedule_module(self.partner, on=False)
        self.assertEqual(close_forgotten_periods(now=at(TUESDAY, 9)), (0, 0))


class CorrectionTests(TimesheetFixture):
    def test_a_correction_keeps_its_history(self):
        period = self.come(self.anna, at(MONDAY, 9, 20))
        self.leave(self.anna, at(MONDAY, 18))
        edit_period(partner_id=self.partner.id, user=self.manager, period_id=period.pk,
                    started_at=at(MONDAY, 9), ended_at=at(MONDAY, 18), reason="забыла отметиться",
                    now=at(TUESDAY, 9))
        period.refresh_from_db()
        self.assertEqual(period.started_at, at(MONDAY, 9))
        edit = WorkPeriodEdit.objects.get()
        self.assertEqual((edit.started_before, edit.started_after, edit.actor, edit.reason),
                         (at(MONDAY, 9, 20), at(MONDAY, 9), self.manager, "забыла отметиться"))

    def test_what_a_correction_needs(self):
        period = self.come(self.anna, at(MONDAY, 9))
        other = self.come(self.bohdan, at(MONDAY, 9))
        self.leave(self.bohdan, at(MONDAY, 12))
        cashier = admin_user(self.partner, "ts_cashier", AdminAccessPreset.CASHIER)
        cases = [
            dict(user=cashier, reason="так"),
            dict(reason=" "),
            dict(started_at=at(MONDAY, 18), ended_at=at(MONDAY, 9)),
            dict(ended_at=at(TUESDAY, 23)),  # in the future
            dict(started_at=at(TUESDAY, 9), ended_at=at(TUESDAY, 13)),  # future, short
            dict(ended_at=at(TUESDAY, 10)),  # longer than 24 hours
        ]
        for case in cases:
            kwargs = dict(partner_id=self.partner.id, user=self.manager, period_id=period.pk,
                          started_at=at(MONDAY, 9), ended_at=at(MONDAY, 18), reason="так",
                          now=at(TUESDAY, 12))
            kwargs.update(case)
            with self.subTest(case=case), self.assertRaises(TimesheetError):
                edit_period(**kwargs)
        later = self.come(self.bohdan, at(MONDAY, 13))
        self.leave(self.bohdan, at(MONDAY, 16))
        with self.assertRaises(TimesheetError):  # crosses the other mark
            edit_period(partner_id=self.partner.id, user=self.manager, period_id=later.pk,
                        started_at=at(MONDAY, 11), ended_at=at(MONDAY, 16), reason="так",
                        now=at(TUESDAY, 12))
        self.assertFalse(WorkPeriodEdit.objects.exists())
        self.assertIsNotNone(other.pk)

    def test_a_forgotten_mark_added_and_an_open_one_closed(self):
        added = add_period(partner_id=self.partner.id, user=self.owner, employee_id=self.anna.pk,
                           started_at=at(MONDAY, 9), ended_at=at(MONDAY, 18),
                           reason="телефон сел", now=at(TUESDAY, 9))
        self.assertEqual(added.shift, self.shift)
        self.assertEqual(WorkPeriodEdit.objects.get().started_before, None)
        with self.assertRaises(TimesheetError):
            add_period(partner_id=self.partner.id, user=self.owner, employee_id=self.anna.pk,
                       started_at=at(MONDAY, 17), ended_at=at(MONDAY, 20), reason="так",
                       now=at(TUESDAY, 9))
        open_one = self.come(self.bohdan, at(TUESDAY, 9))
        edit_period(partner_id=self.partner.id, user=self.owner, period_id=open_one.pk,
                    started_at=at(TUESDAY, 9), ended_at=at(TUESDAY, 11), reason="ушёл раньше",
                    now=at(TUESDAY, 12))
        open_one.refresh_from_db()
        self.assertEqual(open_one.ended_at, at(TUESDAY, 11))

    def test_an_open_mark_corrected_stays_open(self):
        # Review 2026-12-11: the start of a mark still open could not be put
        # right without closing it.
        period = self.come(self.anna, at(MONDAY, 9, 40))
        edit_period(partner_id=self.partner.id, user=self.manager, period_id=period.pk,
                    started_at=at(MONDAY, 9), ended_at=None, reason="пришла вовремя",
                    now=at(MONDAY, 12))
        period.refresh_from_db()
        self.assertEqual((period.started_at, period.ended_at), (at(MONDAY, 9), None))
        self.assertEqual(period.shift, self.shift)
        edit = WorkPeriodEdit.objects.get()
        self.assertEqual((edit.ended_before, edit.ended_after), (None, None))
        with self.assertRaises(TimesheetError):  # a start in the future
            edit_period(partner_id=self.partner.id, user=self.manager, period_id=period.pk,
                        started_at=at(MONDAY, 13), ended_at=None, reason="так",
                        now=at(MONDAY, 12))
        # The employee left meanwhile: a closed mark is not opened again.
        self.leave(self.anna, at(MONDAY, 12, 5))
        with self.assertRaises(TimesheetError) as caught:
            edit_period(partner_id=self.partner.id, user=self.manager, period_id=period.pk,
                        started_at=at(MONDAY, 9), ended_at=None, reason="так",
                        now=at(MONDAY, 12, 10))
        self.assertIn("ушёл", str(caught.exception))
        period.refresh_from_db()
        self.assertEqual(period.ended_at, at(MONDAY, 12, 5))
        # A new mark always has its end.
        with self.assertRaises(TimesheetError):
            add_period(partner_id=self.partner.id, user=self.owner, employee_id=self.bohdan.pk,
                       started_at=at(MONDAY, 9), ended_at=None, reason="так",
                       now=at(MONDAY, 12))

    def test_an_open_mark_does_not_cross_another(self):
        # An open mark runs from its start on: a mark after the new start —
        # even one that began later than it — is crossed.
        earlier = self.come(self.anna, at(MONDAY, 8))
        self.leave(self.anna, at(MONDAY, 8, 30))
        period = self.come(self.anna, at(MONDAY, 9))
        with self.assertRaises(TimesheetError):
            edit_period(partner_id=self.partner.id, user=self.manager, period_id=period.pk,
                        started_at=at(MONDAY, 7, 30), ended_at=None, reason="так",
                        now=at(MONDAY, 12))
        period.refresh_from_db()
        self.assertEqual(period.started_at, at(MONDAY, 9))
        self.assertIsNotNone(earlier.pk)

    def test_a_new_start_finds_its_shift(self):
        period = self.come(self.anna, at(MONDAY, 7))  # off the schedule
        self.leave(self.anna, at(MONDAY, 8))
        edit_period(partner_id=self.partner.id, user=self.owner, period_id=period.pk,
                    started_at=at(MONDAY, 9), ended_at=at(MONDAY, 17), reason="время",
                    now=at(TUESDAY, 9))
        period.refresh_from_db()
        self.assertEqual(period.shift, self.shift)


class SheetTests(TimesheetFixture):
    def test_the_week(self):
        PartnerBotSettings.objects.filter(partner=self.partner).update(late_after_minutes=10)
        self.come(self.anna, at(MONDAY, 9, 12))
        self.leave(self.anna, at(MONDAY, 18, 12))
        self.come(self.bohdan, at(MONDAY, 12))
        rows = {row.name: row for row in week_sheet(self.partner, MONDAY, now=at(MONDAY, 15))}
        anna = rows["Anna"]
        self.assertEqual((anna.planned, anna.worked), (9, 9))
        self.assertEqual(anna.days[0]["periods"][0].late, 12)
        self.assertEqual((rows["Bohdan"].planned, rows["Bohdan"].worked), (0, 3))


class TimesheetAdminTests(TimesheetFixture):
    # Admin checks «not in the future» against the real clock: a past week.
    PAST = MONDAY - timedelta(days=14)

    def setUp(self):
        super().setUp()
        self.client.force_login(self.manager)
        self.sheet = reverse("admin:employees_workperiod_changelist")
        self.put(self.anna, self.PAST, time(9), time(18))

    def test_the_week_a_correction_and_a_new_mark(self):
        past, day = self.PAST, self.PAST.isoformat()
        period = self.come(self.anna, at(past, 9, 20))
        self.leave(self.anna, at(past, 18))
        self.come(self.bohdan, at(past, 12))
        page = self.client.get(self.sheet, {"week": day})
        self.assertContains(page, "опоздал на 20 мин")
        self.assertContains(page, "вне графика")
        self.assertContains(page, "план 09:00–18:00")
        change = reverse("admin:employees_workperiod_change", args=[period.pk])
        self.client.post(change, {"started": f"{day}T09:00", "ended": f"{day}T18:00",
                                  "reason": "автобус"})
        period.refresh_from_db()
        self.assertEqual(period.started_at, at(past, 9))
        self.assertContains(self.client.get(change), "автобус")
        self.assertContains(self.client.get(self.sheet, {"week": day}), "исправлено")
        add = reverse("admin:employees_workperiod_add")
        refused = self.client.post(add, {"employee": self.anna.pk, "started": f"{day}T17:00",
                                         "ended": f"{day}T19:00", "reason": "так"})
        self.assertContains(refused, "Пересекается")
        next_day = (past + timedelta(days=1)).isoformat()
        self.client.post(add, {"employee": self.anna.pk, "started": f"{next_day}T09:00",
                               "ended": f"{next_day}T12:00", "reason": "без телефона"})
        self.assertEqual(WorkPeriod.objects.filter(employee=self.anna).count(), 2)

    def test_an_open_mark_in_admin(self):
        period = self.come(self.anna, timezone.now() - timedelta(hours=2))
        change = reverse("admin:employees_workperiod_change", args=[period.pk])
        started = (timezone.now() - timedelta(hours=3)).astimezone(KYIV)
        response = self.client.post(change, {"started": f"{started:%Y-%m-%dT%H:%M}",
                                              "ended": "", "reason": "раньше пришла"})
        self.assertEqual(response.status_code, 302)
        period.refresh_from_db()
        self.assertIsNone(period.ended_at)
        self.assertEqual(period.started_at.astimezone(KYIV).replace(second=0, microsecond=0),
                         started.replace(second=0, microsecond=0))
        add = reverse("admin:employees_workperiod_add")
        refused = self.client.post(add, {"employee": self.bohdan.pk,
                                         "started": f"{started:%Y-%m-%dT%H:%M}", "ended": "",
                                         "reason": "так"})
        self.assertContains(refused, "Укажите, когда сотрудник ушёл")

    def test_who_sees_it(self):
        cashier = admin_user(self.partner, "ts_cashier2", AdminAccessPreset.CASHIER)
        self.client.force_login(cashier)
        self.assertEqual(self.client.get(self.sheet).status_code, 403)
        other = make_venue("Sheet elsewhere")
        schedule_module(other)
        theirs = clock_in(partner_id=other.id, employee_id=worker(other, "o_sheet").pk,
                          now=at(MONDAY, 9))
        self.client.force_login(self.manager)
        page = reverse("admin:employees_workperiod_change", args=[theirs.pk])
        self.assertEqual(self.client.get(page).status_code, 404)
        self.client.post(page, {"started": "2026-12-14T08:00", "ended": "2026-12-14T09:00",
                                "reason": "так"})
        theirs.refresh_from_db()
        self.assertIsNone(theirs.ended_at)


@skipUnless(connection.vendor == "postgresql", "нужны построчные блокировки")
class ClockLockTests(TransactionTestCase):
    """Two presses of «Начать смену» at once: one mark, the other is told the
    shift is already begun (the employee's row is locked first)."""

    def setUp(self):
        self.partner = make_venue("Clock locks")
        schedule_module(self.partner)
        self.anna = worker(self.partner, "anna_clock")

    def test_one_mark(self):
        result = {}
        started = threading.Event()
        real = timesheet._shift_at

        def slow(employee, moment):
            found = real(employee, moment)
            if not started.is_set():
                started.set()
                clock.sleep(0.7)
            return found

        def second():
            close_old_connections()
            try:
                clock_in(partner_id=self.partner.id, employee_id=self.anna.pk)
            except TimesheetError as exc:
                result["error"] = str(exc)
            except Exception as exc:  # a broken lock shows as the database refusing
                result["crash"] = repr(exc)
            finally:
                close_old_connections()

        with mock.patch.object(timesheet, "_shift_at", side_effect=slow), \
                ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(second)
            started.wait(5)
            other = executor.submit(second)
            first.result(timeout=20)
            other.result(timeout=20)
        self.assertNotIn("crash", result)
        self.assertIn("error", result)
        self.assertEqual(WorkPeriod.objects.count(), 1)
