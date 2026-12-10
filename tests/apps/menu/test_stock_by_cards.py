"""Warehouse step 4 (PQ-064, owner 2026-12-10): with «Склад» and «Техкарты»
on, a portion made by a tech card takes its ingredients — always, the card
wins over the item's own goods; an add-on's card adds. «Блюдо — «нет в
наличии», когда ингредиента не хватает на порцию» is off by default: then a
dish is sold always and the ingredients may go below zero; on — the guest
sees «нет в наличии» and online checkout is refused, the till still sells.
"""

import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from unittest import skipUnless

from django.db import close_old_connections, connection, transaction
from django.test import TransactionTestCase

from apps.billing.counter_sales import sell_at_counter
from apps.billing.models import Payment
from apps.billing.services import cancel_order, refund_bill_lines
from apps.menu.models import (
    MenuItem,
    MenuItemVariant,
    Modifier,
    ModifierGroup,
    StockItem,
    StockMovement,
)
from apps.menu.options import ItemChoices
from apps.menu.stock import item_state, left, row_state, shown_left
from apps.menu.tech_cards import mark_dishes, portions, selling_by_cards
from apps.orders.models import Order
from apps.orders.services import OrderFlowError, create_order
from apps.partners.models import PartnerBotSettings
from apps.users.models import GuestProfile, TelegramAccount, User
from tests.apps.billing.test_counter_sale import make_staff
from tests.apps.menu.test_options import options_module
from tests.apps.menu.test_stock import stock_module
from tests.apps.menu.test_tech_cards import card, tech_cards_module
from tests.stock import set_stock, stock_of
from tests.webapp.test_guest_api import MiniAppFixture, make_venue

G = StockItem.Unit.GRAM
ML = StockItem.Unit.MILLILITRE


def hide_short(partner, on=True):
    PartnerBotSettings.objects.filter(partner=partner).update(tech_cards_hide_short=on)


class ByCardsFixture:
    """Лате (80.00): 18 г кави і 200 мл молока на порцію."""

    def by_cards(self, partner):
        stock_module(partner)
        tech_cards_module(partner)
        options_module(partner)
        self.latte = MenuItem.objects.get(partner=partner, name="Лате")
        MenuItem.objects.filter(pk=self.latte.pk).update(available_for_pickup=True)
        self.latte.refresh_from_db()
        self.coffee = StockItem.objects.create(partner=partner, name="Кава", unit=G,
                                               quantity=Decimal(100))
        self.milk = StockItem.objects.create(partner=partner, name="Молоко", unit=ML,
                                             quantity=Decimal(1000))
        self.latte_card = card([(self.coffee, 18), (self.milk, 200)], item=self.latte)

    def amounts(self, *stock):
        return [StockItem.objects.get(pk=row.pk).quantity for row in stock]


class OrderTests(ByCardsFixture, MiniAppFixture):
    def setUp(self):
        super().setUp()
        self.by_cards(self.partner)
        self.guest = GuestProfile.objects.create(
            partner=self.partner, telegram_account=TelegramAccount.objects.create(telegram_id=4)
        )

    def order(self, *lines):
        return create_order(
            partner_id=self.partner.id, guest=self.guest, channel=Order.Channel.PICKUP,
            payment_timing=Order.PaymentTiming.ON_RECEIPT, notify_staff=False,
            items=[{"menu_item_id": item.id, "item_name": item.name, "unit_price": item.price,
                    "quantity": quantity, **extra} for item, quantity, *rest in lines
                   for extra in [rest[0] if rest else {}]],
        )

    def test_an_order_takes_the_ingredients(self):
        order = self.order((self.latte, 2))
        self.assertEqual(self.amounts(self.coffee, self.milk), [Decimal(64), Decimal(600)])
        moves = StockMovement.objects.filter(source_id=str(order.id))
        self.assertEqual({move.reason for move in moves}, {StockMovement.Reason.ORDER})
        self.assertEqual({move.item_id for move in moves}, {self.latte.id})

    def test_the_card_wins_over_the_items_own_goods(self):
        MenuItem.objects.filter(pk=self.latte.pk).update(track_stock=True)
        self.latte.refresh_from_db()
        set_stock(self.latte, 0)  # its own goods are out: the card sells it
        self.order((self.latte, 1))
        self.assertEqual(stock_of(self.latte), 0)
        self.assertEqual(self.amounts(self.coffee), [Decimal(82)])

    def test_a_variants_own_card_replaces_the_items(self):
        big = MenuItemVariant.objects.create(item=self.latte, name="400 мл", price="95.00")
        small = MenuItemVariant.objects.create(item=self.latte, name="250 мл", price="80.00")
        card([(self.coffee, 20), (self.milk, 300)], item=self.latte, variant=big)
        self.order((self.latte, 1, {"variant_id": big.id}),
                   (self.latte, 1, {"variant_id": small.id}))
        self.assertEqual(self.amounts(self.coffee, self.milk), [Decimal(62), Decimal(500)])

    def test_an_add_ons_card_adds(self):
        syrup = StockItem.objects.create(partner=self.partner, name="Сироп", unit=ML,
                                         quantity=Decimal(100))
        group = ModifierGroup.objects.create(partner=self.partner, name="Сиропи")
        caramel = Modifier.objects.create(group=group, name="Карамель", price="15.00")
        card([(syrup, 20)], modifier=caramel)
        modifiers = [{"id": caramel.id.hex, "group": "Сиропи", "name": "Карамель",
                      "price": "15.00"}]
        self.order((self.latte, 2, {"modifiers": modifiers}), (self.latte, 1, {"modifiers": [{}]}))
        self.assertEqual(self.amounts(syrup, self.coffee), [Decimal(60), Decimal(46)])

    def test_cancel_gives_them_back(self):
        order = self.order((self.latte, 2))
        cancel_order(order=order)
        self.assertEqual(self.amounts(self.coffee, self.milk), [Decimal(100), Decimal(1000)])

    def test_off_by_default_the_ingredients_go_below_zero(self):
        self.assertEqual(selling_by_cards(self.partner.id), (True, False))
        StockItem.objects.filter(pk=self.coffee.pk).update(quantity=10)
        self.order((self.latte, 1))
        self.assertEqual(self.amounts(self.coffee), [Decimal(-8)])

    def test_on_online_checkout_is_refused_and_nothing_taken(self):
        hide_short(self.partner)
        StockItem.objects.filter(pk=self.coffee.pk).update(quantity=30)
        with self.assertRaisesMessage(
            OrderFlowError, "«Лате» сейчас не приготовить — не хватает «Кава»"
        ):
            self.order((self.latte, 2))
        self.assertEqual(self.amounts(self.coffee, self.milk), [Decimal(30), Decimal(1000)])
        self.order((self.latte, 1))
        self.assertEqual(self.amounts(self.coffee), [Decimal(12)])

    def test_on_two_dishes_count_a_shared_ingredient_together(self):
        hide_short(self.partner)
        espresso = MenuItem.objects.create(
            partner=self.partner, category=self.latte.category, name="Еспресо",
            price="45.00", available_for_pickup=True,
        )
        card([(self.coffee, 18)], item=espresso)
        StockItem.objects.filter(pk=self.coffee.pk).update(quantity=30)
        with self.assertRaisesMessage(OrderFlowError, "не хватает «Кава»"):
            self.order((self.latte, 1), (espresso, 1))
        self.assertEqual(self.amounts(self.coffee), [Decimal(30)])

    def test_without_tech_cards_the_items_own_goods_as_before(self):
        tech_cards_module(self.partner, on=False)
        hide_short(self.partner)  # kept, but works only with both modules
        MenuItem.objects.filter(pk=self.latte.pk).update(track_stock=True)
        self.latte.refresh_from_db()
        set_stock(self.latte, 5)
        self.assertEqual(selling_by_cards(self.partner.id), (False, False))
        self.order((self.latte, 2))
        self.assertEqual(stock_of(self.latte), 3)
        self.assertEqual(self.amounts(self.coffee), [Decimal(100)])


class CounterTests(ByCardsFixture, MiniAppFixture):
    def setUp(self):
        super().setUp()
        self.by_cards(self.partner)
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_quick_sale_enabled=True, module_billing_enabled=True,
        )
        self.seller = make_staff(self.partner)
        self.owner = make_staff(self.partner, role=User.Role.OWNER, telegram_id=7701009,
                                name="own")

    def sell(self, *quantities):
        return sell_at_counter(
            partner_id=self.partner.id, seller=self.seller, customer_code="",
            items=[{"menu_item_id": self.latte.id, "quantity": quantity}
                   for quantity in quantities],
            payment=Payment.Method.CASH,
        )

    def test_the_till_sells_below_zero_even_when_dishes_are_hidden(self):
        hide_short(self.partner)
        StockItem.objects.filter(pk=self.coffee.pk).update(quantity=10)
        self.sell(1)
        self.assertEqual(self.amounts(self.coffee), [Decimal(-8)])
        move = StockMovement.objects.get(stock_item=self.coffee)
        self.assertEqual((move.reason, move.actor), (StockMovement.Reason.QUICK_SALE,
                                                      self.seller.user))

    def refund(self, sale, lines, restock=True):
        return refund_bill_lines(
            bill=sale.bill, bill_item_ids=[line.id for line in lines], actor=self.owner.user,
            reason_code="input_error", method="cash", restock=restock,
        )

    def test_a_refund_with_the_tick_gives_back_its_share(self):
        sale = self.sell(1, 2)
        self.assertEqual(self.amounts(self.coffee), [Decimal(46)])
        lines = list(sale.bill.items.order_by("quantity"))
        self.refund(sale, lines[:1])  # 1 of the 3 portions
        self.assertEqual(self.amounts(self.coffee, self.milk), [Decimal(64), Decimal(600)])
        self.refund(sale, lines[1:])
        self.assertEqual(self.amounts(self.coffee, self.milk), [Decimal(100), Decimal(1000)])

    def test_a_refund_without_the_tick_gives_nothing_back(self):
        sale = self.sell(2)
        self.refund(sale, sale.bill.items.all(), restock=False)
        self.assertEqual(self.amounts(self.coffee), [Decimal(64)])


class DishTests(ByCardsFixture, MiniAppFixture):
    """What guests and staff are told of a dish."""

    def setUp(self):
        super().setUp()
        self.by_cards(self.partner)

    def marked(self, item, variants=(), *, staff=False):
        item = MenuItem.objects.get(pk=item.pk)
        variants = [MenuItemVariant.objects.select_related("stock_item").get(pk=row.pk)
                    for row in variants]
        mark_dishes(self.partner.id, [item], {item.id: ItemChoices(variants=variants)},
                    staff=staff)
        return item, variants

    def test_portions_by_the_scarcest_ingredient(self):
        StockItem.objects.filter(pk=self.milk.pk).update(quantity=Decimal("450.5"))
        self.latte_card.refresh_from_db()
        self.assertEqual(portions(self.latte_card), 2)  # coffee 5, milk 2
        StockItem.objects.filter(pk=self.coffee.pk).update(quantity=-4)
        self.assertEqual(portions(self.latte_card), 0)
        empty = card([], item=MenuItem.objects.exclude(pk=self.latte.pk)
                     .filter(partner=self.partner).first())
        self.assertIsNone(portions(empty))

    def test_off_a_dish_is_always_on_sale(self):
        StockItem.objects.filter(pk=self.coffee.pk).update(quantity=0)
        latte, _ = self.marked(self.latte)
        self.assertEqual((latte.dish, shown_left(latte), item_state(latte, on=True)),
                         (True, None, ""))

    def test_on_out_when_a_portion_cannot_be_made(self):
        hide_short(self.partner)
        StockItem.objects.filter(pk=self.coffee.pk).update(quantity=17)
        latte, _ = self.marked(self.latte)
        self.assertEqual((left(latte), item_state(latte, on=True)), (0, "out"))
        StockItem.objects.filter(pk=self.coffee.pk).update(quantity=36)
        latte, _ = self.marked(self.latte)
        # Two portions: on sale, never «осталось мало».
        self.assertEqual((left(latte), item_state(latte, on=True)), (2, ""))

    def test_the_staff_see_the_portions_while_guests_are_not_told(self):
        latte, _ = self.marked(self.latte, staff=True)
        self.assertEqual(shown_left(latte), 5)

    def test_a_variant_without_any_card_of_an_uncounted_item_is_on_sale(self):
        hide_short(self.partner)
        self.latte_card.delete()
        big = MenuItemVariant.objects.create(item=self.latte, name="400 мл", price="95.00")
        small = MenuItemVariant.objects.create(item=self.latte, name="250 мл", price="80.00")
        card([(self.coffee, 200)], item=self.latte, variant=big)  # 100 g: none
        latte, (big, small) = self.marked(self.latte, [big, small])
        self.assertEqual((row_state(big), row_state(small), item_state(latte, [big, small])),
                         ("out", "", ""))

    def test_a_variant_without_a_card_of_a_counted_item_counts_its_goods(self):
        hide_short(self.partner)
        self.latte_card.delete()
        MenuItem.objects.filter(pk=self.latte.pk).update(track_stock=True)
        big = MenuItemVariant.objects.create(item=self.latte, name="400 мл", price="95.00")
        small = set_stock(MenuItemVariant.objects.create(item=self.latte, name="250 мл",
                                                         price="80.00"), 0)
        card([(self.coffee, 18)], item=self.latte, variant=big)
        latte, (big, small) = self.marked(self.latte, [big, small])
        self.assertEqual((row_state(big), row_state(small)), ("", "out"))

    def test_nothing_without_either_module(self):
        for module in (stock_module, tech_cards_module):
            with self.subTest(module.__name__):
                module(self.partner, on=False)
                latte, _ = self.marked(self.latte)
                self.assertFalse(getattr(latte, "dish", False))
                module(self.partner)


class GuestMiniAppTests(ByCardsFixture, MiniAppFixture):
    def setUp(self):
        super().setUp()
        self.by_cards(self.partner)
        hide_short(self.partner)

    def latte_json(self):
        status, body = self.call("menu")
        self.assertEqual(status, 200, body)
        return next(row for category in body["categories"] for row in category["items"]
                    if row["id"] == self.latte.public_id)

    def test_the_menu_says_out_never_the_number(self):
        self.assertEqual(self.latte_json()["stock"], "")
        StockItem.objects.filter(pk=self.coffee.pk).update(quantity=10)
        self.assertEqual(self.latte_json()["stock"], "out")
        hide_short(self.partner, on=False)
        self.assertEqual(self.latte_json()["stock"], "")

    def test_the_variants(self):
        big = MenuItemVariant.objects.create(item=self.latte, name="400 мл", price="95.00",
                                             sort_order=1)
        MenuItemVariant.objects.create(item=self.latte, name="250 мл", price="80.00",
                                       sort_order=2)
        card([(self.coffee, 200)], item=self.latte, variant=big)
        latte = self.latte_json()
        self.assertEqual([row["stock"] for row in latte["variants"]], ["out", ""])
        self.assertEqual(latte["stock"], "")

    def test_the_cart_does_not_take_a_dish_that_cannot_be_made(self):
        StockItem.objects.filter(pk=self.coffee.pk).update(quantity=20)
        self.choose("pickup")
        status, body = self.call("cart", {"action": "add", "item": self.latte.public_id})
        self.assertEqual(status, 200, body)
        status, body = self.call("cart", {"action": "add", "item": self.latte.public_id})
        self.assertEqual(status, 400, body)
        self.assertIn("Лате", body["error"])


@skipUnless(connection.vendor == "postgresql", "нужны построчные блокировки")
class IngredientLockTests(ByCardsFixture, TransactionTestCase):
    """Checkout locks the ingredients with the goods, in one ``_lock_stock``
    (``.claude/rules/locks.md``): two orders cannot both take the last
    portion."""

    def setUp(self):
        self.partner = make_venue("Locks")
        self.by_cards(self.partner)
        hide_short(self.partner)
        self.guest = GuestProfile.objects.create(
            partner=self.partner, telegram_account=TelegramAccount.objects.create(telegram_id=6)
        )

    def order(self, telegram_id=6):
        guest = GuestProfile.objects.get_or_create(
            partner=self.partner,
            telegram_account=TelegramAccount.objects.get_or_create(telegram_id=telegram_id)[0],
        )[0]
        return create_order(
            partner_id=self.partner.id, guest=guest, channel=Order.Channel.PICKUP,
            payment_timing=Order.PaymentTiming.ON_RECEIPT, notify_staff=False,
            items=[{"menu_item_id": self.latte.id, "item_name": "Лате",
                    "unit_price": self.latte.price, "quantity": 1}],
        )

    def test_two_orders_cannot_both_take_the_last_portion(self):
        StockItem.objects.filter(pk=self.coffee.pk).update(quantity=18)

        def second():
            close_old_connections()
            try:
                self.order(telegram_id=7)
                return "made"
            except OrderFlowError:
                return "refused"
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                self.order()
                waiting = executor.submit(second)
                time.sleep(1)  # the second checkout waits for the coffee
                self.assertFalse(waiting.done())
            self.assertEqual(waiting.result(timeout=30), "refused")
        self.assertEqual(self.amounts(self.coffee), [Decimal(0)])
