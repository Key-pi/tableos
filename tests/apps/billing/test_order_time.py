"""The time of a pickup or delivery order, step 1 of PQ-063 (owner
2026-12-09): «Как можно скорее» while open, or a chosen day and time within
the module's hours; the step, the days ahead, how soon the first time is and
ordering while closed are the module's settings."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from datetime import timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.test import TestCase

from apps.billing.order_time import (
    ASAP,
    slot_code,
    slot_label,
    slot_moment,
    time_options,
)
from apps.billing.remote_orders import (
    RemoteOrderError,
    available_slots,
    save_guest_phone,
)
from apps.notifications.models import StaffNotification
from apps.orders.models import Order
from apps.orders.services import requested_time_label
from apps.partners.models import OpeningHours, PartnerBotSettings
from tests.apps.billing.test_remote_orders import NOON, TG, PickupFixtureMixin

KYIV = ZoneInfo("Europe/Kyiv")
PICKUP, DELIVERY = Order.Channel.PICKUP, Order.Channel.DELIVERY
# Wednesday 2026-10-21, 23:00 in Kyiv: closed.
LATE = datetime(2026, 10, 21, 20, 0, tzinfo=dt_timezone.utc)


def kyiv(day, hour, minute=0):
    return datetime(2026, 10, day, hour, minute, tzinfo=KYIV)


class TimeFixture(PickupFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        OpeningHours.objects.bulk_create(
            OpeningHours(partner=self.partner, weekday=day, opens_at=time(10), closes_at=time(22))
            for day in range(7)
        )

    def set_rules(self, **fields):
        PartnerBotSettings.objects.filter(pk=self.settings_row.pk).update(**fields)

    @property
    def settings_row(self):
        return PartnerBotSettings.objects.get(partner=self.partner)

    def days(self, channel=PICKUP, now=NOON):
        return [(day, [moment.astimezone(KYIV).strftime("%H:%M") for moment in times])
                for day, times in time_options(self.partner, channel, now).days]


class OptionsTests(TimeFixture):
    def test_as_soon_as_possible_today_and_tomorrow(self):
        options = time_options(self.partner, PICKUP, NOON)
        self.assertTrue(options.asap)
        [(today, today_times), (tomorrow, tomorrow_times)] = self.days()
        self.assertEqual((str(today), str(tomorrow)), ("2026-10-21", "2026-10-22"))
        # 12:00 + 20 minutes, up to the step of 15: 12:30; the last before 22:00.
        self.assertEqual((today_times[0], today_times[-1], len(today_times)),
                         ("12:30", "21:45", 38))
        self.assertEqual((tomorrow_times[0], tomorrow_times[-1], len(tomorrow_times)),
                         ("10:00", "21:45", 48))

    def test_the_step_the_lead_and_the_days_are_the_modules(self):
        self.set_rules(pickup_time_step=30, pickup_lead_minutes=45, pickup_days_ahead=0)
        [(_day, times)] = self.days()
        self.assertEqual((times[0], times[-1]), ("13:00", "21:30"))
        # Delivery keeps its own: an hour from now, today and tomorrow.
        delivery = self.days(DELIVERY)
        self.assertEqual((len(delivery), delivery[0][1][0]), (2, "13:00"))

    def test_choosing_a_time_switched_off(self):
        self.set_rules(pickup_time_choice=False)
        options = time_options(self.partner, PICKUP, NOON)
        self.assertEqual((options.asap, options.days), (True, ()))
        self.assertEqual(available_slots(self.partner, NOON, channel=PICKUP), (ASAP,))

    def test_closed_now_takes_nothing_by_default(self):
        options = time_options(self.partner, PICKUP, LATE)
        self.assertEqual((options.asap, options.days), (False, ()))
        self.assertEqual(available_slots(self.partner, LATE, channel=PICKUP), ())

    def test_closed_now_takes_a_time_after_opening_if_the_module_says_so(self):
        self.set_rules(pickup_when_closed=True)
        options = time_options(self.partner, PICKUP, LATE)
        self.assertFalse(options.asap)
        [(day, times)] = self.days(now=LATE)
        self.assertEqual((str(day), times[0]), ("2026-10-22", "10:00"))
        self.assertNotIn(ASAP, available_slots(self.partner, LATE, channel=PICKUP))

    def test_the_modules_own_hours(self):
        OpeningHours.objects.bulk_create(
            OpeningHours(partner=self.partner, scope=DELIVERY, weekday=day,
                         opens_at=time(11), closes_at=time(15))
            for day in range(7)
        )
        [(_today, times), _tomorrow] = self.days(DELIVERY)
        self.assertEqual((times[0], times[-1]), ("13:00", "14:45"))

    def test_without_settings_the_defaults(self):
        PartnerBotSettings.objects.filter(partner=self.partner).delete()
        self.assertEqual(self.days()[0][1][0], "12:30")


class CodeTests(TimeFixture):
    def test_a_code_is_the_venues_local_time(self):
        moment = kyiv(21, 14, 30)
        self.assertEqual(slot_code(self.partner, moment), "2610211430")
        self.assertEqual(slot_moment(self.partner, "2610211430"), moment)
        for bad in ("30", "60", "26102114", "2613211430", "abc", ""):
            with self.subTest(code=bad):
                self.assertIsNone(slot_moment(self.partner, bad))

    def test_labels(self):
        self.assertEqual(slot_label(self.partner, ASAP, NOON), "Как можно скорее")
        self.assertEqual(slot_label(self.partner, "2610211430", NOON), "Сегодня, 14:30")
        self.assertEqual(slot_label(self.partner, "2610221000", NOON), "Завтра, 10:00")
        self.assertEqual(slot_label(self.partner, "2610241000", NOON), "Сб 24.10, 10:00")


class PlacementTests(TimeFixture):
    def setUp(self):
        super().setUp()
        save_guest_phone(partner_id=self.partner.id, telegram_id=TG, phone="+380501112233")
        self._cart()

    def test_a_chosen_time(self):
        order = self._place(slot="2610211430")
        self.assertEqual(order.requested_for, kyiv(21, 14, 30))
        self.assertIn("к 14:30", StaffNotification.objects.get(order=order).message)

    def test_tomorrow_says_the_day(self):
        order = self._place(slot="2610221000")
        self.assertEqual(order.requested_for, kyiv(22, 10))
        label = requested_time_label(order)
        self.assertIn("10:00", label)
        self.assertIn("22.10", label)

    def test_as_soon_as_possible(self):
        self.assertIsNone(self._place(slot=ASAP).requested_for)

    def test_a_time_gone_by_is_refused(self):
        with self.assertRaisesMessage(RemoteOrderError, "недоступно"):
            self._place(slot="2610211215")  # sooner than the 20 minutes to cook
        self.assertFalse(Order.objects.exists())

    def test_the_old_codes_are_refused(self):
        for old in ("30", "60"):
            with self.subTest(slot=old), self.assertRaisesMessage(RemoteOrderError, "ещё раз"):
                self._place(slot=old)

    def test_closed_now_as_soon_as_possible_is_refused(self):
        self.set_rules(pickup_when_closed=True)
        with self.assertRaisesMessage(RemoteOrderError, "закрыт"):
            self._place(slot=ASAP, now=LATE)
        order = self._place(slot="2610221000", now=LATE)
        self.assertEqual(order.requested_for, kyiv(22, 10))

    def test_closed_now_without_orders_ahead(self):
        with self.assertRaisesMessage(RemoteOrderError, "закрыт"):
            self._place(slot="2610221000", now=LATE)


class SettingsTests(TimeFixture):
    def test_the_settings_are_checked(self):
        from django.core.exceptions import ValidationError

        row = self.settings_row
        row.pickup_lead_minutes = 24 * 60 + 1
        with self.assertRaises(ValidationError):
            row.full_clean()

    def test_settings_of_pickup_do_not_touch_delivery(self):
        before = self.days(DELIVERY)
        self.set_rules(pickup_time_step=60, pickup_lead_minutes=90, pickup_days_ahead=3,
                      pickup_time_choice=False, pickup_when_closed=True)
        self.assertEqual(self.days(DELIVERY), before)


def _codes_after(now, minutes):
    return now + timedelta(minutes=minutes)
