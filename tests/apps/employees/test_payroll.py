"""Payroll (PQ-066, step 4; owner 2026-12-11): «Персонал» → «Зарплата» in
Admin for those with the right «Персонал». For a period — hours by the
closed timesheet marks (after corrections) × the hourly rate, plus the
percent of the money payments the employee made himself; a refund is taken
back from whoever earned the percent for that payment, not from whoever
did the refund. Any dates or a quick period; the same as an Excel file."""

import io
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from apps.billing.models import Bill, Payment, Refund
from apps.employees.models import WorkPeriod
from apps.employees.payroll import payroll, payroll_file, presets
from apps.users.constants import AdminAccessPreset
from tests.apps.employees.test_schedule import KYIV, schedule_module, worker
from tests.apps.users.test_admin_navigation import admin_user
from tests.webapp.test_guest_api import make_venue

FIRST, LAST = date(2026, 11, 1), date(2026, 11, 30)  # November


def at(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=KYIV)


class PayrollFixture(TestCase):
    def setUp(self):
        self.venue = make_venue("Payroll venue")
        schedule_module(self.venue)
        self.anna = self.rated(worker(self.venue, "anna_p"), "100", "5")
        self.bohdan = self.rated(worker(self.venue, "bohdan_p"), "120", "10")
        self.bill = Bill.objects.create(partner=self.venue)

    def rated(self, employee, hourly, percent):
        employee.hourly_rate, employee.commission_rate = Decimal(hourly), Decimal(percent)
        employee.save(update_fields=["hourly_rate", "commission_rate"])
        return employee

    def worked(self, employee, start, end, venue=None):
        return WorkPeriod.objects.create(partner=venue or self.venue, employee=employee,
                                         started_at=start, ended_at=end)

    def paid(self, employee, amount, moment, *, bill=None, method=Payment.Method.CASH,
             status=Payment.Status.PAID):
        return Payment.objects.create(
            partner=self.venue, bill=bill or self.bill, status=status, method=method,
            amount=Decimal(amount), created_by=employee.user if employee else None,
            paid_at=moment,
        )

    def refunded(self, amount, moment, *, bill=None, actor=None, bonus="0"):
        refund = Refund.objects.create(
            partner=self.venue, bill=bill or self.bill, actor=actor,
            reason_code=Refund.ReasonCode.QUALITY, method=Refund.Method.CASH,
            money_amount=Decimal(amount), bonus_returned=Decimal(bonus),
        )
        Refund.objects.filter(pk=refund.pk).update(created_at=moment)
        return refund

    def row(self, employee, first=FIRST, last=LAST):
        return next(row for row in payroll(self.venue, first, last)
                    if row.employee.pk == employee.pk)


class HoursTests(PayrollFixture):
    def test_closed_marks_of_the_period(self):
        self.worked(self.anna, at(FIRST, 9), at(FIRST, 17, 30))      # 8.5
        self.worked(self.anna, at(LAST, 22), at(LAST, 23, 20))        # 1.33, the last day counts
        self.worked(self.anna, at(LAST + timedelta(days=1), 9), at(LAST + timedelta(days=1), 12))
        self.worked(self.anna, at(FIRST - timedelta(days=1), 9), at(FIRST - timedelta(days=1), 12))
        self.worked(self.anna, at(LAST, 9), None)  # still open: not counted
        row = self.row(self.anna)
        self.assertEqual(row.hours, Decimal("9.83"))
        self.assertEqual(row.open_marks, 1)
        self.assertEqual(row.for_hours, Decimal("983.00"))

    def test_a_night_shift_counts_on_the_day_it_began(self):
        self.worked(self.anna, at(LAST, 20), at(LAST + timedelta(days=1), 4))
        self.assertEqual(self.row(self.anna).hours, Decimal("8.00"))

    def test_only_this_venue(self):
        other = make_venue("Payroll elsewhere")
        stranger = worker(other, "stranger_p")
        self.worked(stranger, at(FIRST, 9), at(FIRST, 18), venue=other)
        self.assertNotIn(stranger.pk, [row.employee.pk for row in payroll(self.venue, FIRST, LAST)])


class SalesTests(PayrollFixture):
    def test_the_money_he_took(self):
        self.paid(self.anna, "1000", at(FIRST, 12))
        self.paid(self.anna, "500", at(LAST, 23), method=Payment.Method.TERMINAL)
        self.paid(self.anna, "200", at(FIRST, 13), method=Payment.Method.BONUSES)
        self.paid(self.anna, "300", at(FIRST, 14), status=Payment.Status.PENDING)
        self.paid(self.anna, "700", at(LAST + timedelta(days=1), 0, 5))
        self.paid(self.bohdan, "50", at(FIRST, 15))
        row = self.row(self.anna)
        self.assertEqual((row.sales, row.commission), (Decimal("1500.00"), Decimal("75.00")))
        self.assertEqual(self.row(self.bohdan).commission, Decimal("5.00"))

    def test_another_venue_and_nobody(self):
        other = make_venue("Payroll other sales")
        Payment.objects.create(partner=other, bill=Bill.objects.create(partner=other),
                               status=Payment.Status.PAID, amount=Decimal("900"),
                               created_by=self.anna.user, paid_at=at(FIRST, 12))
        self.paid(None, "400", at(FIRST, 12))  # the register or the guest
        self.assertEqual(self.row(self.anna).sales, Decimal("0.00"))


class RefundTests(PayrollFixture):
    def test_taken_from_who_earned_it_not_who_refunded(self):
        self.paid(self.anna, "1000", at(FIRST - timedelta(days=3), 12))  # October
        self.refunded("400", at(FIRST, 18), actor=self.bohdan.user)
        anna, bohdan = self.row(self.anna), self.row(self.bohdan)
        self.assertEqual((anna.refunded, anna.refund_cut), (Decimal("400.00"), Decimal("20.00")))
        self.assertEqual(anna.total, Decimal("-20.00"))
        self.assertEqual((bohdan.refunded, bohdan.refund_cut), (Decimal("0.00"), Decimal("0.00")))

    def test_a_shared_bill_by_shares(self):
        self.paid(self.anna, "300", at(FIRST, 12))
        self.paid(self.bohdan, "100", at(FIRST, 12))
        self.paid(self.bohdan, "100", at(FIRST, 12), method=Payment.Method.BONUSES)
        self.refunded("200", at(FIRST, 20))
        self.assertEqual(self.row(self.anna).refunded, Decimal("150.00"))
        self.assertEqual(self.row(self.bohdan).refunded, Decimal("50.00"))

    def test_the_period_of_the_refund(self):
        self.paid(self.anna, "1000", at(FIRST, 12))
        self.refunded("400", at(LAST + timedelta(days=2), 12))
        self.assertEqual(self.row(self.anna).refunded, Decimal("0.00"))
        december = self.row(self.anna, LAST + timedelta(days=1), date(2026, 12, 31))
        self.assertEqual(december.refunded, Decimal("400.00"))

    def test_bonuses_only_and_nobodys_payment(self):
        self.paid(self.anna, "1000", at(FIRST, 12))
        self.refunded("0", at(FIRST, 18), bonus="50")
        other_bill = Bill.objects.create(partner=self.venue)
        self.paid(None, "300", at(FIRST, 12), bill=other_bill)
        self.refunded("300", at(FIRST, 18), bill=other_bill)
        self.assertEqual(self.row(self.anna).refunded, Decimal("0.00"))


class TotalsTests(PayrollFixture):
    def test_hours_and_percent_less_refunds(self):
        self.worked(self.bohdan, at(FIRST, 9), at(FIRST, 19))     # 10 h × 120
        self.paid(self.bohdan, "2000", at(FIRST, 12))             # 10 %
        self.refunded("500", at(FIRST, 20))                       # − 10 % of 500
        row = self.row(self.bohdan)
        self.assertEqual((row.for_hours, row.commission, row.refund_cut, row.total),
                         (Decimal("1200.00"), Decimal("200.00"), Decimal("50.00"),
                          Decimal("1350.00")))

    def test_who_is_listed(self):
        gone = worker(self.venue, "gone_p")
        gone.is_active = False
        gone.save(update_fields=["is_active"])
        idle_gone = worker(self.venue, "idle_gone_p")
        idle_gone.is_active = False
        idle_gone.save(update_fields=["is_active"])
        self.paid(gone, "100", at(FIRST, 12))
        listed = {row.employee.pk for row in payroll(self.venue, FIRST, LAST)}
        self.assertTrue({self.anna.pk, self.bohdan.pk, gone.pk} <= listed)
        self.assertNotIn(idle_gone.pk, listed)

    def test_quick_periods(self):
        quick = presets(date(2026, 12, 10))  # a Thursday
        self.assertEqual(quick["this_week"], (date(2026, 12, 7), date(2026, 12, 13)))
        self.assertEqual(quick["last_week"], (date(2026, 11, 30), date(2026, 12, 6)))
        self.assertEqual(quick["this_month"], (date(2026, 12, 1), date(2026, 12, 31)))
        self.assertEqual(quick["last_month"], (date(2026, 11, 1), date(2026, 11, 30)))
        self.assertEqual(presets(date(2026, 1, 5))["last_month"],
                         (date(2025, 12, 1), date(2025, 12, 31)))


class FileTests(PayrollFixture):
    def test_the_file(self):
        from openpyxl import load_workbook

        self.anna.user.first_name = "=HYPERLINK(1)"
        self.anna.user.save(update_fields=["first_name"])
        self.worked(self.anna, at(FIRST, 9), at(FIRST, 17))
        self.paid(self.anna, "1000", at(FIRST, 12))
        sheet = load_workbook(io.BytesIO(payroll_file(self.venue, FIRST, LAST))).active
        rows = list(sheet.iter_rows(values_only=True))
        anna = next(row for row in rows if row[0] and "HYPERLINK" in str(row[0]))
        self.assertEqual(sheet.cell(row=rows.index(anna) + 1, column=1).data_type, "s")
        self.assertIn(Decimal("8"), [Decimal(str(value)) for value in anna[1:]
                                     if isinstance(value, (int, float, Decimal))])
        self.assertEqual(Decimal(str(anna[-1])), Decimal("850"))
        self.assertEqual(Decimal(str(rows[-1][-1])), Decimal("850"))  # «Всего»


class AdminTests(PayrollFixture):
    def setUp(self):
        super().setUp()
        self.owner = admin_user(self.venue, "payroll_owner", AdminAccessPreset.OWNER, owner=True)
        self.page = reverse("admin:employees_payroll_changelist")
        self.worked(self.anna, at(FIRST, 9), at(FIRST, 17))
        self.paid(self.anna, "1000", at(FIRST, 12))

    def test_the_page_and_the_file(self):
        self.client.force_login(self.owner)
        page = self.client.get(self.page, {"from": FIRST.isoformat(), "to": LAST.isoformat()})
        self.assertContains(page, "Anna_P")
        self.assertContains(page, "850.00", count=2)  # Anna and «Всего»
        self.assertContains(page, "last_month")
        made = self.client.get(self.page, {"from": FIRST.isoformat(), "to": LAST.isoformat(),
                                           "file": "xlsx"})
        self.assertEqual(made.status_code, 200)
        self.assertIn("attachment", made["Content-Disposition"])
        self.assertIn("2026-11-01", made["Content-Disposition"])

    def test_a_quick_period_and_bad_dates(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(self.page, {"preset": "last_month"}).status_code, 200)
        page = self.client.get(self.page, {"from": LAST.isoformat(), "to": FIRST.isoformat()})
        self.assertEqual(page.status_code, 200)  # swapped, not an error
        self.assertContains(page, "850")
        self.assertEqual(self.client.get(self.page, {"from": "x", "to": "y"}).status_code, 200)

    def test_who_sees_it(self):
        cashier = admin_user(self.venue, "payroll_cashier", AdminAccessPreset.CASHIER)
        self.client.force_login(cashier)
        self.assertEqual(self.client.get(self.page).status_code, 403)
        self.client.force_login(self.owner)
        schedule_module(self.venue, on=False)
        self.assertEqual(self.client.get(self.page).status_code, 403)
