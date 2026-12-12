"""Shifts of the staff (PQ-066, step 1; owner 2026-12-11): the owner and
managers set them in Admin a week at a time (a copy of last week too); an
employee's shifts never overlap; a night shift ends the next day; the
employee is reminded the evening before, once. The module «Графики
сотрудников» turns it on."""

import threading
import time as clock
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from unittest import mock, skipUnless
from zoneinfo import ZoneInfo

from django.db import close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from apps.employees import schedule
from apps.employees.models import EmployeeProfile, StaffShift, WorkPeriod
from apps.employees.schedule import (
    ScheduleError,
    copy_week,
    delete_shift,
    remind_due_shifts,
    save_shift,
    shift_lines,
    week_grid,
    week_start,
)
from apps.notifications.models import StaffNotification
from apps.partners.models import PartnerBotSettings
from apps.users.constants import AdminAccessPreset
from apps.users.models import TelegramAccount, User
from tests.apps.users.test_admin_navigation import admin_user
from tests.webapp.test_guest_api import make_venue

KYIV = ZoneInfo("Europe/Kyiv")
MONDAY = date(2026, 12, 14)


def schedule_module(partner, on=True):
    PartnerBotSettings.objects.filter(partner=partner).update(module_staff_schedule_enabled=on)


def worker(partner, username, telegram_id=None, role=User.Role.WAITER):
    user = User.objects.create_user(username=username, password="x", partner=partner, role=role,
                                    first_name=username.title())
    account = (TelegramAccount.objects.create(telegram_id=telegram_id)
               if telegram_id else None)
    return EmployeeProfile.objects.create(partner=partner, user=user, telegram_account=account)


def at(day, hour, minute=0):
    return datetime.combine(day, time(hour, minute), tzinfo=KYIV)


class ScheduleFixture(TestCase):
    def setUp(self):
        self.partner = make_venue("Shifts")
        schedule_module(self.partner)
        self.owner = admin_user(self.partner, "shift_owner", AdminAccessPreset.OWNER, owner=True)
        self.manager = admin_user(self.partner, "shift_manager", AdminAccessPreset.MANAGER)
        self.anna = worker(self.partner, "anna", 7720001)
        self.bohdan = worker(self.partner, "bohdan", 7720002)

    def put(self, employee, day, start, end, user=None, **kwargs):
        return save_shift(partner_id=self.partner.id, user=user or self.owner,
                          employee_id=employee.pk, day=day, start=start, end=end, **kwargs)


class ShiftTests(ScheduleFixture):
    def test_a_day_and_two_times_of_the_venue(self):
        shift = self.put(self.anna, MONDAY, time(9), time(18), note="бар")
        self.assertEqual((shift.starts_at, shift.ends_at), (at(MONDAY, 9), at(MONDAY, 18)))
        self.assertEqual((shift.note, shift.created_by), ("бар", self.owner))

    def test_a_night_shift_ends_the_next_day(self):
        shift = self.put(self.anna, MONDAY, time(20), time(4))
        self.assertEqual(shift.ends_at, at(MONDAY + timedelta(days=1), 4))
        whole_day = self.put(self.bohdan, MONDAY, time(8), time(8))
        self.assertEqual(whole_day.ends_at - whole_day.starts_at, timedelta(hours=24))

    def test_shifts_of_one_employee_do_not_overlap(self):
        first = self.put(self.anna, MONDAY, time(9), time(15))
        with self.assertRaises(ScheduleError):
            self.put(self.anna, MONDAY, time(14), time(20))
        self.put(self.anna, MONDAY, time(15), time(20))  # back to back is fine
        self.put(self.bohdan, MONDAY, time(9), time(15))  # another employee is fine
        self.put(self.anna, MONDAY, time(8), time(14), shift_id=first.pk)  # itself is fine
        self.assertEqual(StaffShift.objects.count(), 3)

    def test_a_new_time_is_reminded_again(self):
        shift = self.put(self.anna, MONDAY, time(9), time(15))
        StaffShift.objects.filter(pk=shift.pk).update(reminded_at=at(MONDAY, 1))
        self.put(self.anna, MONDAY, time(9), time(15), note="каса", shift_id=shift.pk)
        shift.refresh_from_db()
        self.assertIsNotNone(shift.reminded_at)
        self.put(self.anna, MONDAY, time(10), time(15), shift_id=shift.pk)
        shift.refresh_from_db()
        self.assertIsNone(shift.reminded_at)

    def test_who_may_set_shifts(self):
        cashier = admin_user(self.partner, "shift_cashier", AdminAccessPreset.CASHIER)
        other = make_venue("Elsewhere")
        schedule_module(other)
        stranger = admin_user(other, "shift_stranger", AdminAccessPreset.OWNER, owner=True)
        for user in (cashier, stranger):
            with self.subTest(user=user.username), self.assertRaises(ScheduleError):
                self.put(self.anna, MONDAY, time(9), time(15), user=user)
        self.put(self.anna, MONDAY, time(9), time(15), user=self.manager)
        stranger_worker = worker(other, "stranger_worker")
        with self.assertRaises(ScheduleError):
            self.put(stranger_worker, MONDAY, time(9), time(15))
        self.assertEqual(StaffShift.objects.count(), 1)

    def test_an_inactive_employee_and_the_module_off(self):
        self.anna.is_active = False
        self.anna.save()
        with self.assertRaises(ScheduleError):
            self.put(self.anna, MONDAY, time(9), time(15))
        schedule_module(self.partner, on=False)
        with self.assertRaises(ScheduleError):
            self.put(self.bohdan, MONDAY, time(9), time(15))

    def test_delete(self):
        shift = self.put(self.anna, MONDAY, time(9), time(15))
        cashier = admin_user(self.partner, "shift_cashier2", AdminAccessPreset.CASHIER)
        with self.assertRaises(ScheduleError):
            delete_shift(partner_id=self.partner.id, user=cashier, shift_id=shift.pk)
        delete_shift(partner_id=self.partner.id, user=self.manager, shift_id=shift.pk)
        self.assertFalse(StaffShift.objects.exists())

    def test_a_shift_with_marks_is_not_deleted(self):
        # Owner 2026-12-11 (review): deleting it turned its marks «вне графика»
        # and the lateness was gone from the timesheet.
        shift = self.put(self.anna, MONDAY, time(9), time(15))
        mark = WorkPeriod.objects.create(partner=self.partner, employee=self.anna, shift=shift,
                                         started_at=at(MONDAY, 9, 10),
                                         ended_at=at(MONDAY, 15))
        with self.assertRaises(ScheduleError) as caught:
            delete_shift(partner_id=self.partner.id, user=self.owner, shift_id=shift.pk)
        self.assertIn("отметки", str(caught.exception))
        mark.refresh_from_db()
        self.assertEqual(mark.shift, shift)
        # Another shift of the day without marks goes as before.
        free = self.put(self.anna, MONDAY, time(16), time(20))
        delete_shift(partner_id=self.partner.id, user=self.owner, shift_id=free.pk)
        self.assertEqual(list(StaffShift.objects.all()), [shift])

    def test_a_shift_moved_meanwhile_to_a_third_one(self):
        # Review 2026-12-11: the two employees of a move are locked by id;
        # a shift given to someone else in between is not taken from them.
        shift = self.put(self.anna, MONDAY, time(9), time(15))
        third = worker(self.partner, "third")
        real = schedule._locked_employee

        def meanwhile(*args, **kwargs):
            StaffShift.objects.filter(pk=shift.pk).update(employee=third)
            return real(*args, **kwargs)

        with mock.patch.object(schedule, "_locked_employee", side_effect=meanwhile), \
                self.assertRaises(ScheduleError) as caught:
            self.put(self.bohdan, MONDAY, time(9), time(15), shift_id=shift.pk)
        self.assertIn("только что изменили", str(caught.exception))
        shift.refresh_from_db()
        self.assertNotEqual(shift.employee, self.bohdan)  # the save is refused whole

    def test_copy_of_last_week(self):
        before = MONDAY - timedelta(days=7)
        self.put(self.anna, before, time(9), time(18))
        self.put(self.anna, before + timedelta(days=6), time(22), time(6))  # Sunday night
        self.put(self.bohdan, before + timedelta(days=2), time(12), time(20), note="кухня")
        self.put(self.bohdan, MONDAY + timedelta(days=2), time(10), time(14))  # already there
        copied, skipped = copy_week(partner_id=self.partner.id, user=self.manager, week=MONDAY)
        self.assertEqual((copied, skipped), (2, 1))
        anna = StaffShift.objects.filter(employee=self.anna, starts_at__gte=at(MONDAY, 0))
        self.assertEqual(sorted(shift.starts_at for shift in anna),
                         [at(MONDAY, 9), at(MONDAY + timedelta(days=6), 22)])
        with self.assertRaises(ScheduleError):
            copy_week(partner_id=self.partner.id,
                      user=admin_user(self.partner, "c3", AdminAccessPreset.CASHIER), week=MONDAY)

    def test_the_week_and_my_shifts(self):
        self.put(self.anna, MONDAY, time(9), time(18))
        self.put(self.anna, MONDAY + timedelta(days=6), time(22), time(6))
        self.put(self.anna, MONDAY + timedelta(days=7), time(9), time(18))  # next week
        idle = worker(self.partner, "idle")
        idle.is_active = False
        idle.save()
        rows = {row.name: row for row in week_grid(self.partner, MONDAY)}
        self.assertEqual(sorted(rows), ["Anna", "Bohdan"])
        self.assertEqual([len(day) for day in rows["Anna"].days], [1, 0, 0, 0, 0, 0, 1])
        self.assertEqual(rows["Anna"].hours, 17)
        lines = shift_lines(self.anna, now=at(MONDAY, 10))
        self.assertEqual([(line["time"], line["now"]) for line in lines],
                         [("09:00–18:00", True), ("22:00–06:00", False), ("09:00–18:00", False)])
        self.assertEqual(lines[0]["day"], "пн 14.12")
        self.assertEqual(shift_lines(self.anna, now=at(MONDAY, 19))[0]["time"], "22:00–06:00")
        self.assertEqual(week_start(MONDAY + timedelta(days=4)), MONDAY)


class ReminderTests(ScheduleFixture):
    def test_the_evening_before_once(self):
        shift = self.put(self.anna, MONDAY, time(9), time(18))
        self.assertEqual(remind_due_shifts(now=at(MONDAY - timedelta(days=1), 17, 59)), 0)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(remind_due_shifts(now=at(MONDAY - timedelta(days=1), 18, 0)), 1)
        self.assertEqual(remind_due_shifts(now=at(MONDAY - timedelta(days=1), 18, 5)), 0)
        note = StaffNotification.objects.get(employee=self.anna)
        self.assertEqual(note.category, StaffNotification.Category.SCHEDULE)
        self.assertIn("09:00–18:00", note.message)
        shift.refresh_from_db()
        self.assertIsNotNone(shift.reminded_at)

    def test_a_shift_put_late_is_reminded_until_it_starts(self):
        self.put(self.anna, MONDAY, time(9), time(18))
        self.assertEqual(remind_due_shifts(now=at(MONDAY, 9, 0)), 0)  # it has started
        self.put(self.bohdan, MONDAY, time(12), time(18))
        self.assertEqual(remind_due_shifts(now=at(MONDAY, 8, 0)), 2)

    def test_today_or_tomorrow_by_the_reminders_time(self):
        # Review 2026-12-11: the day was told by the clock of the server, not
        # by the time the reminder is for.
        self.put(self.anna, MONDAY, time(12), time(18))
        self.put(self.bohdan, MONDAY + timedelta(days=1), time(9), time(18))
        with self.captureOnCommitCallbacks(execute=True):
            remind_due_shifts(now=at(MONDAY, 8))
        self.assertTrue(StaffNotification.objects.get(employee=self.anna).message
                        .startswith("Сегодня"))
        with self.captureOnCommitCallbacks(execute=True):
            remind_due_shifts(now=at(MONDAY, 18))
        self.assertTrue(StaffNotification.objects.get(employee=self.bohdan).message
                        .startswith("Завтра"))

    def test_not_without_the_module_nor_the_bot(self):
        self.put(self.anna, MONDAY, time(9), time(18))
        self.put(self.bohdan, MONDAY, time(9), time(18))
        self.bohdan.bot_notifications_enabled = False
        self.bohdan.save()
        schedule_module(self.partner, on=False)
        self.assertEqual(remind_due_shifts(now=at(MONDAY, 7)), 0)
        schedule_module(self.partner)
        remind_due_shifts(now=at(MONDAY, 7))
        self.assertEqual(list(StaffNotification.objects.values_list("employee", flat=True)),
                         [self.anna.pk])


class ScheduleAdminTests(ScheduleFixture):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.manager)
        self.week = reverse("admin:employees_staffshift_changelist")

    def test_the_week_and_a_new_shift(self):
        response = self.client.get(self.week, {"week": MONDAY.isoformat()})
        self.assertContains(response, "Anna")
        self.assertContains(response, "пн 14.12")
        add = reverse("admin:employees_staffshift_add")
        page = self.client.get(add, {"employee": self.anna.pk, "day": MONDAY.isoformat()})
        self.assertContains(page, MONDAY.isoformat())
        response = self.client.post(add, {"employee": self.anna.pk, "day": MONDAY.isoformat(),
                                          "start": "09:00", "end": "18:00", "note": ""})
        self.assertRedirects(response, f"{self.week}?week={MONDAY.isoformat()}")
        self.assertContains(self.client.get(self.week, {"week": MONDAY.isoformat()}),
                            "09:00–18:00")
        clash = self.client.post(add, {"employee": self.anna.pk, "day": MONDAY.isoformat(),
                                       "start": "17:00", "end": "20:00"})
        self.assertContains(clash, "Пересекается")
        self.assertEqual(StaffShift.objects.count(), 1)

    def test_change_delete_and_copy(self):
        shift = self.put(self.anna, MONDAY - timedelta(days=7), time(9), time(18))
        change = reverse("admin:employees_staffshift_change", args=[shift.pk])
        self.client.post(change, {"employee": self.bohdan.pk,
                                  "day": (MONDAY - timedelta(days=7)).isoformat(),
                                  "start": "10:00", "end": "18:00"})
        shift.refresh_from_db()
        self.assertEqual(shift.employee, self.bohdan)
        self.client.post(self.week + f"?week={MONDAY.isoformat()}", {"copy": "1"})
        self.assertEqual(StaffShift.objects.count(), 2)
        self.client.post(reverse("admin:employees_staffshift_delete", args=[shift.pk]))
        self.assertEqual(StaffShift.objects.count(), 1)

    def test_a_shift_with_marks_stays_in_admin(self):
        shift = self.put(self.anna, MONDAY, time(9), time(18))
        WorkPeriod.objects.create(partner=self.partner, employee=self.anna, shift=shift,
                                  started_at=at(MONDAY, 9), ended_at=at(MONDAY, 18))
        response = self.client.post(reverse("admin:employees_staffshift_delete",
                                            args=[shift.pk]), follow=True)
        self.assertContains(response, "уже есть отметки")
        self.assertTrue(StaffShift.objects.filter(pk=shift.pk).exists())

    def test_who_sees_the_page(self):
        cashier = admin_user(self.partner, "shift_cashier4", AdminAccessPreset.CASHIER)
        self.client.force_login(cashier)
        self.assertEqual(self.client.get(self.week).status_code, 403)
        self.client.force_login(self.manager)
        schedule_module(self.partner, on=False)
        self.assertEqual(self.client.get(self.week).status_code, 403)
        schedule_module(self.partner)
        other = make_venue("Other shifts")
        schedule_module(other)
        theirs = save_shift(
            partner_id=other.id, user=admin_user(other, "o_owner", AdminAccessPreset.OWNER,
                                                 owner=True),
            employee_id=worker(other, "o_worker").pk, day=MONDAY, start=time(9), end=time(18))
        page = reverse("admin:employees_staffshift_change", args=[theirs.pk])
        self.assertEqual(self.client.get(page).status_code, 404)
        self.client.post(reverse("admin:employees_staffshift_delete", args=[theirs.pk]))
        self.assertTrue(StaffShift.objects.filter(pk=theirs.pk).exists())


@skipUnless(connection.vendor == "postgresql", "нужны построчные блокировки")
class ShiftLockTests(TransactionTestCase):
    """Two managers put overlapping shifts of one employee at once: the second
    waits for the first and is refused (the employee's row is locked)."""

    def setUp(self):
        self.partner = make_venue("Shift locks")
        schedule_module(self.partner)
        self.owner = admin_user(self.partner, "lock_owner", AdminAccessPreset.OWNER, owner=True)
        self.anna = worker(self.partner, "anna_lock")

    def test_the_second_is_refused(self):
        result = {}
        started = threading.Event()

        def second():
            close_old_connections()
            started.set()
            try:
                save_shift(partner_id=self.partner.id, user=self.owner,
                           employee_id=self.anna.pk, day=MONDAY, start=time(12), end=time(20))
            except ScheduleError as exc:
                result["error"] = str(exc)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                save_shift(partner_id=self.partner.id, user=self.owner,
                           employee_id=self.anna.pk, day=MONDAY, start=time(9), end=time(15))
                future = executor.submit(second)
                started.wait(5)
                clock.sleep(0.5)
            future.result(timeout=20)
        self.assertIn("error", result)
        self.assertEqual(StaffShift.objects.count(), 1)


@skipUnless(connection.vendor == "postgresql", "нужны построчные блокировки")
class ShiftMoveLockTests(TransactionTestCase):
    """A shift moved to another employee locks both employees by id (review
    2026-12-11): the new one first and the old one after could deadlock with
    a move the other way at the same time."""

    def setUp(self):
        self.partner = make_venue("Shift move locks")
        schedule_module(self.partner)
        self.owner = admin_user(self.partner, "move_owner", AdminAccessPreset.OWNER, owner=True)
        first, second = worker(self.partner, "move_a"), worker(self.partner, "move_b")
        self.low, self.high = sorted((first, second), key=lambda employee: employee.pk)

    def test_both_by_id(self):
        shift = save_shift(partner_id=self.partner.id, user=self.owner,
                           employee_id=self.low.pk, day=MONDAY, start=time(9), end=time(15))
        result = {}
        started = threading.Event()

        def move():
            close_old_connections()
            started.set()
            try:
                save_shift(partner_id=self.partner.id, user=self.owner,
                           employee_id=self.high.pk, day=MONDAY, start=time(9), end=time(15),
                           shift_id=shift.pk)
                result["moved"] = True
            except Exception as exc:  # noqa: BLE001 — a deadlock is what is checked
                result["error"] = repr(exc)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as executor:
            # Someone else holds the lower one and then wants the higher one,
            # as a move the other way does.
            with transaction.atomic():
                EmployeeProfile.objects.select_for_update(no_key=True).get(pk=self.low.pk)
                future = executor.submit(move)
                started.wait(5)
                clock.sleep(0.5)
                try:
                    EmployeeProfile.objects.select_for_update(no_key=True).get(pk=self.high.pk)
                    result["other"] = True
                except Exception as exc:  # noqa: BLE001
                    result["other_error"] = repr(exc)
            future.result(timeout=20)
        self.assertEqual(result, {"moved": True, "other": True})
        shift.refresh_from_db()
        self.assertEqual(shift.employee_id, self.high.pk)


@skipUnless(connection.vendor == "postgresql", "нужны построчные блокировки")
class ReminderRaceTests(TransactionTestCase):
    """Two runs of the reminder at once see the same shift: only one sends
    (the shift is claimed by ``reminded_at`` with a conditional UPDATE)."""

    def setUp(self):
        self.partner = make_venue("Reminder race")
        schedule_module(self.partner)
        owner = admin_user(self.partner, "race_owner", AdminAccessPreset.OWNER, owner=True)
        save_shift(partner_id=self.partner.id, user=owner,
                   employee_id=worker(self.partner, "race_worker", 7720101).pk,
                   day=MONDAY, start=time(9), end=time(18))

    def test_once(self):
        sent = []
        inside = threading.Event()

        def slow(shift_id, *_now):
            sent.append(shift_id)
            if len(sent) == 1:
                inside.set()
                clock.sleep(0.7)  # the claim is not committed yet

        def run():
            close_old_connections()
            try:
                return remind_due_shifts(now=at(MONDAY, 7))
            finally:
                close_old_connections()

        with mock.patch.object(schedule, "_send_reminder", side_effect=slow), \
                ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(run)
            inside.wait(5)
            second = executor.submit(run)
            results = sorted([first.result(timeout=20), second.result(timeout=20)])
        self.assertEqual((results, len(sent)), ([0, 1], 1))
