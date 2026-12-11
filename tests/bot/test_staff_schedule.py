"""«🗓 Мой график» in work mode (PQ-066, step 1): the button only with the
module «Графики сотрудников»; it lists the employee's own shifts. The module
works alone and changes nothing else on the home screen."""

from datetime import time, timedelta

from django.utils import timezone

from apps.employees.models import WorkPeriod
from apps.employees.schedule import save_shift
from apps.partners.models import PartnerBotSettings
from apps.users.models import User
from bot.handlers import staff, staff_schedule
from tests.bot.test_staff_flow import StaffFlowFixture, _data


class ScheduleButtonTests(StaffFlowFixture):
    def module(self, on=True):
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_staff_schedule_enabled=on)

    def home(self):
        return _data(self._screen(self._press(staff.staff_home_callback_handler,
                                              "staffhome"))[1])

    def test_the_button_with_the_module_only(self):
        without = self.home()
        self.assertNotIn(staff_schedule.SCHEDULE_CALLBACK, without)
        self.module()
        with_it = self.home()
        self.assertIn(staff_schedule.SCHEDULE_CALLBACK, with_it)
        # Nothing else on the home screen changes.
        self.assertEqual([data for data in with_it if data != staff_schedule.SCHEDULE_CALLBACK],
                         without)

    def test_the_module_alone(self):
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_menu_enabled=False, module_orders_enabled=False, module_cart_enabled=False,
            module_tables_enabled=False, module_pickup_enabled=False,
            module_delivery_enabled=False, module_shipping_enabled=False,
            module_staff_call_enabled=False, module_billing_enabled=False,
            module_staff_schedule_enabled=True,
        )
        self.assertIn(staff_schedule.SCHEDULE_CALLBACK, self.home())

    def test_my_shifts(self):
        self.module()
        tomorrow = timezone.localdate() + timedelta(days=1)
        save_shift(partner_id=self.partner.id, user=User.objects.create_superuser(
            username="root_sched", password="x", email="r@example.com"),
            employee_id=self.owner.pk, day=tomorrow, start=time(9), end=time(18), note="бар")
        text, markup = self._screen(self._press(staff_schedule.schedule_handler,
                                                staff_schedule.SCHEDULE_CALLBACK))
        self.assertIn("09:00–18:00", text)
        self.assertIn("бар", text)
        self.assertIn("staffhome", _data(markup))

    def test_without_the_module(self):
        callback = self._press(staff_schedule.schedule_handler, staff_schedule.SCHEDULE_CALLBACK)
        self.assertTrue(callback.answer.call_args.kwargs.get("show_alert"))
        callback.message.edit_text.assert_not_called()


class ClockButtonTests(StaffFlowFixture):
    """«▶️ Начать смену» and «⏹ Закончить смену» on the same screen (step 2)."""

    def setUp(self):
        super().setUp()
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_staff_schedule_enabled=True)

    def test_in_and_out(self):
        _text, markup = self._screen(self._press(staff_schedule.schedule_handler,
                                                 staff_schedule.SCHEDULE_CALLBACK))
        self.assertIn(staff_schedule.CLOCK_IN, _data(markup))
        callback = self._press(staff_schedule.clock_handler, staff_schedule.CLOCK_IN)
        self.assertIn("Смена начата", callback.answer.call_args.args[0])
        text, markup = self._screen(callback)
        self.assertIn("На смене с", text)
        self.assertIn(staff_schedule.CLOCK_OUT, _data(markup))
        again = self._press(staff_schedule.clock_handler, staff_schedule.CLOCK_IN)
        self.assertTrue(again.answer.call_args.kwargs.get("show_alert"))
        self.assertEqual(WorkPeriod.objects.filter(employee=self.owner).count(), 1)
        callback = self._press(staff_schedule.clock_handler, staff_schedule.CLOCK_OUT)
        self.assertIn("Смена закончена", callback.answer.call_args.args[0])
        self.assertIsNotNone(WorkPeriod.objects.get(employee=self.owner).ended_at)

    def test_the_answer_fits_telegram(self):
        # Review 2026-12-11: Telegram takes up to 200 characters in the answer
        # to a button; with many tables the whole note did not fit. The note
        # stays whole on the screen.
        from unittest import mock

        long_note = ("Смена начата в 10:05. Опоздание — 12 мин. Ваши столы: "
                     + ", ".join(f"№{number}" for number in range(1, 60)) + ".")
        self.assertGreater(len(long_note), staff_schedule.ANSWER_LIMIT)
        with mock.patch.object(staff_schedule, "clock_message", return_value=long_note):
            callback = self._press(staff_schedule.clock_handler, staff_schedule.CLOCK_IN)
        answer = callback.answer.call_args.args[0]
        self.assertLessEqual(len(answer), staff_schedule.ANSWER_LIMIT)
        self.assertEqual(answer, "Смена начата в 10:05. Опоздание — 12 мин.")
        text, _markup = self._screen(callback)
        self.assertIn("№59", text)

    def test_one_long_sentence_is_cut(self):
        self.assertEqual(staff_schedule.fit_answer("Столы: " + "№1, " * 80),
                         ("Столы: " + "№1, " * 80)[:staff_schedule.ANSWER_LIMIT - 1] + "…")
        self.assertEqual(staff_schedule.fit_answer("Смена начата в 10:05."),
                         "Смена начата в 10:05.")
