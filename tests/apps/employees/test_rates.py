"""The history of rates (PQ-066, owner 2026-12-11): a new hourly rate or
percent applies from a chosen date; earlier periods of the payroll keep the
old one and are not recounted."""

import threading
import time as clock
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from unittest import skipUnless

from django.db import close_old_connections, connection, transaction
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from apps.employees.models import EmployeeRate
from apps.employees.payroll import payroll
from apps.employees.rates import BEGINNING, RatesError, change_rates, rate_on
from apps.users.constants import AdminAccessPreset
from apps.users.models import User
from tests.apps.employees.test_payroll import FIRST, LAST, PayrollFixture, at
from tests.apps.employees.test_schedule import schedule_module, worker
from tests.apps.users.test_admin_navigation import admin_user
from tests.webapp.test_guest_api import make_venue

MIDDLE = date(2026, 11, 16)  # the new rate applies from here


def profile(partner, user, account):
    from apps.employees.models import EmployeeProfile

    return EmployeeProfile.objects.create(partner=partner, user=user, telegram_account=account)


class RatesFixture(PayrollFixture):
    def setUp(self):
        super().setUp()
        self.owner = admin_user(self.venue, "rates_owner", AdminAccessPreset.OWNER, owner=True)

    def change(self, employee, hourly, percent, valid_from=MIDDLE, actor=None):
        return change_rates(partner_id=self.venue.id, employee_id=employee.pk,
                            hourly_rate=Decimal(hourly), commission_rate=Decimal(percent),
                            valid_from=valid_from, actor=actor or self.owner)


class HistoryTests(RatesFixture):
    def test_the_first_change_keeps_what_was_before(self):
        self.change(self.anna, "160", "6")
        rows = list(EmployeeRate.objects.filter(employee=self.anna).order_by("valid_from")
                    .values_list("valid_from", "hourly_rate", "commission_rate"))
        self.assertEqual(rows, [(BEGINNING, Decimal("100"), Decimal("5")),
                                (MIDDLE, Decimal("160"), Decimal("6"))])
        self.assertEqual(rate_on(self.anna, MIDDLE - timedelta(days=1)),
                         (Decimal("100"), Decimal("5")))
        self.assertEqual(rate_on(self.anna, MIDDLE), (Decimal("160"), Decimal("6")))
        self.anna.refresh_from_db()
        self.assertEqual(self.anna.hourly_rate, Decimal("160"))  # in force today

    def test_the_same_date_again_replaces(self):
        self.change(self.anna, "160", "6")
        self.change(self.anna, "170", "6")
        self.assertEqual(EmployeeRate.objects.filter(employee=self.anna).count(), 2)
        self.assertEqual(rate_on(self.anna, MIDDLE), (Decimal("170"), Decimal("6")))

    def test_a_future_date(self):
        today = timezone.now().date()
        later = today + timedelta(days=10)
        self.change(self.anna, "200", "7", valid_from=later)
        self.anna.refresh_from_db()
        self.assertEqual((self.anna.hourly_rate, self.anna.commission_rate),
                         (Decimal("100"), Decimal("5")))  # today's, until then
        self.assertEqual(rate_on(self.anna, later), (Decimal("200"), Decimal("7")))

    def test_without_history_the_card(self):
        self.assertEqual(rate_on(self.anna, FIRST), (Decimal("100"), Decimal("5")))
        self.assertFalse(EmployeeRate.objects.exists())

    def test_who_may(self):
        cashier = admin_user(self.venue, "rates_cashier", AdminAccessPreset.CASHIER)
        manager = admin_user(self.venue, "rates_manager", AdminAccessPreset.MANAGER)
        boss = worker(self.venue, "rates_boss", role=User.Role.OWNER)
        stranger = worker(make_venue("Rates elsewhere"), "rates_stranger")
        for actor, employee in ((cashier, self.anna), (manager, boss), (self.owner, stranger)):
            with self.subTest(actor=actor.username, employee=employee.user.username), \
                    self.assertRaises(RatesError):
                self.change(employee, "1", "1", actor=actor)
        self.change(self.anna, "150", "5", actor=manager)  # a manager may, not the owner's
        self.assertFalse(EmployeeRate.objects.filter(employee__in=[boss, stranger]).exists())

    def test_numbers_are_sane(self):
        for hourly, percent in (("-1", "5"), ("100", "101"), ("100", "-1")):
            with self.subTest(hourly=hourly, percent=percent), self.assertRaises(RatesError):
                self.change(self.anna, hourly, percent)


class PayrollByDateTests(RatesFixture):
    def test_hours_and_percent_at_the_rate_of_their_day(self):
        self.worked(self.anna, at(FIRST, 9), at(FIRST, 19))                    # 10 h × 100
        self.worked(self.anna, at(MIDDLE, 9), at(MIDDLE, 14))                  # 5 h × 160
        self.paid(self.anna, "1000", at(FIRST, 12))                            # 5 %
        self.paid(self.anna, "2000", at(MIDDLE, 12))                           # 6 %
        self.change(self.anna, "160", "6")
        row = next(row for row in payroll(self.venue, FIRST, LAST)
                   if row.employee.pk == self.anna.pk)
        self.assertEqual(row.for_hours, Decimal("1800.00"))
        self.assertEqual(row.commission, Decimal("170.00"))
        self.assertEqual(row.hourly_label, "100.00 → 160.00")
        self.assertEqual(row.commission_label, "5.00 → 6.00")

    def test_a_refund_at_the_percent_it_was_earned_at(self):
        self.paid(self.anna, "1000", at(FIRST, 12))                            # earned 5 %
        self.refunded("400", at(MIDDLE + timedelta(days=1), 12))
        self.change(self.anna, "160", "10")
        row = next(row for row in payroll(self.venue, FIRST, LAST)
                   if row.employee.pk == self.anna.pk)
        self.assertEqual(row.refund_cut, Decimal("20.00"))

    def test_one_rate_shows_as_a_number(self):
        self.worked(self.anna, at(FIRST, 9), at(FIRST, 10))
        row = next(row for row in payroll(self.venue, FIRST, LAST)
                   if row.employee.pk == self.anna.pk)
        self.assertEqual(row.hourly_label, Decimal("100"))


class AdminTests(RatesFixture):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.page = reverse("admin:employees_employeeprofile_change", args=[self.anna.pk])

    def post(self, **changes):
        page = self.client.get(self.page)
        data = {}
        for name, value in page.context["adminform"].form.initial.items():
            if value is None or isinstance(value, (list, dict)):
                continue
            data[name] = value.pk if hasattr(value, "pk") else value
        data.update({
            "partner": self.venue.pk, "user": self.anna.user.pk,
            "rates-TOTAL_FORMS": "0", "rates-INITIAL_FORMS": str(
                EmployeeRate.objects.filter(employee=self.anna).count()),
            "rates-MIN_NUM_FORMS": "0", "rates-MAX_NUM_FORMS": "0",
        })
        data["is_active"] = "on"
        for name in ("bot_notifications_enabled", "notify_on_order_created",
                     "notify_on_order_status_changed", "notify_on_guest_calls",
                     "notify_on_billing_requests"):
            data.pop(name, None)  # no Telegram in this test
        data.update(changes)
        return self.client.post(self.page, data)

    def test_a_new_rate_from_a_date(self):
        answer = self.post(hourly_rate="160", commission_rate="6",
                           rates_from=MIDDLE.isoformat())
        self.assertEqual(answer.status_code, 302, getattr(answer, "context", None)
                         and answer.context["adminform"].form.errors)
        self.assertEqual(rate_on(self.anna, MIDDLE), (Decimal("160"), Decimal("6")))
        self.assertEqual(rate_on(self.anna, MIDDLE - timedelta(days=1)),
                         (Decimal("100"), Decimal("5")))
        page = self.client.get(self.page)
        self.assertContains(page, "История ставок")
        self.assertContains(page, "16.11.2026")

    def test_the_card_shows_the_rate_of_today(self):
        # A change for a later date; then that date comes — the card and the
        # list show it, though the card's own fields were saved before.
        today = timezone.now().date()
        self.change(self.anna, "200", "7", valid_from=today + timedelta(days=10))
        EmployeeRate.objects.filter(employee=self.anna, hourly_rate=200).update(
            valid_from=today - timedelta(days=1))  # the date has come
        page = self.client.get(self.page)
        self.assertEqual(page.context["adminform"].form.initial["hourly_rate"], Decimal("200"))
        listing = self.client.get(reverse("admin:employees_employeeprofile_changelist"))
        self.assertRegex(listing.content.decode(), r'field-rate_now[^>]*>200[.,]00<')

    def test_other_changes_leave_the_history_alone(self):
        self.post(title="Старша офіціантка")
        self.assertFalse(EmployeeRate.objects.exists())

    # Review 2026-12-11: a rate that could not be saved showed «сохранено»
    # next to the error.

    def test_a_wrong_rate_stays_on_the_card(self):
        answer = self.post(hourly_rate="-5", commission_rate="5",
                           rates_from=MIDDLE.isoformat())
        self.assertEqual(answer.status_code, 200)
        self.assertIn("не меньше нуля",
                      " ".join(answer.context["adminform"].form.errors.get("hourly_rate", [])))
        self.assertFalse(EmployeeRate.objects.exists())
        self.anna.refresh_from_db()
        self.assertEqual(self.anna.hourly_rate, Decimal("100"))

    def test_a_failure_on_save_is_not_called_saved(self):
        from unittest import mock

        from django.contrib.messages import ERROR

        with mock.patch("apps.employees.admin.change_rates",
                        side_effect=RatesError("Ставку не сохранить.")):
            answer = self.post(hourly_rate="160", commission_rate="6",
                               rates_from=MIDDLE.isoformat())
        self.assertEqual(answer.status_code, 302)
        self.assertEqual(answer["Location"], self.page)  # back to the card
        shown = [(message.level, message.message)
                 for message in answer.wsgi_request._messages]
        self.assertEqual(shown, [(ERROR, "Ставку не сохранить.")])


@skipUnless(connection.vendor == "postgresql", "нужны построчные блокировки")
class RatesLockTests(TransactionTestCase):
    """Two first changes at once: one row of «what was before», no error (the
    employee's row is locked first)."""

    def setUp(self):
        self.venue = make_venue("Rates locks")
        schedule_module(self.venue)
        self.owner = admin_user(self.venue, "rlock_owner", AdminAccessPreset.OWNER, owner=True)
        self.anna = worker(self.venue, "anna_rlock")

    def test_one_beginning(self):
        result = {}
        started = threading.Event()

        def second():
            close_old_connections()
            started.set()
            try:
                change_rates(partner_id=self.venue.id, employee_id=self.anna.pk,
                             hourly_rate=Decimal("170"), commission_rate=Decimal("3"),
                             valid_from=date(2026, 12, 1), actor=self.owner)
            except Exception as exc:  # noqa: BLE001 — the test reports it
                result["error"] = repr(exc)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                change_rates(partner_id=self.venue.id, employee_id=self.anna.pk,
                             hourly_rate=Decimal("160"), commission_rate=Decimal("2"),
                             valid_from=date(2026, 11, 1), actor=self.owner)
                future = executor.submit(second)
                started.wait(5)
                clock.sleep(0.5)
            future.result(timeout=20)
        self.assertNotIn("error", result)
        self.assertEqual(EmployeeRate.objects.filter(valid_from=BEGINNING).count(), 1)
        self.assertEqual(EmployeeRate.objects.count(), 3)


class NetworkManagerTests(RatesFixture):
    """A network's manager works at another point too (PQ-047): their copy
    there is paid at their one rate — set at their own point — and the
    payments they take there count at that point (review 2026-12-11; as in
    Poster and Square, the rate is the person's, the hours cost the point
    where they were worked)."""

    def setUp(self):
        super().setUp()
        from apps.employees.network_staff import sync_network_staff
        from apps.partners.models import Network
        from apps.users.models import AdminAccessProfile, TelegramAccount

        self.network = Network.objects.create(name="Rates network")
        self.home = make_venue("Rates home")
        schedule_module(self.home)
        for venue in (self.home, self.venue):
            venue.network = self.network
            venue.save(update_fields=["network"])
        user = User.objects.create_user(username="net_manager", password="x",
                                        partner=self.home, role=User.Role.MANAGER,
                                        first_name="Олена")
        self.own = self.rated(profile(self.home, user,
                                      TelegramAccount.objects.create(telegram_id=9930001)),
                              "200", "3")
        access = AdminAccessProfile.objects.create(
            user=user, partner=self.home, can_access_admin=True,
            preset=AdminAccessPreset.MANAGER,
        )
        access.extra_partners.add(self.venue)
        sync_network_staff(self.network.id)
        self.copy = self.own.mirrors.get(partner=self.venue)

    def test_the_copy_is_paid_at_the_persons_rate(self):
        self.worked(self.copy, at(FIRST, 9), at(FIRST, 14))           # 5 h × 200
        self.paid(self.copy, "1000", at(FIRST, 12))                    # in the bot: 3 %
        self.paid(self.own, "2000", at(FIRST, 13))                     # in Admin: 3 %
        row = self.row(self.copy)
        self.assertEqual(row.for_hours, Decimal("1000.00"))
        self.assertEqual(row.commission, Decimal("90.00"))
        self.assertEqual(row.hourly_label, Decimal("200"))

    def test_the_rate_changes_at_their_own_point_only(self):
        owner_home = admin_user(self.home, "home_owner", AdminAccessPreset.OWNER, owner=True)
        change_rates(partner_id=self.home.id, employee_id=self.own.pk, hourly_rate="250",
                     commission_rate="4", valid_from=MIDDLE, actor=owner_home)
        self.worked(self.copy, at(FIRST, 9), at(FIRST, 10))           # 200
        self.worked(self.copy, at(MIDDLE, 9), at(MIDDLE, 10))         # 250
        self.assertEqual(self.row(self.copy).for_hours, Decimal("450.00"))
        self.assertEqual(rate_on(self.copy, MIDDLE), (Decimal("250"), Decimal("4")))
        with self.assertRaises(RatesError) as caught:
            self.change(self.copy, "999", "9")
        self.assertIn("основной точке", str(caught.exception))

    def test_the_card_of_the_copy_shows_the_rate(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse("admin:employees_employeeprofile_change",
                                       args=[self.copy.pk]))
        self.assertContains(page, "основной точке")
        self.assertContains(page, "200")
