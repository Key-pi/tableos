"""The staff screen's sale shows how many portions of a dish are left
(warehouse step 4, PQ-064, owner 2026-12-10), whether or not guests are told."""

from decimal import Decimal

from apps.menu.models import MenuItemVariant, StockItem
from tests.apps.menu.test_tech_cards import card, tech_cards_module
from tests.webapp import test_staff_stock as staff_stock


class StaffDishTests(staff_stock.StaffSaleStockTests):
    def setUp(self):
        super().setUp()
        tech_cards_module(self.partner)
        self.milk = StockItem.objects.create(partner=self.partner, name="Молоко",
                                             unit=StockItem.Unit.MILLILITRE,
                                             quantity=Decimal(1000))
        self.latte_card = card([(self.milk, 200)], item=self.latte)

    def test_the_portions_not_its_own_goods(self):
        self.assertEqual(self.latte_json()["left"], 5)  # its own goods: 7

    def test_variants(self):
        big = MenuItemVariant.objects.create(item=self.latte, name="400 мл", price="95.00",
                                             sort_order=1)
        MenuItemVariant.objects.create(item=self.latte, name="250 мл", price="80.00",
                                       sort_order=2)
        card([(self.milk, 300)], item=self.latte, variant=big)
        latte = self.latte_json()
        self.assertEqual([row["left"] for row in latte["variants"]], [3, 5])
        self.assertNotIn("left", latte)

    def test_a_card_without_ingredients_says_nothing(self):
        self.latte_card.lines.all().delete()
        self.assertNotIn("left", self.latte_json())

    # The parent's own tests stay in their module.
    test_what_is_left = None
    test_not_counted_says_nothing = None
