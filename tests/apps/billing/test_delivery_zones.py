"""Delivery zones, step 2 of PQ-063 (owner 2026-12-09): rings around the
venue's point; each has its own fee, free from a sum, minimum order and
delivery time; the guest's point is required; past the last ring there is
no delivery."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.test import TestCase

from apps.billing.delivery_zones import distance_km, find_zone
from apps.billing.order_time import slot_code
from apps.billing.remote_orders import (
    RemoteOrderError,
    get_delivery_terms,
    get_remote_quote,
    guest_time_options,
    save_guest_delivery_location,
)
from apps.notifications.models import StaffNotification
from apps.orders.models import Order, OrderItem
from apps.partners.models import DeliveryZone
from tests.apps.billing.test_delivery import NOON, TG, D, DeliveryFixtureMixin

# The venue on Khreshchatyk; the guest's points about 1, 4 and 12 km away.
VENUE = (Decimal("50.450100"), Decimal("30.523400"))
NEAR = (Decimal("50.459100"), Decimal("30.523400"))  # 1.0 km north
MIDDLE = (Decimal("50.486100"), Decimal("30.523400"))  # 4.0 km north
FAR = (Decimal("50.558100"), Decimal("30.523400"))  # 12.0 km north


class ZoneFixture(DeliveryFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.settings.delivery_zones_enabled = True
        self.settings.delivery_origin_latitude, self.settings.delivery_origin_longitude = VENUE
        self.settings.save()
        self.near = DeliveryZone.objects.create(
            settings=self.settings, radius_km=Decimal("2.0"), fee=Decimal("40.00"),
            free_from=Decimal("500.00"), min_order=Decimal("100.00"), delivery_minutes=40,
        )
        self.middle = DeliveryZone.objects.create(
            settings=self.settings, radius_km=Decimal("5.0"), fee=Decimal("90.00"),
            min_order=Decimal("300.00"), delivery_minutes=75,
        )
        self._cart(2)  # 400.00
        self._ready_guest()

    def point(self, where):
        save_guest_delivery_location(
            partner_id=self.partner.id, telegram_id=TG, latitude=where[0], longitude=where[1]
        )

    def quote(self):
        return get_remote_quote(
            partner_id=self.partner.id, telegram_id=TG, use_bonuses=False, channel=D
        )


class GeometryTests(ZoneFixture):
    def test_distance_in_a_straight_line(self):
        self.assertAlmostEqual(distance_km(*VENUE, *NEAR), 1.0, delta=0.01)
        self.assertAlmostEqual(distance_km(*VENUE, *FAR), 12.0, delta=0.05)

    def test_the_smallest_ring_that_holds_the_point(self):
        self.assertEqual(find_zone(self.settings, *NEAR).zone, self.near)
        self.assertEqual(find_zone(self.settings, *MIDDLE).zone, self.middle)
        far = find_zone(self.settings, *FAR)
        self.assertIsNone(far.zone)
        self.assertAlmostEqual(far.distance_km, 12.0, delta=0.05)

    def test_one_ring_per_radius(self):
        with transaction.atomic(), self.assertRaises(IntegrityError):
            DeliveryZone.objects.create(settings=self.settings, radius_km=Decimal("2.0"))


class ZonePriceTests(ZoneFixture):
    def test_the_zones_fee_minimum_and_free_from(self):
        self.point(NEAR)
        quote = self.quote()
        self.assertEqual((quote.delivery_fee, quote.total, quote.delivery_problem),
                         (Decimal("40.00"), Decimal("440.00"), ""))
        self.assertEqual(quote.delivery_zone, self.near)
        self._cart(1)  # 600.00 — free in the near zone
        self.assertEqual(self.quote().delivery_fee, Decimal("0.00"))

    def test_the_farther_zone_and_its_minimum(self):
        self.point(MIDDLE)
        self.assertEqual(self.quote().delivery_fee, Decimal("90.00"))
        self.settings.delivery_zones.filter(pk=self.middle.pk).update(min_order=Decimal("500"))
        with self.assertRaisesMessage(RemoteOrderError, "500"):
            self.quote()

    def test_without_a_point_or_past_the_last_ring_the_quote_says_why(self):
        quote = self.quote()
        self.assertIn("точку", quote.delivery_problem)
        self.assertEqual(quote.delivery_fee, Decimal("0.00"))
        self.point(FAR)
        self.assertIn("5", self.quote().delivery_problem)  # «дальше 5.0 км»

    def test_the_module_price_without_zones(self):
        self.settings.delivery_zones_enabled = False
        self.settings.save()
        quote = self.quote()
        self.assertEqual((quote.delivery_fee, quote.delivery_problem, quote.delivery_zone),
                         (Decimal("60.00"), "", None))


class ZonePlacementTests(ZoneFixture):
    def test_placed_with_the_zones_fee_and_staff_see_the_zone(self):
        self.point(MIDDLE)
        order = self._place(total="490.00", to_pay="490.00")
        self.assertEqual(
            OrderItem.objects.get(order=order, kind=OrderItem.Kind.DELIVERY_FEE).unit_price,
            Decimal("90.00"),
        )
        self.assertEqual(order.delivery_latitude, MIDDLE[0])
        note = StaffNotification.objects.get(order=order).message
        self.assertIn("до 5.0 км", note)

    def test_no_order_without_a_point_or_out_of_the_zones(self):
        with self.assertRaisesMessage(RemoteOrderError, "точку"):
            self._place(total="400.00", to_pay="400.00")
        self.point(FAR)
        with self.assertRaisesMessage(RemoteOrderError, "не доставляем"):
            self._place(total="400.00", to_pay="400.00")
        self.assertFalse(Order.objects.exists())

    def test_without_the_venues_point_delivery_by_zones_waits(self):
        self.settings.delivery_origin_latitude = None
        self.settings.save()
        self.point(NEAR)
        with self.assertRaisesMessage(RemoteOrderError, "не настроена"):
            self._place(total="440.00", to_pay="440.00")


class ZoneTimeTests(ZoneFixture):
    def test_the_zones_time_is_the_first_one_to_pick(self):
        self.point(MIDDLE)  # 75 minutes instead of the module's 60
        options = guest_time_options(self.partner, TG, D, NOON)
        first = options.days[0][1][0]
        self.assertEqual(first - NOON, timedelta(minutes=75))
        self.point(NEAR)  # 40 minutes: 12:40, then 12:45 by the step
        first = guest_time_options(self.partner, TG, D, NOON).days[0][1][0]
        self.assertEqual(first - NOON, timedelta(minutes=45))

    def test_a_time_too_soon_for_the_zone_is_refused(self):
        self.point(MIDDLE)
        too_soon = slot_code(self.partner, NOON + timedelta(minutes=60))
        with self.assertRaisesMessage(RemoteOrderError, "недоступно"):
            self._place(total="490.00", to_pay="490.00", slot=too_soon)
        on_time = slot_code(self.partner, NOON + timedelta(minutes=75))
        order = self._place(total="490.00", to_pay="490.00", slot=on_time)
        self.assertEqual(order.requested_for, NOON + timedelta(minutes=75))


class ZoneTermsTests(ZoneFixture):
    def test_the_rings_then_the_guests_own(self):
        terms = get_delivery_terms(self.partner.id).describe()
        self.assertIn("до 2.0 км — 40.00 грн", terms)
        self.assertIn("до 5.0 км — 90.00 грн", terms)
        self.point(NEAR)
        own = get_delivery_terms(self.partner.id, telegram_id=TG).describe()
        self.assertIn("до 2.0 км", own)
        self.assertIn("40 минут", own)
        self.assertNotIn("90.00", own)
