"""«Мой график» on the staff screen (PQ-066, step 1): a tab of its own while
the module «Графики сотрудников» is on; each employee sees only their own
shifts."""

from datetime import time, timedelta

from apps.employees.schedule import save_shift
from apps.menu.catalog import local_now
from apps.partners.models import PartnerBotSettings
from apps.users.models import User
from tests.webapp.test_staff_api import WAITER_TG, StaffFixture


class StaffScheduleTests(StaffFixture):
    def test_the_tab_and_my_shifts(self):
        self.assertFalse(self.staff_call("state", user_id=WAITER_TG)[1]["rights"]["schedule"])
        status, body = self.staff_call("schedule", user_id=WAITER_TG)
        self.assertEqual(status, 403)
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_staff_schedule_enabled=True)
        self.assertTrue(self.staff_call("state", user_id=WAITER_TG)[1]["rights"]["schedule"])
        root = User.objects.create_superuser(username="root_api", password="x",
                                             email="r@example.com")
        tomorrow = local_now(self.partner).date() + timedelta(days=1)
        save_shift(partner_id=self.partner.id, user=root, employee_id=self.waiter.pk,
                   day=tomorrow, start=time(10), end=time(16))
        save_shift(partner_id=self.partner.id, user=root, employee_id=self.owner.pk,
                   day=tomorrow, start=time(8), end=time(12))
        status, body = self.staff_call("schedule", user_id=WAITER_TG)
        self.assertEqual(status, 200, body)
        self.assertEqual([shift["time"] for shift in body["shifts"]], ["10:00–16:00"])

    def test_in_and_out(self):
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_staff_schedule_enabled=True)
        status, body = self.staff_call("clock", {"action": "in"}, user_id=WAITER_TG)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["on_shift"])
        self.assertTrue(body["message"])  # in the employee's language
        status, body = self.staff_call("clock", {"action": "in"}, user_id=WAITER_TG)
        self.assertEqual(status, 400)
        status, body = self.staff_call("clock", {"action": "out"}, user_id=WAITER_TG)
        self.assertEqual((status, body["on_shift"]), (200, False))
        self.assertEqual(self.staff_call("clock", {"action": "nap"}, user_id=WAITER_TG)[0], 400)
