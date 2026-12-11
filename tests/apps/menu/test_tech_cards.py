"""Tech cards (warehouse step 3, PQ-064, owner 2026-12-10): a module of its
own that works without «Склад»; one amount a portion; a variant's own card
replaces the item's, an add-on's card is added; an ingredient costs the
receipts' average with «Склад», else the price written on it."""

from decimal import Decimal

from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from apps.menu.models import (
    MenuItem,
    MenuItemVariant,
    Modifier,
    ModifierGroup,
    StockItem,
    TechCard,
    TechCardLine,
)
from apps.menu.tech_cards import Costing, card_for, costing
from apps.orders.models import Order
from apps.orders.services import create_order
from apps.partners.models import PartnerBotSettings
from apps.users.constants import AdminAccessPreset
from apps.users.models import GuestProfile, TelegramAccount
from tests.apps.menu.test_options import options_module
from tests.apps.menu.test_stock import stock_module
from tests.apps.users.test_admin_navigation import admin_user
from tests.webapp.test_guest_api import make_venue

G = StockItem.Unit.GRAM
ML = StockItem.Unit.MILLILITRE


def tech_cards_module(partner, on=True):
    PartnerBotSettings.objects.filter(partner=partner).update(module_tech_cards_enabled=on)


def card(lines, **target):
    made = TechCard.objects.create(
        partner_id=(target.get("item") or target.get("modifier")).partner_id, **target
    )
    for stock, amount in lines:
        TechCardLine.objects.create(card=made, stock_item=stock, amount=Decimal(str(amount)))
    return made


class TechCardFixture(TestCase):
    def setUp(self):
        self.partner = make_venue("Кав'ярня")
        tech_cards_module(self.partner)
        options_module(self.partner)
        self.latte = MenuItem.objects.get(partner=self.partner, name="Лате")  # 80.00
        self.coffee = StockItem.objects.create(partner=self.partner, name="Кава", unit=G,
                                               price=Decimal("1.20"), cost=Decimal("0.90"))
        self.milk = StockItem.objects.create(partner=self.partner, name="Молоко", unit=ML,
                                             price=Decimal("0.04"), cost=Decimal("0.05"))
        self.syrup = StockItem.objects.create(partner=self.partner, name="Сироп", unit=ML,
                                              price=Decimal("0.30"))
        self.latte_card = card([(self.coffee, 18), (self.milk, 200)], item=self.latte)


class CostTests(TechCardFixture):
    def test_without_the_warehouse_the_price_written_on_the_ingredient(self):
        portion = costing(self.latte, stock_on=False)
        # 18 × 1.20 + 200 × 0.04 = 21.60 + 8.00
        self.assertEqual((portion.cost, portion.price), (Decimal("29.60"), Decimal("80.00")))
        self.assertEqual((portion.markup, portion.cost_share), (Decimal(170), Decimal(37)))

    def test_with_the_warehouse_the_receipts_average(self):
        # 18 × 0.90 + 200 × 0.05 = 16.20 + 10.00
        self.assertEqual(costing(self.latte, stock_on=True).cost, Decimal("26.20"))

    def test_a_variants_own_card_replaces_the_items(self):
        big = MenuItemVariant.objects.create(item=self.latte, name="400 мл", price="95.00")
        small = MenuItemVariant.objects.create(item=self.latte, name="250 мл", price="80.00")
        card([(self.coffee, 18), (self.milk, 300)], variant=big, item=self.latte)
        self.assertEqual(costing(self.latte, big, stock_on=False).cost, Decimal("33.60"))
        self.assertEqual(card_for(self.latte, small), self.latte_card)
        self.assertEqual(costing(self.latte, small, stock_on=False).cost, Decimal("29.60"))

    def test_an_add_ons_card_is_added(self):
        group = ModifierGroup.objects.create(partner=self.partner, name="Сиропи")
        caramel = Modifier.objects.create(group=group, name="Карамель", price="15.00")
        plain = Modifier.objects.create(group=group, name="Без цукру", price="0.00")
        card([(self.syrup, 20)], modifier=caramel)
        portion = costing(self.latte, modifiers=[caramel, plain], stock_on=False)
        self.assertEqual((portion.cost, portion.price), (Decimal("35.60"), Decimal("95.00")))

    def test_no_card_no_costing_and_nothing_to_divide_by(self):
        other = MenuItem.objects.filter(partner=self.partner).exclude(pk=self.latte.pk).first()
        self.assertIsNone(costing(other, stock_on=False))
        self.assertIsNone(Costing(cost=Decimal(0), price=Decimal(10)).markup)
        self.assertIsNone(Costing(cost=Decimal(1), price=Decimal(0)).cost_share)

    def test_one_card_for_each(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            card([], item=self.latte)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TechCard.objects.create(partner=self.partner)  # for nothing

    def test_without_the_warehouse_selling_takes_nothing(self):
        # Step 4 takes ingredients only with «Склад» on (test_stock_by_cards).
        guest = GuestProfile.objects.create(
            partner=self.partner, telegram_account=TelegramAccount.objects.create(telegram_id=9)
        )
        MenuItem.objects.filter(pk=self.latte.pk).update(available_for_pickup=True)
        create_order(
            partner_id=self.partner.id, guest=guest, channel=Order.Channel.PICKUP,
            payment_timing=Order.PaymentTiming.ON_RECEIPT, notify_staff=False,
            items=[{"menu_item_id": self.latte.id, "item_name": "Лате",
                    "unit_price": self.latte.price, "quantity": 2}],
        )
        self.coffee.refresh_from_db()
        self.assertEqual(self.coffee.quantity, 0)


class TechCardAdminTests(TechCardFixture):
    def setUp(self):
        super().setUp()
        self.owner = admin_user(self.partner, "tc_owner", AdminAccessPreset.OWNER, owner=True)
        self.client.force_login(self.owner)

    def groups(self):
        navigation = self.client.get(reverse("admin:index")).context["sidebar_navigation"]
        return {str(group.get("title", "")): [str(entry["title"]) for entry in group["items"]]
                for group in navigation}

    def test_the_page_shows_the_cost(self):
        page = self.client.get(reverse("admin:menu_techcard_change", args=[self.latte_card.pk]))
        self.assertContains(page, "Себестоимость 29.60, цена 80.00, наценка 170%")
        listed = self.client.get(reverse("admin:menu_techcard_changelist"))
        self.assertRegex(listed.content.decode(), r"29[.,]60")

    def test_a_variants_card_takes_its_item(self):
        big = MenuItemVariant.objects.create(item=self.latte, name="400 мл", price="95.00")
        response = self.client.post(reverse("admin:menu_techcard_add"), {
            "variant": str(big.pk), "comment": "",
            "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "0",
            "lines-0-stock_item": str(self.coffee.pk), "lines-0-amount": "20",
            "lines-0-sort_order": "1",
        })
        self.assertEqual(response.status_code, 302, getattr(response, "context", None) and
                         response.context["adminform"].form.errors)
        made = TechCard.objects.get(variant=big)
        self.assertEqual((made.item, made.lines.get().amount), (self.latte, Decimal(20)))

    def test_a_second_card_for_the_same_is_refused(self):
        response = self.client.post(reverse("admin:menu_techcard_add"), {
            "item": str(self.latte.pk), "comment": "",
            "lines-TOTAL_FORMS": "0", "lines-INITIAL_FORMS": "0",
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["adminform"].form.errors)
        self.assertEqual(TechCard.objects.filter(item=self.latte).count(), 1)

    def test_a_card_is_for_something(self):
        response = self.client.post(reverse("admin:menu_techcard_add"), {
            "comment": "", "lines-TOTAL_FORMS": "0", "lines-INITIAL_FORMS": "0",
        })
        self.assertContains(response, "Выберите позицию, вариант, добавку или полуфабрикат.")

    def test_ingredients_of_this_venue_only(self):
        StockItem.objects.create(partner=make_venue("Інша"), name="Чужа кава", unit=G)
        page = self.client.get(reverse("admin:menu_techcard_add"))
        choices = page.context["inline_admin_formsets"][0].formset.forms[0] \
            .fields["stock_item"].queryset
        self.assertEqual(set(choices), {self.coffee, self.milk, self.syrup})

    def test_the_module_works_without_the_warehouse(self):
        stock_module(self.partner, on=False)
        groups = self.groups()
        self.assertIn("Техкарты", groups["Меню"])
        self.assertEqual(groups["Склад"], ["Товары и ингредиенты"])
        tech_cards_module(self.partner, on=False)
        groups = self.groups()
        self.assertNotIn("Техкарты", groups["Меню"])
        self.assertNotIn("Склад", groups)

    def test_the_ingredient_price_is_kept(self):
        response = self.client.post(
            reverse("admin:menu_stockitem_change", args=[self.syrup.pk]),
            {"name": "Сироп", "unit": "ml", "low_level": "5", "price": "0.35"},
        )
        self.assertEqual(response.status_code, 302)
        self.syrup.refresh_from_db()
        self.assertEqual(self.syrup.price, Decimal("0.35"))


class OneVenueTests(TechCardFixture):
    """Review 2026-12-11: the platform admin sees every venue's goods; a card
    or a document mixing two venues would sell from another venue's stock."""

    def setUp(self):
        super().setUp()
        from apps.users.models import User

        self.other = make_venue("Інша точка")
        self.their_milk = StockItem.objects.create(partner=self.other, name="Їхнє молоко",
                                                   unit=ML)
        self.their_item = MenuItem.objects.filter(partner=self.other).first()
        self.root = User.objects.create_superuser(username="tc_root", password="x",
                                                  email="root@example.com")
        self.client.force_login(self.root)

    def post_card(self, target: dict, stock):
        return self.client.post(reverse("admin:menu_techcard_add"), {
            "partner": str(self.partner.pk), "comment": "", **target,
            "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "0",
            "lines-0-stock_item": str(stock.pk), "lines-0-amount": "10",
            "lines-0-sort_order": "1",
        })

    def test_an_ingredient_of_another_venue(self):
        cappuccino = MenuItem.objects.exclude(pk=self.latte.pk).filter(
            partner=self.partner).first()
        response = self.post_card({"item": str(cappuccino.pk)}, self.their_milk)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(TechCard.objects.filter(item=cappuccino).exists())
        self.assertContains(response, "другого заведения")
        self.post_card({"item": str(cappuccino.pk)}, self.milk)
        self.assertTrue(TechCard.objects.filter(item=cappuccino).exists())

    def test_an_item_of_another_venue(self):
        response = self.post_card({"item": str(self.their_item.pk)}, self.milk)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(TechCard.objects.filter(item=self.their_item).exists())
        self.assertContains(response, "другого заведения")

    def test_a_document_line_of_another_venue(self):
        from apps.menu.models import StockDocumentLine, StockReceipt

        response = self.client.post(reverse("admin:menu_stockreceipt_add"), {
            "partner": str(self.partner.pk), "comment": "",
            "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "0",
            "lines-0-stock_item": str(self.their_milk.pk), "lines-0-quantity": "5",
            "lines-0-price": "1.00",
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "другого заведения")
        self.assertFalse(StockDocumentLine.objects.exists())
        self.assertFalse(StockReceipt.objects.exists())
