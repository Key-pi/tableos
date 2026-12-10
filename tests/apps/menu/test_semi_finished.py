"""Warehouse step 5 (PQ-064, owner 2026-12-10): semi-finished goods and
preparations. A semi-finished one is a stock item with its own tech card —
for a batch, with its output; it is made in advance: «Приготовление» writes
off what it is made of (below zero if need be) and puts it in stock, a dish
takes it as any ingredient. A semi-finished one may be made of others, never
of itself."""

import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from unittest import skipUnless

from django.db import close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from apps.menu.models import (
    MenuItem,
    StockDocument,
    StockItem,
    StockMovement,
    StockProduction,
    TechCard,
    TechCardLine,
)
from apps.menu.tech_cards import TechCardError, card_cost, check_ingredient, unit_cost
from apps.menu.warehouse import WarehouseError, post_document
from apps.orders.models import Order
from apps.orders.services import create_order
from apps.users.constants import AdminAccessPreset
from apps.users.models import GuestProfile, TelegramAccount
from tests.apps.menu.test_stock import stock_module
from tests.apps.menu.test_tech_cards import card, tech_cards_module
from tests.apps.menu.test_warehouse import document
from tests.apps.users.test_admin_navigation import admin_user
from tests.webapp.test_guest_api import make_venue

G = StockItem.Unit.GRAM
PCS = StockItem.Unit.PIECE


def recipe(product, output, lines):
    """A semi-finished one's card: ``lines`` for a batch of ``output``."""

    made = TechCard.objects.create(partner_id=product.partner_id, product=product,
                                   output=Decimal(str(output)))
    for stock, amount in lines:
        TechCardLine.objects.create(card=made, stock_item=stock, amount=Decimal(str(amount)))
    return made


def stocked(partner, name, quantity=0, cost="0", unit=G, price=None):
    return StockItem.objects.create(
        partner=partner, name=name, unit=unit, quantity=Decimal(str(quantity)),
        cost=Decimal(cost), price=Decimal(price) if price is not None else None,
    )


class SemiFinishedFixture:
    def make(self, partner):
        stock_module(partner)
        tech_cards_module(partner)
        self.owner = admin_user(partner, f"sf_owner_{partner.slug}", AdminAccessPreset.OWNER,
                                owner=True)
        self.tomato = stocked(partner, "Томати", 1000, "0.10", price="0.12")
        self.salt = stocked(partner, "Сіль", 100, "0.02", price="0.05")
        self.sauce = stocked(partner, "Соус томатний")
        # 500 g of tomatoes and 20 g of salt make 450 g of sauce.
        self.sauce_card = recipe(self.sauce, 450, [(self.tomato, 500), (self.salt, 20)])

    def amounts(self, *stock):
        return [StockItem.objects.get(pk=row.pk).quantity for row in stock]

    def produce(self, *lines):
        doc = document(StockProduction, self.partner, *lines)
        post_document(document_id=doc.id, actor=self.owner)
        doc.refresh_from_db()
        return doc


class ProductionTests(SemiFinishedFixture, TestCase):
    def setUp(self):
        self.partner = make_venue("Піца")
        self.make(self.partner)

    def test_it_writes_off_what_it_is_made_of_and_puts_it_in_stock(self):
        doc = self.produce((self.sauce, 900))  # two batches
        self.assertEqual((doc.kind, doc.status),
                         (StockDocument.Kind.PRODUCTION, StockDocument.Status.POSTED))
        self.assertEqual(self.amounts(self.tomato, self.salt, self.sauce),
                         [Decimal(0), Decimal(60), Decimal(900)])
        moves = StockMovement.objects.filter(source_id=str(doc.id))
        self.assertEqual({move.reason for move in moves}, {StockMovement.Reason.PRODUCTION})
        self.assertEqual(moves.count(), 3)

    def test_its_cost_is_what_went_into_it(self):
        self.produce((self.sauce, 450))
        self.sauce.refresh_from_db()
        # (500 × 0.10 + 20 × 0.02) / 450 = 50.40 / 450
        self.assertEqual(self.sauce.cost, Decimal("0.1120"))
        StockItem.objects.filter(pk=self.tomato.pk).update(cost=Decimal("0.19"))
        self.produce((self.sauce, 450))
        self.sauce.refresh_from_db()
        # The second batch costs 95.40: the average of 900 g.
        self.assertEqual(self.sauce.cost, Decimal("0.1620"))

    def test_short_of_what_it_is_made_of_it_is_made_below_zero(self):
        StockItem.objects.filter(pk=self.tomato.pk).update(quantity=300)
        self.produce((self.sauce, 450))
        self.assertEqual(self.amounts(self.tomato, self.sauce), [Decimal(-200), Decimal(450)])

    def test_only_what_has_its_own_card(self):
        with self.assertRaisesMessage(WarehouseError, "«Сіль» — не полуфабрикат"):
            self.produce((self.salt, 10))
        self.assertEqual(self.amounts(self.salt), [Decimal(100)])

    def test_pieces_are_made_whole(self):
        base = stocked(self.partner, "Основа для піци", unit=PCS)
        recipe(base, 2, [(self.sauce, 100)])
        with self.assertRaisesMessage(WarehouseError, "без дробей"):
            self.produce((base, "1.5"))

    def test_made_of_another_one_takes_it_from_stock(self):
        flour = stocked(self.partner, "Борошно", 5000, "0.02")
        dough = stocked(self.partner, "Тісто")
        base = stocked(self.partner, "Основа для піци", unit=PCS)
        recipe(dough, 1000, [(flour, 600)])
        recipe(base, 4, [(dough, 1000), (self.sauce, 200)])
        # One document: the dough first, then the bases out of it.
        self.produce((dough, 2000), (base, 8))
        self.assertEqual(self.amounts(flour, dough, base, self.sauce),
                         [Decimal(3800), Decimal(0), Decimal(8), Decimal(-400)])
        base.refresh_from_db()
        # 8 bases: 2000 g of dough at 0.012 = 24.00, sauce had no cost yet.
        self.assertEqual(base.cost, Decimal("3.0000"))

    def test_a_dish_takes_it_as_any_ingredient(self):
        self.produce((self.sauce, 450))
        pizza = MenuItem.objects.get(partner=self.partner, name="Лате")
        MenuItem.objects.filter(pk=pizza.pk).update(available_for_pickup=True)
        card([(self.sauce, 50)], item=pizza)
        guest = GuestProfile.objects.create(
            partner=self.partner, telegram_account=TelegramAccount.objects.create(telegram_id=3)
        )
        create_order(
            partner_id=self.partner.id, guest=guest, channel=Order.Channel.PICKUP,
            payment_timing=Order.PaymentTiming.ON_RECEIPT, notify_staff=False,
            items=[{"menu_item_id": pizza.id, "item_name": pizza.name,
                    "unit_price": pizza.price, "quantity": 2}],
        )
        self.assertEqual(self.amounts(self.sauce, self.tomato), [Decimal(350), Decimal(500)])


class RecipeTests(SemiFinishedFixture, TestCase):
    def setUp(self):
        self.partner = make_venue("Піца")
        self.make(self.partner)

    def test_never_made_of_itself(self):
        dough = stocked(self.partner, "Тісто")
        base = stocked(self.partner, "Основа", unit=PCS)
        recipe(base, 4, [(dough, 1000)])
        dough_card = recipe(dough, 1000, [(self.tomato, 1)])
        crust = stocked(self.partner, "Корж", unit=PCS)
        recipe(crust, 1, [(base, 1)])  # crust → base → dough
        for product_card, stock in ((self.sauce_card, self.sauce), (dough_card, base),
                                    (dough_card, crust)):
            with self.subTest(stock.name), self.assertRaisesMessage(TechCardError, "сам"):
                check_ingredient(product_card, stock)
        check_ingredient(dough_card, self.salt)  # anything else is fine

    def test_without_the_warehouse_its_unit_costs_what_went_into_it(self):
        # (500 × 0.12 + 20 × 0.05) / 450 = 61.00 / 450
        self.assertEqual(unit_cost(self.sauce, stock_on=False).quantize(Decimal("0.0001")),
                         Decimal("0.1356"))
        pizza = MenuItem.objects.get(partner=self.partner, name="Лате")
        dish = card([(self.sauce, 50)], item=pizza)
        self.assertEqual(card_cost(dish, stock_on=False), Decimal("6.78"))
        # With «Склад» — the average of what was made (nothing yet).
        self.assertEqual(card_cost(dish, stock_on=True), Decimal("0.00"))

    def test_one_card_a_semi_finished_one_and_for_one_thing(self):
        from django.db import IntegrityError

        with self.assertRaises(IntegrityError), transaction.atomic():
            TechCard.objects.create(partner=self.partner, product=self.sauce, output=1)
        pizza = MenuItem.objects.get(partner=self.partner, name="Лате")
        with self.assertRaises(IntegrityError), transaction.atomic():
            TechCard.objects.create(partner=self.partner, product=self.salt, item=pizza,
                                    output=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TechCard.objects.create(partner=self.partner, product=self.salt)  # no output


class SemiFinishedAdminTests(SemiFinishedFixture, TestCase):
    def setUp(self):
        self.partner = make_venue("Піца")
        self.make(self.partner)
        self.client.force_login(self.owner)

    def page(self, name, *args):
        return reverse(f"admin:menu_{name}", args=args)

    def groups(self):
        navigation = self.client.get(reverse("admin:index")).context["sidebar_navigation"]
        return {str(group.get("title", "")): [str(entry["title"]) for entry in group["items"]]
                for group in navigation}

    def add_card(self, **data):
        form = {"comment": "", "lines-TOTAL_FORMS": "0", "lines-INITIAL_FORMS": "0"}
        form.update(data)
        return self.client.post(self.page("techcard_add"), form)

    def test_a_card_for_a_semi_finished_one(self):
        cheese = stocked(self.partner, "Сирна суміш")
        response = self.add_card(**{
            "product": str(cheese.pk), "output": "1000",
            "lines-TOTAL_FORMS": "1", "lines-0-stock_item": str(self.salt.pk),
            "lines-0-amount": "10", "lines-0-sort_order": "1",
        })
        self.assertEqual(response.status_code, 302, getattr(response, "context", None) and [
            response.context["adminform"].form.errors,
            [inline.formset.errors for inline in response.context["inline_admin_formsets"]],
        ])
        made = TechCard.objects.get(product=cheese)
        page = self.client.get(self.page("techcard_change", made.pk))
        self.assertContains(page, "Себестоимость партии 0.20, выход 1000 г, единица 0.0002.")

    def test_its_output_is_needed_and_only_its(self):
        cheese = stocked(self.partner, "Сирна суміш")
        response = self.add_card(product=str(cheese.pk))
        self.assertContains(response, "Укажите выход партии")
        pizza = MenuItem.objects.get(partner=self.partner, name="Лате")
        response = self.add_card(product=str(cheese.pk), item=str(pizza.pk), output="1")
        self.assertContains(response, "Техкарта — для позиции или варианта, для добавки или")
        base = stocked(self.partner, "Основа", unit=PCS)
        response = self.add_card(product=str(base.pk), output="2.5")
        self.assertContains(response, "в штуках — без дробей")
        self.assertFalse(TechCard.objects.filter(product__in=[cheese, base]).exists())

    def test_a_dishs_card_keeps_no_output(self):
        pizza = MenuItem.objects.get(partner=self.partner, name="Лате")
        response = self.add_card(item=str(pizza.pk), output="5")
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(TechCard.objects.get(item=pizza).output)

    def test_a_line_making_it_of_itself_is_refused(self):
        response = self.client.post(self.page("techcard_change", self.sauce_card.pk), {
            "product": str(self.sauce.pk), "output": "450", "comment": "",
            "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "0",
            "lines-0-stock_item": str(self.sauce.pk), "lines-0-amount": "5",
            "lines-0-sort_order": "1",
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "не может состоять сам из себя")
        self.assertEqual(self.sauce_card.lines.count(), 2)

    def test_production_is_filled_in_and_posted_by_its_button(self):
        response = self.client.post(self.page("stockproduction_add"), {
            "comment": "Ранкова заготовка",
            "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "0",
            "lines-0-stock_item": str(self.sauce.pk), "lines-0-quantity": "450",
        })
        self.assertEqual(response.status_code, 302)
        doc = StockProduction.objects.get()
        self.client.post(self.page("stockproduction_act", doc.pk), {"object_action": "post"})
        self.assertEqual(self.amounts(self.sauce, self.tomato), [Decimal(450), Decimal(500)])

    def test_production_offers_this_venues_semi_finished_ones_only(self):
        other = make_venue("Сусіди")
        stocked_other = stocked(other, "Чужий соус")
        recipe(stocked_other, 1, [(stocked(other, "Чужі томати"), 1)])
        page = self.client.get(self.page("stockproduction_add"))
        choices = page.context["inline_admin_formsets"][0].formset.forms[0] \
            .fields["stock_item"].queryset
        self.assertEqual(set(choices), {self.sauce})

    def test_production_needs_both_modules(self):
        self.assertIn("Приготовления", self.groups()["Склад"])
        for module in (stock_module, tech_cards_module):
            with self.subTest(module.__name__):
                module(self.partner, on=False)
                self.assertNotIn("Приготовления", self.groups().get("Склад", []))
                module(self.partner)

    def test_the_storekeeper_makes_it(self):
        keeper = admin_user(self.partner, "sf_keeper", AdminAccessPreset.STOREKEEPER)
        self.client.force_login(keeper)
        self.assertEqual(self.client.get(self.page("stockproduction_changelist")).status_code,
                         200)
        self.assertIn("Приготовления", self.groups()["Склад"])


@skipUnless(connection.vendor == "postgresql", "нужны построчные блокировки")
class ProductionLockTests(SemiFinishedFixture, TransactionTestCase):
    """Two productions at once take the same ingredient: neither change is
    lost (the stock items are locked after the document)."""

    def setUp(self):
        self.partner = make_venue("Locks")
        self.make(self.partner)

    def test_both_count(self):
        first = document(StockProduction, self.partner, (self.sauce, 450))
        second = document(StockProduction, self.partner, (self.sauce, 450))

        def post_second():
            close_old_connections()
            try:
                post_document(document_id=second.id, actor=self.owner)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                post_document(document_id=first.id, actor=self.owner)
                waiting = executor.submit(post_second)
                time.sleep(1)  # the second waits for the tomatoes
                self.assertFalse(waiting.done())
            waiting.result(timeout=30)
        self.assertEqual(self.amounts(self.tomato, self.sauce), [Decimal(0), Decimal(900)])
