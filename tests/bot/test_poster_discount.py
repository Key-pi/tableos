"""The guest's Poster discount in the bot's checkout (PQ-061, v2.4 part 2;
owner 2026-12-08): the summary shows it and the sum with it; Poster is asked
off the thread the bot's database calls share; nothing known — the guest is
told it was not checked. Poster is ``FakePoster``."""

import asyncio
from decimal import Decimal
from unittest import mock

from apps.integrations.poster import loyalty
from apps.integrations.poster.client import PosterError
from apps.integrations.poster.models import PosterRef
from apps.menu.models import MenuItem
from apps.orders.models import Order
from apps.partners.models import PartnerBotSettings
from bot.handlers import profile, remote_checkout
from tests.apps.integrations.poster.test_loyalty import card
from tests.apps.integrations.poster.test_menu_sync import connect
from tests.apps.integrations.poster.test_orders import FakePoster
from tests.bot.test_remote_checkout import GUEST, PickupBotFixture, _buttons


class DiscountInTheBotTests(PickupBotFixture):
    """2 × «Суп» 150 грн from Poster; the guest's card — 10 %."""

    def setUp(self):
        super().setUp()
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            pickup_pay_transfer=False, pickup_pay_on_receipt=True,
        )
        self._set_phone()
        connect(self.partner)
        soup = MenuItem.objects.get(partner=self.partner, public_id="PB000001")
        PosterRef.objects.create(partner=self.partner, kind=PosterRef.Kind.PRODUCT,
                                 poster_id="1", object_id=soup.pk)
        self.cards = [card(phone="+380 67 123 4567")]
        self.lookup = FakePoster(**{"clients.getClients": lambda params, body: self.cards})
        patcher = mock.patch.object(loyalty, "PosterClient", self.lookup)
        patcher.start()
        self.addCleanup(patcher.stop)

    def summary(self):
        callback = self._press("rc:p:t:now")
        return callback.message.edit_text.call_args.args[0], callback

    def test_the_summary_shows_the_discount(self):
        text, _callback = self.summary()
        self.assertIn("Позиции: 300.00 грн", text)
        self.assertIn("Скидка клиента 10.00 %: −30.00 грн", text)
        self.assertIn("Сумма заказа: 270.00 грн", text)
        self.assertIn("К оплате при получении: 270.00 грн", text)
        self.assertNotIn("не удалось проверить", text)

    def test_placed_with_the_discount(self):
        _text, callback = self.summary()
        place = next(button for button in _buttons(callback.message.edit_text.call_args.kwargs[
            "reply_markup"]) if button.callback_data.startswith("rc:p:p:"))
        placed = self._press(place.callback_data)
        order = Order.objects.get(guest=self.guest)
        self.assertEqual((order.discount_amount, order.total_amount),
                         (Decimal("30.00"), Decimal("270.00")))
        self.assertIn("270.00 грн", placed.message.edit_text.call_args.args[0])

    def test_poster_is_asked_off_the_database_thread(self):
        with mock.patch.object(remote_checkout.asyncio, "to_thread",
                               wraps=asyncio.to_thread) as moved:
            self.summary()
        self.assertIs(moved.call_args.args[0], loyalty.ask)
        self.assertEqual(len([call for call in self.lookup.calls
                              if call[0] == "clients.getClients"]), 1)

    def test_not_checked(self):
        self.lookup.answers["clients.getClients"] = PosterError("Poster did not answer in time",
                                                               temporary=True)
        text, _callback = self.summary()
        self.assertIn("Скидку клиента сейчас не удалось проверить", text)
        self.assertIn("Сумма заказа: 300.00 грн", text)

    def test_no_card_says_nothing(self):
        self.cards = []
        text, _callback = self.summary()
        self.assertNotIn("Скидк", text)
        self.assertIn("Сумма заказа: 300.00 грн", text)

    def test_the_guests_order_card(self):
        _text, callback = self.summary()
        place = next(button for button in _buttons(callback.message.edit_text.call_args.kwargs[
            "reply_markup"]) if button.callback_data.startswith("rc:p:p:"))
        self._press(place.callback_data)
        order = Order.objects.get(guest=self.guest)
        text = profile._render_my_order(
            profile._load_my_order(self.partner.id, GUEST, order.public_id))
        self.assertIn("Скидка клиента: −30.00 грн", text)
        self.assertIn("Итого: 270.00 грн", text)
