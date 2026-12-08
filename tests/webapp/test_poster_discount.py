"""The guest's Poster discount in the Mini App's checkout (PQ-061, v2.4
part 2; owner 2026-12-08): the same as in the bot. Poster is
``FakePoster``."""

from decimal import Decimal
from unittest import mock

from apps.integrations.poster import loyalty
from apps.integrations.poster.client import PosterError
from apps.integrations.poster.models import PosterRef
from apps.orders.models import Order
from apps.partners.models import PartnerBotSettings
from tests.apps.integrations.poster.test_loyalty import card
from tests.apps.integrations.poster.test_menu_sync import connect
from tests.apps.integrations.poster.test_orders import FakePoster
from tests.webapp.test_guest_api import MiniAppFixture


class MiniAppDiscountTests(MiniAppFixture):
    """«Лате» 80 грн from Poster; the guest's card — 10 %."""

    def setUp(self):
        super().setUp()
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            pickup_pay_on_receipt=True,
        )
        connect(self.partner)
        PosterRef.objects.create(partner=self.partner, kind=PosterRef.Kind.PRODUCT,
                                 poster_id="1", object_id=self.latte.pk)
        self.cards = [card(phone="+380 50 111 2233")]
        self.lookup = FakePoster(**{"clients.getClients": lambda params, body: self.cards})
        patcher = mock.patch.object(loyalty, "PosterClient", self.lookup)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.choose("pickup")
        self.add_latte()
        status, body = self.call("details", {"phone": "+380501112233"})
        self.assertEqual(status, 200, body)

    def quote(self):
        status, body = self.call("checkout")
        self.assertEqual(status, 200, body)
        return body

    def test_the_checkout_shows_the_discount(self):
        quote = self.quote()
        self.assertEqual(
            (quote["items_total"], quote["client_discount"], quote["total"], quote["to_pay"]),
            ("80.00", "8.00", "72.00", "72.00"),
        )
        self.assertIn("10", quote["client_discount_label"])
        self.assertEqual(quote["client_discount_note"], "")
        status, body = self.call("place", {
            "slot": "now", "payment": "on_receipt",
            "expected_total": quote["total"], "expected_to_pay": quote["to_pay"],
        })
        self.assertEqual(status, 200, body)
        order = Order.objects.get(public_id=body["order"])
        self.assertEqual((order.discount_amount, order.total_amount),
                         (Decimal("8.00"), Decimal("72.00")))

    def test_not_checked(self):
        self.lookup.answers["clients.getClients"] = PosterError("Poster did not answer in time",
                                                               temporary=True)
        status, quote = self.call("checkout", language="ru")
        self.assertEqual(status, 200, quote)
        self.assertEqual((quote["client_discount"], quote["total"]), ("0.00", "80.00"))
        self.assertIn("не удалось проверить", quote["client_discount_note"])
