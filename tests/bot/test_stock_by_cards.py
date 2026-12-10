"""Dishes made by tech cards in the bot (warehouse step 4, PQ-064, owner
2026-12-10): while the venue hides a dish short of an ingredient the guest
sees «нет в наличии»; the staff see how many portions are left."""

from decimal import Decimal

from asgiref.sync import async_to_sync

from apps.menu.models import MenuItemVariant, StockItem
from apps.partners.models import PartnerBotSettings
from bot.handlers import staff
from bot.keyboards.options import NOOP
from tests.apps.menu.test_stock_by_cards import hide_short
from tests.apps.menu.test_tech_cards import card, tech_cards_module
from tests.bot import test_staff_sale_stock as sale_stock
from tests.bot.test_guest_flow import _buttons, _data
from tests.bot.test_menu_stock import BotStockFixture
from tests.bot.test_staff_flow import _buttons as _staff_buttons
from tests.stock import set_stock

G = StockItem.Unit.GRAM


class GuestDishTests(BotStockFixture):
    def setUp(self):
        super().setUp()
        tech_cards_module(self.partner)
        hide_short(self.partner)
        self.cheese = StockItem.objects.create(partner=self.partner, name="Сир", unit=G,
                                               quantity=Decimal(100))
        # Its own goods are out (BotStockFixture), the card sells it.
        card([(self.cheese, 150)], item=self.cheesecakes)

    def test_out_when_a_portion_cannot_be_made(self):
        text, markup = self._menu()
        self.assertIn("Сырники — 220.00 грн — нет в наличии", text)
        self.assertNotIn("menuadd:FLOW0001", _data(markup))
        StockItem.objects.filter(pk=self.cheese.pk).update(quantity=300)
        text, markup = self._menu()
        self.assertNotIn("нет в наличии", text)
        self.assertNotIn("осталось мало", text)  # two portions, never «мало»
        self.assertIn("menuadd:FLOW0001", _data(markup))

    def test_a_dish_without_goods_of_its_own(self):
        type(self.cheesecakes).objects.filter(pk=self.cheesecakes.pk).update(track_stock=False)
        text, _markup = self._menu()
        self.assertIn("Сырники — 220.00 грн — нет в наличии", text)

    def test_off_the_dish_is_on_sale(self):
        hide_short(self.partner, on=False)
        text, markup = self._menu()
        self.assertNotIn("нет в наличии", text)
        self.assertIn("menuadd:FLOW0001", _data(markup))

    def test_a_variant_that_cannot_be_made_cannot_be_picked(self):
        big = MenuItemVariant.objects.create(item=self.cheesecakes, name="5 шт",
                                             price="330.00", sort_order=1)
        MenuItemVariant.objects.create(item=self.cheesecakes, name="3 шт", price="220.00",
                                       sort_order=2)
        StockItem.objects.filter(pk=self.cheese.pk).update(quantity=200)
        card([(self.cheese, 250)], item=self.cheesecakes, variant=big)
        text, markup = self.press("mo:FLOW0001")
        self.assertIn("Сырники, 3 шт", text)  # the first one that can be made
        out = next(button for button in _buttons(markup) if "5 шт" in button.text)
        self.assertEqual((out.text, out.callback_data), ("✖ 5 шт — нет в наличии", NOOP))


class StaffDishTests(sale_stock.StaffSaleStockTests):
    def setUp(self):
        super().setUp()
        tech_cards_module(self.partner)
        self.cheese = StockItem.objects.create(partner=self.partner, name="Сир", unit=G,
                                               quantity=Decimal(500))
        self.cheese_card = card([(self.cheese, 150)], item=self.item)

    def test_the_item_shows_its_portions(self):
        self.assertIn("➕ Сырники · ост. 3 — 220.00 грн", self.item_buttons())
        StockItem.objects.filter(pk=self.cheese.pk).update(quantity=1000)
        self.assertIn("➕ Сырники · ост. 6 — 220.00 грн", self.item_buttons())
        self.cheese_card.lines.all().delete()  # no ingredients: sold without counting
        self.assertIn("➕ Сырники — 220.00 грн", self.item_buttons())

    def test_variants_show_their_portions(self):
        self.cheese_card.delete()
        big = MenuItemVariant.objects.create(item=self.item, name="5 шт", price="330.00",
                                             sort_order=1)
        set_stock(MenuItemVariant.objects.create(
            item=self.item, name="3 шт", price="220.00", sort_order=2
        ), 4)
        card([(self.cheese, 250)], item=self.item, variant=big)
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            tech_cards_hide_short=False  # the staff see portions either way
        )
        callback = self._staff_callback("so:FLOW0001")
        async_to_sync(staff.staff_sale_choice_handler)(callback, self.bot, self.state)
        _text, picker = self._screen(callback)
        texts = [button.text for button in _staff_buttons(picker)]
        self.assertIn("✅ 5 шт · 330.00 · ост. 2", texts)
        self.assertIn("○ 3 шт · 220.00 · ост. 4", texts)

    def test_a_variant_sold_without_counting_shows_nothing(self):
        self.cheese_card.delete()
        type(self.item).objects.filter(pk=self.item.pk).update(track_stock=False)
        big = MenuItemVariant.objects.create(item=self.item, name="5 шт", price="330.00",
                                             sort_order=1)
        MenuItemVariant.objects.create(item=self.item, name="3 шт", price="220.00",
                                       sort_order=2)
        card([(self.cheese, 250)], item=self.item, variant=big)
        callback = self._staff_callback("so:FLOW0001")
        async_to_sync(staff.staff_sale_choice_handler)(callback, self.bot, self.state)
        _text, picker = self._screen(callback)
        texts = [button.text for button in _staff_buttons(picker)]
        self.assertIn("✅ 5 шт · 330.00 · ост. 2", texts)
        self.assertIn("○ 3 шт · 220.00", texts)

    # The parent's own tests stay in their module.
    test_the_item_shows_what_is_left = None
    test_switched_off_nothing_is_shown = None
    test_variants_show_theirs_and_none_is_refused = None
