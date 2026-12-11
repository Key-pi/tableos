"""Notifications by the shift (PQ-066, step 3; owner 2026-12-11): with the
module «Графики сотрудников» on, orders, their statuses, guest calls, bill
requests and a new visit at a busy table go to the staff on shift (they
pressed «Начать смену»); the owner and managers get them always. When none
of the others who would get it is on shift — everyone gets it, as before.
Security, schedule and «the order did not reach Poster» go as before."""

from types import SimpleNamespace

from django.test import TestCase
from django.utils import timezone

from apps.employees.models import EmployeeProfile, WorkPeriod
from apps.employees.timesheet import clock_in, clock_message, only_on_shift
from apps.notifications.models import StaffNotification
from apps.notifications.services import (
    notify_partner_owners,
    notify_staff_about_billing_request,
    notify_staff_about_order_problem,
    notify_staff_about_parallel_visit,
    request_staff_assistance,
)
from apps.orders.models import Order
from apps.orders.services import (
    _create_staff_notifications_for_status_change,
    notify_staff_about_new_order,
)
from apps.partners.models import PartnerBotSettings
from apps.users.models import AdminAccessProfile, TelegramAccount, User
from tests.apps.notifications import test_notifications as notification_tests

GUEST_TG = 701001  # the guest of the table session in the borrowed fixture


def staff(partner, username, telegram_id, role):
    user = User.objects.create_user(username=username, password="x", partner=partner, role=role)
    return EmployeeProfile.objects.create(
        partner=partner, user=user,
        telegram_account=TelegramAccount.objects.create(telegram_id=telegram_id),
    )


class ShiftNotificationFixture(TestCase):
    def setUp(self):
        notification_tests.StaffNotificationCreationTests.setUp(self)
        self.manager = self.employee  # role «Менеджер»
        PartnerBotSettings.objects.update_or_create(
            partner=self.partner, defaults={"module_staff_schedule_enabled": True},
        )
        self.owner = staff(self.partner, "shop_owner", 7730001, User.Role.OWNER)
        self.anna = staff(self.partner, "anna_w", 7730002, User.Role.WAITER)
        self.bohdan = staff(self.partner, "bohdan_w", 7730003, User.Role.WAITER)
        self.hookah = staff(self.partner, "hookah_m", 7730004, User.Role.HOOKAH_MASTER)
        self.order = Order.objects.create(
            partner=self.partner, guest=self.session.guest, table=self.table,
            table_session=self.session, status=Order.Status.NEW,
            subtotal_amount="120.00", total_amount="120.00",
        )

    def on_shift(self, employee):
        return clock_in(partner_id=self.partner.id, employee_id=employee.pk)

    def module(self, on):
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_staff_schedule_enabled=on)

    def got(self, category):
        return set(StaffNotification.objects.filter(category=category).values_list(
            "employee__user__username", flat=True))

    def everyone(self):
        return EmployeeProfile.objects.filter(partner=self.partner)

    def names(self, employees):
        return {employee.user.username for employee in employees}


class OnlyOnShiftTests(ShiftNotificationFixture):
    def test_the_owner_managers_and_those_on_shift(self):
        self.on_shift(self.anna)
        self.assertEqual(self.names(only_on_shift(self.everyone(), self.partner.id)),
                         {"orders_manager", "shop_owner", "anna_w"})

    def test_nobody_on_shift_means_everyone(self):
        self.assertEqual(only_on_shift(self.everyone(), self.partner.id).count(), 5)
        # The owner or a manager on shift is not «somebody on shift».
        self.on_shift(self.owner)
        self.on_shift(self.manager)
        self.assertEqual(only_on_shift(self.everyone(), self.partner.id).count(), 5)

    def test_a_closed_mark_is_not_a_shift(self):
        self.on_shift(self.anna)
        WorkPeriod.objects.filter(employee=self.anna).update(ended_at=timezone.now())
        self.on_shift(self.bohdan)
        self.assertEqual(self.names(only_on_shift(self.everyone(), self.partner.id)),
                         {"orders_manager", "shop_owner", "bohdan_w"})

    def test_without_the_module_everyone(self):
        self.on_shift(self.anna)
        self.module(False)
        self.assertEqual(only_on_shift(self.everyone(), self.partner.id).count(), 5)

    def test_the_venue_owner_by_the_admin_profile_always(self):
        cashier = staff(self.partner, "owner_cashier", 7730005, User.Role.CASHIER)
        AdminAccessProfile.objects.create(user=cashier.user, partner=self.partner,
                                          is_partner_owner=True)
        self.on_shift(self.anna)
        self.assertIn("owner_cashier",
                      self.names(only_on_shift(self.everyone(), self.partner.id)))

    def test_only_this_venue_counts(self):
        other = notification_tests.Partner.objects.create(name="Other", slug="other-shift")
        PartnerBotSettings.objects.update_or_create(
            partner=other, defaults={"module_staff_schedule_enabled": True})
        stranger = staff(other, "stranger", 7730006, User.Role.WAITER)
        clock_in(partner_id=other.id, employee_id=stranger.pk)
        # The waiter on shift elsewhere does not narrow this venue.
        self.assertEqual(only_on_shift(self.everyone(), self.partner.id).count(), 5)


class SendersTests(ShiftNotificationFixture):
    def test_a_new_order(self):
        self.on_shift(self.anna)
        notify_staff_about_new_order(self.order)
        self.assertEqual(self.got(StaffNotification.Category.ORDER_CREATED),
                         {"orders_manager", "shop_owner", "anna_w"})

    def test_a_new_order_nobody_on_shift(self):
        notify_staff_about_new_order(self.order)
        self.assertEqual(len(self.got(StaffNotification.Category.ORDER_CREATED)), 5)

    def test_a_status_change_by_the_one_on_shift(self):
        # Anna changes the status herself: the others off shift still do not
        # get it — she is on shift.
        self.on_shift(self.anna)
        _create_staff_notifications_for_status_change(
            order=self.order, from_status=Order.Status.NEW, to_status=Order.Status.ACCEPTED,
            actor_user=self.anna.user,
        )
        self.assertEqual(self.got(StaffNotification.Category.ORDER_STATUS_CHANGED),
                         {"orders_manager", "shop_owner"})

    def test_a_guest_call_by_its_own_people(self):
        # A waiter on shift does not take the hookah call away from the
        # hookah master off shift: none of those it is for is on shift.
        self.on_shift(self.anna)
        request_staff_assistance(partner_id=self.partner.id, telegram_id=GUEST_TG,
                                 call_target="hookah", call_target_label="Кальян")
        self.assertEqual(self.got(StaffNotification.Category.GUEST_CALL),
                         {"orders_manager", "shop_owner", "hookah_m"})
        StaffNotification.objects.all().delete()
        request_staff_assistance(partner_id=self.partner.id, telegram_id=GUEST_TG,
                                 call_target="waiter", call_target_label="Официант")
        self.assertEqual(self.got(StaffNotification.Category.GUEST_CALL),
                         {"orders_manager", "shop_owner", "anna_w"})

    def test_a_bill_request_and_a_new_visit(self):
        self.on_shift(self.anna)
        request = SimpleNamespace(
            partner_id=self.partner.id, bill_id=None, table=self.table, table_id=self.table.pk,
            guest=SimpleNamespace(staff_label=lambda: "Guest"),
            get_request_type_display=lambda: "Счёт",
        )
        notify_staff_about_billing_request(request)
        self.assertEqual(self.got(StaffNotification.Category.BILLING_REQUEST),
                         {"orders_manager", "shop_owner", "anna_w"})
        notify_staff_about_parallel_visit(SimpleNamespace(partner_id=self.partner.id,
                                                          table=self.table,
                                                          table_id=self.table.pk))
        self.assertEqual(self.got(StaffNotification.Category.TABLE_VISIT),
                         {"orders_manager", "shop_owner", "anna_w"})

    def test_poster_problems_and_security_as_before(self):
        self.on_shift(self.anna)
        notify_staff_about_order_problem(self.order, title=lambda: "Poster",
                                         message=lambda: "Не дошёл")
        self.assertIn("bohdan_w", self.got(StaffNotification.Category.ORDER_STATUS_CHANGED))
        AdminAccessProfile.objects.create(user=self.owner.user, partner=self.partner,
                                          is_partner_owner=True)
        notify_partner_owners(partner_id=self.partner.id, title=lambda: "t",
                              message=lambda: "m")
        self.assertEqual(self.got(StaffNotification.Category.SECURITY), {"shop_owner"})


class ClockMessageTests(ShiftNotificationFixture):
    def test_the_employee_is_told_what_comes_now(self):
        self.assertIn("приходят", clock_message(self.on_shift(self.anna), started=True))
        self.assertNotIn("приходят", clock_message(self.on_shift(self.manager), started=True))
        self.module(False)  # the press is refused without the module; the text alone
        period = WorkPeriod.objects.get(employee=self.anna)
        self.assertNotIn("приходят", clock_message(period, started=True))
