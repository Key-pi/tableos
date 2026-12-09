"""The guest's Poster discount in checkout (PQ-061, v2.4 part 2; owner
2026-12-08, docs/architecture/POSTER.md, «7. Скидка Poster в боте»).

The register gives the discount of the guest's Poster card; the bot shows
the same in the order's sum, so the guest pays what they saw: on receipt the
register takes the same sum, paid in advance the order goes to the register
at the discounted prices. Per line to the kopeck, on the lines with their
variants and add-ons, not on «без скидки» and not on delivery (discount
check 2026-12-08). What the guest's card gives is read from
``PosterGuestDiscount`` (``loyalty.py`` asks Poster before); nothing known
for a day — no discount and the guest is told it was not checked."""

from datetime import timedelta
from decimal import Decimal

from apps.billing.models import Bill, BillAdjustment, Payment
from apps.billing.remote_orders import (
    StaleQuoteError,
    record_register_payment,
    save_guest_delivery_address,
)
from apps.integrations.poster import orders
from apps.integrations.poster.models import (
    PosterConnection,
    PosterGuestDiscount,
    PosterOrderPush,
    PosterRef,
)
from apps.menu.models import MenuItem
from apps.orders.models import Order, OrderItem
from apps.orders.repositories import OrderRepository
from apps.orders.services import (
    add_items_to_cart_for_telegram_user,
    switch_cart_channel_for_telegram_user,
)
from bot.handlers.staff import _render_order_card
from core.i18n import texts
from tests.apps.billing.test_remote_orders import NOON, TG
from tests.apps.integrations.poster.test_checkout import CheckoutFixture
from tests.apps.integrations.poster.test_staff_side import new_order_message

PREPAID = Order.PaymentTiming.PREPAID
DELIVERY = Order.Channel.DELIVERY
Kind = PosterRef.Kind


class DiscountFixture(CheckoutFixture):
    """2 × «Бургер» 200 грн from Poster in the cart; the guest's phone
    +380 50 111-22-33."""

    def setUp(self):
        super().setUp()
        self._cart(2)

    def know(self, percent="10.00", *, at=NOON, phone="380501112233", account="kava"):
        PosterGuestDiscount.objects.update_or_create(
            partner=self.partner, guest=self.guest,
            defaults={"account": account, "phone": phone, "poster_client_id": 7,
                      "percent": Decimal(percent), "checked_at": at},
        )

    def poster_item(self, poster_id, name, price, *, no_discount=False):
        item = MenuItem.objects.create(
            partner=self.partner, category=self.item.category, public_id=f"PST{poster_id:05d}",
            name=name, price=price, sort_order=3,
        )
        PosterRef.objects.create(partner=self.partner, kind=Kind.PRODUCT, poster_id=str(poster_id),
                                 object_id=item.pk, no_discount=no_discount)
        return item

    def add(self, item, quantity=1):
        add_items_to_cart_for_telegram_user(
            partner_id=self.partner.id, telegram_id=TG, raw_items=f"{item.public_id}x{quantity}",
        )

    def only(self, item, quantity):
        """A cart of this item alone."""

        from apps.orders.models import CartItem

        CartItem.objects.filter(cart__guest=self.guest).delete()
        self.add(item, quantity)


class QuoteTests(DiscountFixture):
    def test_the_guests_discount_is_in_the_sum(self):
        self.know("10.00")
        quote = self.quote()
        self.assertEqual(
            (quote.items_total, quote.client_discount, quote.client_discount_percent,
             quote.client_discount_unchecked, quote.total, quote.to_pay),
            (Decimal("400.00"), Decimal("40.00"), Decimal("10.00"), False, Decimal("360.00"),
             Decimal("360.00")),
        )

    def test_no_card_or_no_discount(self):
        self.know("0.00")
        quote = self.quote()
        self.assertEqual((quote.client_discount, quote.client_discount_unchecked, quote.total),
                         (Decimal("0.00"), False, Decimal("400.00")))

    def test_not_checked(self):
        # Poster did not answer and nothing is known for a day (owner 2026-12-08).
        for case in ("none", "old", "phone", "account"):
            with self.subTest(case=case):
                PosterGuestDiscount.objects.all().delete()
                if case == "old":
                    self.know(at=NOON - timedelta(days=1))
                elif case == "phone":
                    self.know(phone="380675554433")
                elif case == "account":
                    self.know(account="other")
                quote = self.quote()
                self.assertEqual(
                    (quote.client_discount, quote.client_discount_unchecked, quote.total),
                    (Decimal("0.00"), True, Decimal("400.00")),
                )

    def test_within_a_day(self):
        self.know(at=NOON - timedelta(days=1) + timedelta(seconds=1))
        self.assertEqual(self.quote().client_discount, Decimal("40.00"))

    def test_a_no_discount_item_is_left_out(self):
        coffee = self.poster_item(3, "Капучино", "30.00", no_discount=True)
        self.add(coffee, 1)
        self.know("10.00")
        quote = self.quote()
        self.assertEqual((quote.items_total, quote.client_discount, quote.total),
                         (Decimal("430.00"), Decimal("40.00"), Decimal("390.00")))

    def test_delivery_is_not_discounted(self):
        switch_cart_channel_for_telegram_user(partner_id=self.partner.id, telegram_id=TG,
                                              channel=DELIVERY)
        save_guest_delivery_address(partner_id=self.partner.id, telegram_id=TG,
                                    address="вул. Тестова, 1")
        self.know("10.00")
        quote = self.quote(channel=DELIVERY)
        self.assertEqual((quote.items_total, quote.delivery_fee, quote.client_discount,
                          quote.total),
                         (Decimal("400.00"), Decimal("50.00"), Decimal("40.00"), Decimal("410.00")))

    def test_per_line_to_the_kopeck(self):
        # As the register, per line, half up: 12.25 at 10 % — 1.225 → 1.23; 3 × 12.20
        # at 7 % — 2.562 → 2.56, but a line's discount divides by its count (Poster
        # takes a product once in an order, at one price — trial account 2026-12-09):
        # 2.55, the kopeck that does not divide stays with the price.
        for price, quantity, percent, expected in (("12.25", 1, "10.00", "1.23"),
                                                   ("12.20", 3, "7.00", "2.55"),
                                                   ("19.95", 2, "10.00", "3.98"),
                                                   ("19.99", 3, "10.00", "6.00")):
            with self.subTest(price=price):
                MenuItem.objects.filter(pk=self.item.pk).update(price=price)
                self.only(self.item, quantity)
                self.know(percent)
                self.assertEqual(self.quote().client_discount, Decimal(expected))

    def test_not_when_the_order_stays_in_botera(self):
        self.know("10.00")
        self.disconnect()
        quote = self.quote()
        self.assertEqual((quote.client_discount, quote.client_discount_unchecked),
                         (Decimal("0.00"), False))

    def test_not_with_botera_own_items(self):
        # «Меню Poster и свои позиции»: such an order stays in Botera, the register
        # never sees it.
        self.mode(PosterConnection.MenuMode.WITH_OWN)
        self.add(self.own, 1)
        self.know("10.00")
        quote = self.quote()
        self.assertEqual((quote.client_discount, quote.client_discount_unchecked, quote.total),
                         (Decimal("0.00"), False, Decimal("450.00")))


class PlaceTests(DiscountFixture):
    def test_the_order_and_its_bill(self):
        self.know("10.00")
        order = self.checkout(total="360.00", to_pay="360.00")
        self.assertEqual((order.subtotal_amount, order.discount_amount, order.total_amount),
                         (Decimal("400.00"), Decimal("40.00"), Decimal("360.00")))
        line = OrderItem.objects.get(order=order, kind=OrderItem.Kind.ITEM)
        self.assertEqual(line.discount_amount, Decimal("40.00"))
        bill = Bill.objects.get(bill_orders__order=order)
        self.assertEqual((bill.subtotal_amount, bill.discount_amount, bill.total_amount),
                         (Decimal("400.00"), Decimal("40.00"), Decimal("360.00")))
        record = BillAdjustment.objects.get(bill=bill)
        self.assertEqual(
            (record.kind, record.actor, record.total_before, record.total_after),
            (BillAdjustment.Kind.CLIENT_DISCOUNT, None, Decimal("400.00"), Decimal("360.00")),
        )
        self.assertEqual((record.payload["percent"], record.payload["discount"],
                          record.payload["poster_client_id"]), ("10.00", "40.00", 7))
        self.assertIn("10", record.reason_text)

    def test_each_line_keeps_its_own(self):
        juice = self.poster_item(4, "Сік", "35.50")
        coffee = self.poster_item(3, "Капучино", "30.00", no_discount=True)
        self.add(juice, 3)
        self.add(coffee, 1)
        self.know("10.00")
        # 400 + 106.50 + 30 = 536.50; −40.00 − 10.65.
        order = self.checkout(total="485.85", to_pay="485.85")
        discounts = dict(OrderItem.objects.filter(order=order).values_list("item_name",
                                                                           "discount_amount"))
        self.assertEqual(discounts, {"Бургер": Decimal("40.00"), "Сік": Decimal("10.65"),
                                     "Капучино": Decimal("0.00")})
        self.assertEqual(order.discount_amount, Decimal("50.65"))

    def test_staff_see_the_discount(self):
        self.know("10.00")
        order = self.checkout(total="360.00", to_pay="360.00")
        message = new_order_message(order)
        self.assertIn("Скидка клиента Poster 10.00 %: −40.00 грн.", message)
        self.assertIn("Оплата при получении: 360.00 грн — её примут на кассе Poster.", message)
        with texts("ru"):
            card = _render_order_card(
                OrderRepository.by_public_id_for_partner(self.partner.id, order.public_id))
        self.assertIn("Скидка клиента Poster: −40.00 грн (сумма уже с ней)", card)
        self.assertIn("Сумма: <b>360.00 грн</b>", card)

    def test_without_a_discount_nothing_is_recorded(self):
        order = self.checkout()  # nothing known: the full sum, as the guest saw it
        self.assertEqual(order.discount_amount, Decimal("0.00"))
        self.assertFalse(BillAdjustment.objects.exists())
        self.assertNotIn("Скидка клиента", new_order_message(order))

    def test_a_changed_discount_is_a_new_sum(self):
        self.know("10.00")
        self.quote()
        self.know("15.00")  # Poster said something else since
        with self.assertRaises(StaleQuoteError):
            self.checkout(total="360.00", to_pay="360.00")
        self.assertFalse(Order.objects.exists())

    def test_the_register_takes_the_same_sum(self):
        """On receipt the register gives the same discount: its money pays the
        bill, no «Разница с чеком кассы»."""

        self.know("10.00")
        order = self.checkout(total="360.00", to_pay="360.00")
        record_register_payment(order=order, method=Payment.Method.CASH, provider_code="poster",
                                reference="12", note="Оплачен на кассе Poster, чек №12.",
                                register_paid=Decimal("360.00"))
        bill = Bill.objects.get(bill_orders__order=order)
        self.assertEqual(bill.status, Bill.Status.PAID)
        self.assertEqual(list(BillAdjustment.objects.values_list("kind", flat=True)),
                         [BillAdjustment.Kind.CLIENT_DISCOUNT])


class SentWithTheDiscountTests(DiscountFixture):
    """Paid in advance the register gives no discount (spike P6, K6): the
    order goes there at the discounted prices, the payment — the discounted
    sum."""

    def test_paid_in_advance_at_the_discounted_prices(self):
        self.know("10.00")
        self.checkout(payment=PREPAID, total="360.00", to_pay="360.00")
        [body] = self.poster.created()
        self.assertEqual(body["products"], [{"product_id": "1", "count": 2, "price": 18000}])
        self.assertEqual(body["payment"], {"type": 1, "sum": 36000, "currency": "UAH"})
        self.assertIn("Оплачено переводом: 360.00 грн", body["comment"])

    def test_a_line_that_would_not_divide(self):
        # 2 × 19.95 at 10 %: the register's 3.99 does not divide by 2; Poster refuses a
        # product twice in an order («products cannot be duplicated», 2026-12-09), so
        # the discount is 3.98 and the line goes at 17.96 — the check is the transfer.
        MenuItem.objects.filter(pk=self.item.pk).update(price="19.95")
        self.only(self.item, 2)
        self.know("10.00")
        self.checkout(payment=PREPAID, total="35.92", to_pay="35.92")
        body = self.poster.created()[0]
        self.assertEqual(body["products"], [{"product_id": "1", "count": 2, "price": 1796}])
        self.assertEqual(body["payment"]["sum"], 3592)

    def test_a_discount_that_does_not_divide_is_not_sent(self):
        # Never made by checkout (``_line_discount``); kept from Poster's refusal.
        order = self.order(payment=PREPAID, lines=[{"quantity": 2}])
        OrderItem.objects.filter(order=order).update(discount_amount="0.01")
        with self.captureOnCommitCallbacks(execute=True):
            orders.queue_order(order.pk)
        push = PosterOrderPush.objects.get(order=order)
        self.assertEqual(push.status, PosterOrderPush.Status.FAILED)
        self.assertIn("не делится на количество", push.last_error)
        self.assertEqual(self.poster.created(), [])

    def test_on_receipt_the_register_gives_it_itself(self):
        self.know("10.00")
        self.checkout(total="360.00", to_pay="360.00")
        body = self.poster.created()[0]
        self.assertEqual(body["products"], [{"product_id": "1", "count": 2}])
        self.assertNotIn("payment", body)
