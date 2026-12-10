"""Warehouse step 2 (PQ-064, owner 2026-12-10): «Осталось мало» is each stock
item's own; a menu row may sell goods already in the warehouse, one piece a
piece — two rows may sell the same goods."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from unittest import skipUnless

from django.db import OperationalError, close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from apps.billing.services import cancel_order
from apps.menu.models import MenuItem, MenuItemVariant, StockItem, StockMovement
from apps.menu.stock import (
    LOW,
    StockError,
    choose_stock_item,
    count_stock,
    ensure_stock_items,
    item_state,
    items_in_stock_state,
    left,
    row_state,
)
from apps.orders.models import Order
from apps.orders.services import OrderFlowError, create_order
from apps.users.constants import AdminAccessPreset
from apps.users.models import GuestProfile, TelegramAccount
from tests.apps.menu.test_options import options_module
from tests.apps.menu.test_stock import stock_module
from tests.apps.menu.test_stock_admin import form_data
from tests.apps.users.test_admin_navigation import admin_user
from tests.stock import set_stock, stock_of
from tests.webapp.test_guest_api import make_venue


class SaleFixture(TestCase):
    def setUp(self):
        self.partner = make_venue("Shop")
        stock_module(self.partner)
        options_module(self.partner)
        self.category = MenuItem.objects.filter(partner=self.partner).first().category
        self.cola = StockItem.objects.create(partner=self.partner, name="Кола 0,5", quantity=3)
        self.drink = self.item("Кола")
        self.combo = self.item("Комбо")
        self.guest = GuestProfile.objects.create(
            partner=self.partner, telegram_account=TelegramAccount.objects.create(telegram_id=5)
        )

    def item(self, name):
        return MenuItem.objects.create(
            partner=self.partner, category=self.category, name=name, price="50.00",
            track_stock=True, available_for_pickup=True,
        )

    def order(self, *lines):
        return create_order(
            partner_id=self.partner.id, guest=self.guest, channel=Order.Channel.PICKUP,
            payment_timing=Order.PaymentTiming.ON_RECEIPT, notify_staff=False,
            items=[{"menu_item_id": item.id, "item_name": item.name, "unit_price": item.price,
                    "quantity": quantity} for item, quantity in lines],
        )

    def refreshed(self, row):
        return type(row).objects.select_related("stock_item").get(pk=row.pk)


class LowLevelTests(SaleFixture):
    def test_each_stock_item_has_its_own(self):
        set_stock(self.drink, 8)
        self.assertEqual(row_state(self.refreshed(self.drink)), "")  # 8 > 5
        StockItem.objects.filter(pk=self.refreshed(self.drink).stock_item_id).update(low_level=10)
        self.assertEqual(row_state(self.refreshed(self.drink)), "low")
        self.assertEqual(self.cola.low_level, 5)  # a new one: 5

    def test_a_card_is_low_only_when_no_variant_has_plenty(self):
        shirt = self.item("Футболка")
        size_m = set_stock(MenuItemVariant.objects.create(item=shirt, name="M", price="5"), 8)
        size_l = set_stock(MenuItemVariant.objects.create(item=shirt, name="L", price="5"), 20)
        StockItem.objects.filter(pk__in=[size_m.stock_item_id, size_l.stock_item_id]).update(
            low_level=10
        )
        variants = [self.refreshed(size_m), self.refreshed(size_l)]
        self.assertEqual(item_state(shirt, variants), "")
        StockItem.objects.filter(pk=size_l.stock_item_id).update(quantity=9)
        variants = [self.refreshed(size_m), self.refreshed(size_l)]
        self.assertEqual(item_state(shirt, variants), "low")
        low = items_in_stock_state(MenuItem.objects.filter(partner=self.partner), LOW)
        self.assertIn(shirt, low)

    def test_the_start_page_counts_by_each_ones_level(self):
        set_stock(self.drink, 8)
        set_stock(self.combo, 8)
        StockItem.objects.filter(pk=self.refreshed(self.drink).stock_item_id).update(low_level=10)
        low = items_in_stock_state(MenuItem.objects.filter(partner=self.partner), LOW)
        self.assertEqual(set(low), {self.drink})
        low = items_in_stock_state(MenuItem.objects.filter(partner=self.partner), LOW,
                                   variants=False)
        self.assertEqual(set(low), {self.drink})


class SharedGoodsTests(SaleFixture):
    def setUp(self):
        super().setUp()
        choose_stock_item(item=self.drink, stock_item=self.cola)
        choose_stock_item(item=self.combo, stock_item=self.cola)

    def test_two_rows_sell_the_same_goods(self):
        self.assertEqual((left(self.refreshed(self.drink)), left(self.refreshed(self.combo))),
                         (3, 3))
        order = self.order((self.drink, 1), (self.combo, 2))
        self.cola.refresh_from_db()
        self.assertEqual(self.cola.quantity, 0)
        cancel_order(order=order)
        self.cola.refresh_from_db()
        self.assertEqual(self.cola.quantity, 3)
        self.assertEqual(StockMovement.objects.filter(stock_item=self.cola).count(), 4)

    def test_together_they_cannot_take_more_than_there_is(self):
        with self.assertRaisesMessage(OrderFlowError, "меньше"):
            self.order((self.drink, 2), (self.combo, 2))
        self.cola.refresh_from_db()
        self.assertEqual(self.cola.quantity, 3)

    def test_the_warehouse_name_stays(self):
        ensure_stock_items(self.drink)
        self.cola.refresh_from_db()
        self.assertEqual(self.cola.name, "Кола 0,5")

    def test_back_to_its_own_goods(self):
        choose_stock_item(item=self.drink, stock_item=None)
        drink = self.refreshed(self.drink)
        self.assertNotEqual(drink.stock_item_id, self.cola.id)
        self.assertEqual((drink.stock_item.name, left(drink), drink.stock_item.menu_named),
                         ("Кола", 0, True))
        own = drink.stock_item_id
        choose_stock_item(item=self.drink, stock_item=None)  # already its own
        self.assertEqual(self.refreshed(self.drink).stock_item_id, own)

    def test_a_shared_one_is_not_renamed_by_either_row(self):
        choose_stock_item(item=self.combo, stock_item=None)
        own = self.refreshed(self.combo).stock_item
        choose_stock_item(item=self.drink, stock_item=own)  # now shared
        MenuItem.objects.filter(pk=self.drink.pk).update(name="Пепсі")
        ensure_stock_items(MenuItem.objects.get(pk=self.drink.pk))
        own.refresh_from_db()
        self.assertEqual(own.name, "Комбо")

    def test_one_made_on_the_first_change_follows_its_row(self):
        cap = self.item("Кепка")
        count_stock(item=cap, variant=None, quantity=2)
        MenuItem.objects.filter(pk=cap.pk).update(name="Панама")
        ensure_stock_items(MenuItem.objects.get(pk=cap.pk))
        self.assertEqual(self.refreshed(cap).stock_item.name, "Панама")

    def test_only_this_venues_goods_in_pieces(self):
        cheese = StockItem.objects.create(partner=self.partner, name="Сир",
                                          unit=StockItem.Unit.GRAM)
        theirs = StockItem.objects.create(partner=make_venue("Other"), name="Кола")
        for stock in (cheese, theirs):
            with self.subTest(stock.name), self.assertRaises(StockError):
                choose_stock_item(item=self.drink, stock_item=stock)
        self.assertEqual(self.refreshed(self.drink).stock_item_id, self.cola.id)


class ChoiceAdminTests(SaleFixture):
    def setUp(self):
        super().setUp()
        self.owner = admin_user(self.partner, "sale_owner", AdminAccessPreset.OWNER, owner=True)
        self.client.force_login(self.owner)
        set_stock(self.drink, 2)
        self.drink.refresh_from_db()

    def page(self, item):
        response = self.client.get(reverse("admin:menu_menuitem_change", args=[item.pk]))
        self.assertEqual(response.status_code, 200)
        return response

    def save(self, item, data):
        response = self.client.post(reverse("admin:menu_menuitem_change", args=[item.pk]), data)
        self.assertEqual(response.status_code, 302)

    def test_the_choice_offers_this_venues_goods_in_pieces(self):
        StockItem.objects.create(partner=self.partner, name="Сир", unit=StockItem.Unit.GRAM)
        StockItem.objects.create(partner=make_venue("Other"), name="Чужа кола")
        field = self.page(self.drink).context["adminform"].form.fields["stock_choice"]
        self.assertEqual(set(field.queryset),
                         {self.cola, self.refreshed(self.drink).stock_item})
        self.assertEqual(self.page(self.drink).context["adminform"].form["stock_choice"]
                         .value(), self.drink.stock_item_id)

    def test_choosing_goods_from_the_warehouse(self):
        own = self.drink.stock_item_id
        data = form_data(self.page(self.drink))
        data["stock_choice"] = str(self.cola.pk)
        self.save(self.drink, data)
        self.assertEqual(self.refreshed(self.drink).stock_item_id, self.cola.id)
        self.assertEqual(StockItem.objects.get(pk=own).quantity, 2)  # stays where it was
        self.assertFalse(StockMovement.objects.exists())

    def test_a_variant_chooses_too(self):
        variant = MenuItemVariant.objects.create(item=self.drink, name="0,5", price="50")
        data = form_data(self.page(self.drink))
        index = next(key.split("-")[1] for key, value in data.items()
                     if key.endswith("-id") and value == str(variant.pk))
        data[f"variants-{index}-stock_choice"] = str(self.cola.pk)
        self.save(self.drink, data)
        variant.refresh_from_db()
        self.assertEqual(variant.stock_item_id, self.cola.id)

    def test_the_level_is_each_ones_own_in_the_warehouse(self):
        response = self.client.post(
            reverse("admin:menu_stockitem_change", args=[self.cola.pk]),
            {"name": "Кола 0,5", "unit": "pcs", "low_level": "2"},
        )
        self.assertEqual(response.status_code, 302)
        self.cola.refresh_from_db()
        self.assertEqual(self.cola.low_level, 2)
        listed = self.client.get(reverse("admin:menu_stockitem_changelist") + "?left=low")
        # The cola (3 > its 2) has plenty; the drink's own (2 <= 5) has little.
        self.assertEqual({row.pk for row in listed.context["cl"].result_list},
                         {self.drink.stock_item_id})


@skipUnless(connection.vendor == "postgresql", "PostgreSQL row locks")
class ChooseLockTests(TransactionTestCase):
    """Choosing locks the menu row as an order does (an order links a row
    without goods under that lock)."""

    def setUp(self):
        self.partner = make_venue("Locks")
        self.item = MenuItem.objects.create(
            partner=self.partner, name="Кола", price="50.00", track_stock=True,
            category=MenuItem.objects.filter(partner=self.partner).first().category,
        )
        self.cola = StockItem.objects.create(partner=self.partner, name="Кола 0,5")

    def _row_free(self):
        def attempt():
            close_old_connections()
            try:
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute("SELECT id FROM menu_menuitem WHERE id = %s "
                                   "FOR NO KEY UPDATE NOWAIT", [self.item.id])
                return True
            except OperationalError:
                return False
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(attempt).result()

    def test_the_row_is_locked(self):
        with transaction.atomic():
            choose_stock_item(item=self.item, stock_item=self.cola)
            self.assertFalse(self._row_free())
        self.assertTrue(self._row_free())
        with transaction.atomic():
            choose_stock_item(item=self.item, stock_item=self.cola)  # nothing to change
            self.assertFalse(self._row_free())
        self.assertEqual(stock_of(self.item), 0)
        self.assertEqual(Decimal(self.cola.low_level), 5)
