"""Waiters by tables (PQ-067; owner 2026-12-11): with the venue setting
«Официанты по столам» a manager marks, in a shift of the schedule, the
tables or whole halls the waiter serves. An order from a table, a call of a
waiter, a bill request, a new visit and a status change go to the waiter on
shift whose shift has that table; a table nobody on shift has — to all the
waiters on shift. The owner, managers and the other roles are not narrowed
by tables."""

from datetime import time, timedelta
from types import SimpleNamespace

from django.urls import reverse

from apps.employees.models import StaffShift
from apps.employees.schedule import ScheduleError, copy_week, save_shift, shift_lines
from apps.employees.timesheet import clock_in, clock_message, clock_out, only_on_shift
from apps.notifications.models import StaffNotification
from apps.notifications.services import (
    notify_staff_about_billing_request,
    notify_staff_about_parallel_visit,
    request_staff_assistance,
)
from apps.orders.models import Order
from apps.orders.services import (
    _create_staff_notifications_for_status_change,
    notify_staff_about_new_order,
)
from apps.partners.models import Partner, PartnerBotSettings
from apps.tables.models import Hall, Table
from apps.users.constants import AdminAccessPreset
from apps.users.models import User
from bot.handlers.staff_schedule import render_schedule
from tests.apps.employees.test_schedule import MONDAY, at
from tests.apps.employees.test_shift_notifications import (
    GUEST_TG,
    ShiftNotificationFixture,
    staff,
)
from tests.apps.users.test_admin_navigation import admin_user


class TablesFixture(ShiftNotificationFixture):
    def setUp(self):
        super().setUp()
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            waiters_by_tables=True, module_tables_enabled=True)
        self.planner = admin_user(self.partner, "planner", AdminAccessPreset.OWNER, owner=True)
        self.terrace = Hall.objects.create(partner=self.partner, name="Терраса")
        self.two = Table.objects.create(partner=self.partner, number=2, qr_token="tables_02")
        self.three = Table.objects.create(partner=self.partner, number=3, qr_token="tables_03",
                                          hall=self.terrace)

    def put(self, employee, day=MONDAY, **places):
        return save_shift(partner_id=self.partner.id, user=self.planner, employee_id=employee.pk,
                          day=day, start=time(9), end=time(18), **places)

    def come(self, employee):
        return clock_in(partner_id=self.partner.id, employee_id=employee.pk, now=at(MONDAY, 9))

    def serving(self):
        """Anna serves table 1, Bohdan — table 2 and the terrace; both on shift."""
        self.put(self.anna, tables=[self.table.pk])
        self.put(self.bohdan, tables=[self.two.pk], halls=[self.terrace.pk])
        self.come(self.anna)
        self.come(self.bohdan)

    def to(self, table):
        return self.names(only_on_shift(self.everyone(), self.partner.id, table_id=table.pk))


class FilterTests(TablesFixture):
    def test_the_waiter_of_the_table(self):
        self.serving()
        self.assertEqual(self.to(self.table), {"orders_manager", "shop_owner", "anna_w"})
        self.assertEqual(self.to(self.two), {"orders_manager", "shop_owner", "bohdan_w"})
        self.assertEqual(self.to(self.three), {"orders_manager", "shop_owner", "bohdan_w"})

    def test_a_table_nobody_serves_goes_to_all_on_shift(self):
        self.serving()
        four = Table.objects.create(partner=self.partner, number=4, qr_token="tables_04")
        self.assertEqual(self.to(four), {"orders_manager", "shop_owner", "anna_w", "bohdan_w"})

    def test_its_waiter_off_shift(self):
        self.put(self.anna, tables=[self.table.pk])
        self.put(self.bohdan, tables=[self.two.pk])
        self.come(self.bohdan)  # Anna has not started her shift
        self.assertEqual(self.to(self.table), {"orders_manager", "shop_owner", "bohdan_w"})

    def test_a_closed_mark_serves_no_table(self):
        self.put(self.anna, tables=[self.table.pk])
        self.come(self.anna)
        clock_out(partner_id=self.partner.id, employee_id=self.anna.pk, now=at(MONDAY, 18))
        # Nobody on shift: everyone, as before — not Anna alone.
        self.assertEqual(self.to(self.table),
                         {"orders_manager", "shop_owner", "anna_w", "bohdan_w", "hookah_m"})

    def test_a_mark_without_a_shift_serves_no_table(self):
        self.put(self.anna, tables=[self.table.pk])
        self.come(self.anna)
        off_schedule = clock_in(partner_id=self.partner.id, employee_id=self.bohdan.pk,
                                now=at(MONDAY, 12))
        self.assertIsNone(off_schedule.shift)
        self.assertEqual(self.to(self.table), {"orders_manager", "shop_owner", "anna_w"})

    def test_other_roles_are_not_narrowed(self):
        cashier = staff(self.partner, "bar_cashier", 7740001, User.Role.CASHIER)
        self.serving()
        self.come(cashier)
        self.assertIn("bar_cashier", self.to(self.table))

    def test_without_the_setting_tables_do_not_matter(self):
        self.serving()
        PartnerBotSettings.objects.filter(partner=self.partner).update(waiters_by_tables=False)
        self.assertEqual(self.to(self.table),
                         {"orders_manager", "shop_owner", "anna_w", "bohdan_w"})

    def test_without_the_schedule_module_nothing_is_narrowed(self):
        self.serving()
        self.module(False)
        self.assertEqual(len(self.to(self.table)), 5)


class SendersTests(TablesFixture):
    def test_an_order_and_its_status(self):
        self.serving()
        notify_staff_about_new_order(self.order)  # at table 1
        self.assertEqual(self.got(StaffNotification.Category.ORDER_CREATED),
                         {"orders_manager", "shop_owner", "anna_w"})
        _create_staff_notifications_for_status_change(
            order=self.order, from_status=Order.Status.NEW, to_status=Order.Status.ACCEPTED,
            actor_user=self.manager.user,
        )
        self.assertEqual(self.got(StaffNotification.Category.ORDER_STATUS_CHANGED),
                         {"shop_owner", "anna_w"})

    def test_a_pickup_order_is_not_by_tables(self):
        self.serving()
        Order.objects.filter(pk=self.order.pk).update(channel=Order.Channel.PICKUP)
        self.order.refresh_from_db()
        notify_staff_about_new_order(self.order)
        self.assertTrue({"anna_w", "bohdan_w"} <= self.got(
            StaffNotification.Category.ORDER_CREATED))

    def test_a_call_a_bill_request_and_a_new_visit(self):
        self.serving()
        request_staff_assistance(partner_id=self.partner.id, telegram_id=GUEST_TG,
                                 call_target="waiter", call_target_label="Официант")
        self.assertEqual(self.got(StaffNotification.Category.GUEST_CALL),
                         {"orders_manager", "shop_owner", "anna_w"})
        request = SimpleNamespace(
            partner_id=self.partner.id, bill_id=None, table=self.two, table_id=self.two.pk,
            guest=SimpleNamespace(staff_label=lambda: "Guest"),
            get_request_type_display=lambda: "Счёт",
        )
        notify_staff_about_billing_request(request)
        self.assertEqual(self.got(StaffNotification.Category.BILLING_REQUEST),
                         {"orders_manager", "shop_owner", "bohdan_w"})
        notify_staff_about_parallel_visit(SimpleNamespace(
            partner_id=self.partner.id, table=self.three, table_id=self.three.pk))
        self.assertEqual(self.got(StaffNotification.Category.TABLE_VISIT),
                         {"orders_manager", "shop_owner", "bohdan_w"})


class ShiftPlacesTests(TablesFixture):
    def test_kept_changed_and_cleared(self):
        shift = self.put(self.anna, tables=[self.table.pk, self.two.pk], halls=[self.terrace.pk])
        self.assertEqual(set(shift.tables.all()), {self.table, self.two})
        self.assertEqual(set(shift.halls.all()), {self.terrace})
        save_shift(partner_id=self.partner.id, user=self.planner, employee_id=self.anna.pk,
                   day=MONDAY, start=time(10), end=time(18), shift_id=shift.pk)
        self.assertEqual(shift.tables.count(), 2)  # not given — kept
        self.put(self.anna, shift_id=shift.pk, tables=[], halls=[])
        self.assertEqual((shift.tables.count(), shift.halls.count()), (0, 0))

    def test_only_this_venue(self):
        other = Partner.objects.create(name="Other tables", slug="other-tables")
        foreign = Table.objects.create(partner=other, number=9, qr_token="tables_09")
        foreign_hall = Hall.objects.create(partner=other, name="Чужой")
        for places in ({"tables": [foreign.pk]}, {"halls": [foreign_hall.pk]}):
            with self.subTest(places=places), self.assertRaises(ScheduleError):
                self.put(self.anna, **places)
        self.assertFalse(StaffShift.objects.exists())

    def test_copied_with_the_week(self):
        self.put(self.anna, day=MONDAY - timedelta(days=7), tables=[self.two.pk],
                 halls=[self.terrace.pk])
        self.assertEqual(copy_week(partner_id=self.partner.id, user=self.planner, week=MONDAY),
                         (1, 0))
        copy = StaffShift.objects.get(starts_at=at(MONDAY, 9))
        self.assertEqual((list(copy.tables.all()), list(copy.halls.all())),
                         ([self.two], [self.terrace]))

    def test_the_waiter_sees_the_tables(self):
        self.put(self.anna, tables=[self.two.pk, self.table.pk], halls=[self.terrace.pk])
        line = shift_lines(self.anna, now=at(MONDAY, 8))[0]
        self.assertIn("№1, №2, Терраса", line["tables"])
        self.assertIn("№1, №2, Терраса", render_schedule([line]))
        period = self.come(self.anna)
        self.assertIn("№1, №2, Терраса", clock_message(period, started=True))
        PartnerBotSettings.objects.filter(partner=self.partner).update(waiters_by_tables=False)
        self.assertEqual(shift_lines(self.anna, now=at(MONDAY, 8))[0]["tables"], "")
        self.assertNotIn("Терраса", clock_message(period, started=True))


class AdminTests(TablesFixture):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.planner)
        self.add = reverse("admin:employees_staffshift_add")

    def test_the_form_marks_tables_and_halls(self):
        page = self.client.get(self.add, {"employee": self.anna.pk, "day": MONDAY.isoformat()})
        self.assertContains(page, "Терраса")
        self.assertContains(page, 'name="tables"')
        self.client.post(self.add, {
            "employee": self.anna.pk, "day": MONDAY.isoformat(), "start": "09:00",
            "end": "18:00", "note": "", "tables": [str(self.two.pk)],
            "halls": [str(self.terrace.pk)],
        })
        shift = StaffShift.objects.get()
        self.assertEqual((list(shift.tables.all()), list(shift.halls.all())),
                         ([self.two], [self.terrace]))
        week = self.client.get(reverse("admin:employees_staffshift_changelist"),
                               {"week": MONDAY.isoformat()})
        self.assertContains(week, "№2, Терраса")

    def test_no_tables_without_the_setting(self):
        self.put(self.anna, halls=[self.terrace.pk])
        PartnerBotSettings.objects.filter(partner=self.partner).update(waiters_by_tables=False)
        page = self.client.get(self.add)
        self.assertNotContains(page, 'name="tables"')
        week = self.client.get(reverse("admin:employees_staffshift_changelist"),
                               {"week": MONDAY.isoformat()})
        self.assertNotContains(week, "Терраса")


class SettingTests(TablesFixture):
    def test_shown_with_the_schedule_and_the_tables(self):
        from apps.partners.admin import BOT_SETTINGS_SHOWN_WHEN

        self.assertEqual(set(BOT_SETTINGS_SHOWN_WHEN["waiters_by_tables"]),
                         {"module_staff_schedule_enabled", "module_tables_enabled"})
        self.assertFalse(PartnerBotSettings._meta.get_field("waiters_by_tables").default)
