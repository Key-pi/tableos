"""Tables through Poster, step v3.5 (owner 2026-12-09: the money of a table
is taken only at the register): where the venue's tables come from its
Poster, Botera's own items, sizes and add-ons are not sold at a table — an
order with them would stay in Botera and be paid there — whatever «Меню в
боте» says for pickup; the staff's «Новый заказ» says the order went to the
register; a table is not closed while the register holds its order, and the
staff hear why."""

from unittest import mock

from apps.integrations.poster.models import PosterConnection, PosterRef
from apps.integrations.poster.selectors import table_register_accept
from apps.menu.catalog import not_sold_in, sold_in_channels
from apps.menu.models import MenuItem, MenuItemVariant, Modifier, ModifierGroup
from apps.menu.options import choices_for
from apps.menu.repositories import MenuItemRepository
from apps.notifications.models import StaffNotification
from apps.orders.models import Order
from apps.orders.services import (
    OrderFlowError,
    add_items_to_cart_for_telegram_user,
    add_menu_item_for_telegram_user,
    checkout_active_cart_for_telegram_user,
    create_staff_table_order,
    resolve_staff_order_lines,
)
from apps.partners.models import PartnerBotSettings
from apps.tables.models import Table
from apps.tables.services import TableSessionError, can_close_table_session, close_table_visit
from tests.apps.billing.test_remote_orders import TG
from tests.apps.integrations.poster.test_table_orders import IN_CHECK, TableFixture

Kind = PosterRef.Kind
Mode = PosterConnection.MenuMode
Accept = PosterConnection.TableAccept
TABLE, PICKUP = Order.Channel.TABLE, Order.Channel.PICKUP


class OwnMenuFixture(TableFixture):
    """«Бургер» is Poster's product 1; «Морс» is Botera's own item; table 3
    is Poster's table 10."""

    def setUp(self):
        super().setUp()
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_options_enabled=True)
        self.own = MenuItem.objects.create(
            partner=self.partner, category=self.item.category, public_id="OWN00001",
            name="Морс", price="50.00", sort_order=2,
        )

    def disconnect(self):
        PosterConnection.objects.filter(pk=self.connection.pk).update(
            status=PosterConnection.Status.DISCONNECTED)

    def reconnect(self):
        PosterConnection.objects.filter(pk=self.connection.pk).update(
            status=PosterConnection.Status.ACTIVE)


class OwnItemsTests(OwnMenuFixture):
    def test_own_items_are_not_sold_at_a_poster_table(self):
        self.assertEqual(not_sold_in([self.item, self.own], TABLE), {self.own.id})
        self.assertNotIn(TABLE, sold_in_channels([self.own])[self.own.id])
        self.assertIn(TABLE, sold_in_channels([self.item])[self.item.id])
        listed = set(MenuItemRepository.active_for_partner(self.partner.id, channel=TABLE))
        self.assertEqual(listed, {self.item})

    def test_whatever_the_menu_mode_of_pickup(self):
        PosterConnection.objects.filter(pk=self.connection.pk).update(menu_mode=Mode.WITH_OWN)
        self.assertEqual(not_sold_in([self.own], PICKUP), set())
        self.assertEqual(not_sold_in([self.own], TABLE), {self.own.id})

    def test_without_poster_tables_own_items_are_sold_there(self):
        PosterRef.objects.filter(kind=Kind.TABLE).update(removed_in_poster=True)
        self.assertEqual(not_sold_in([self.own], TABLE), set())
        PosterRef.objects.filter(kind=Kind.TABLE).update(removed_in_poster=False)
        self.disconnect()
        self.assertEqual(not_sold_in([self.own], TABLE), set())

    def test_the_guest_cannot_add_one(self):
        self.sit()
        with self.assertRaises(OrderFlowError):
            add_items_to_cart_for_telegram_user(partner_id=self.partner.id, telegram_id=TG,
                                                raw_items="OWN00001x1")
        with self.assertRaises(OrderFlowError):
            add_menu_item_for_telegram_user(partner_id=self.partner.id, telegram_id=TG,
                                            item_public_id="OWN00001")

    def test_a_cart_filled_before_is_checked_at_checkout(self):
        self.disconnect()
        self.sit()
        add_items_to_cart_for_telegram_user(partner_id=self.partner.id, telegram_id=TG,
                                            raw_items="PICK0001x1, OWN00001x1")
        self.reconnect()
        with self.assertRaisesMessage(OrderFlowError, "Морс"):
            checkout_active_cart_for_telegram_user(partner_id=self.partner.id, telegram_id=TG)
        self.assertFalse(Order.objects.exists())


class OwnChoicesTests(OwnMenuFixture):
    def setUp(self):
        super().setUp()
        self.poster_group = ModifierGroup.objects.create(
            partner=self.partner, name="Соус", min_choices=0, max_choices=1)
        self.poster_group.items.add(self.item)
        self.sauce = Modifier.objects.create(
            partner=self.partner, group=self.poster_group, name="Сирний", price="10.00")
        PosterRef.objects.create(partner=self.partner, kind=Kind.MODIFIER_GROUP, poster_id="3",
                                 object_id=self.poster_group.pk)
        PosterRef.objects.create(partner=self.partner, kind=Kind.MODIFIER, poster_id="3:7",
                                 object_id=self.sauce.pk)
        self.own_group = ModifierGroup.objects.create(
            partner=self.partner, name="Подача", min_choices=0, max_choices=1)
        self.own_group.items.add(self.item)
        self.plate = Modifier.objects.create(
            partner=self.partner, group=self.own_group, name="На тарілці", price="0.00")

    def test_only_poster_s_add_ons_and_sizes_at_the_table(self):
        groups = [entry.group.name for entry in choices_for(self.item, channel=TABLE).groups]
        self.assertEqual(groups, ["Соус"])
        MenuItemVariant.objects.create(item=self.item, name="Дитячий", price="150.00")
        self.assertEqual(choices_for(self.item, channel=TABLE).variants, [])

    def test_an_own_add_on_chosen_before_is_checked_at_checkout(self):
        self.disconnect()
        self.sit()
        add_menu_item_for_telegram_user(partner_id=self.partner.id, telegram_id=TG,
                                        item_public_id="PICK0001", modifier_ids=[self.plate.id])
        self.reconnect()
        with self.assertRaisesMessage(OrderFlowError, "больше нельзя заказать так"):
            checkout_active_cart_for_telegram_user(partner_id=self.partner.id, telegram_id=TG)


class StaffTabletTests(OwnMenuFixture):
    def setUp(self):
        super().setUp()
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_floor_plan_enabled=True, module_table_orders_enabled=True)

    def test_the_staff_cannot_order_an_own_item_at_a_poster_table(self):
        with self.assertRaisesMessage(OrderFlowError, "Морс"):
            resolve_staff_order_lines(partner_id=self.partner.id, items=[
                {"menu_item_id": str(self.own.pk), "quantity": 1}])
        with self.assertRaises(OrderFlowError):
            create_staff_table_order(
                partner_id=self.partner.id, actor=self.cashier.employee_profile,
                table_id=self.table.pk, items=[{"menu_item_id": str(self.own.pk), "quantity": 1}],
            )
        self.assertFalse(Order.objects.exists())

    def test_nor_an_own_add_on(self):
        group = ModifierGroup.objects.create(partner=self.partner, name="Подача",
                                             min_choices=0, max_choices=1)
        group.items.add(self.item)
        plate = Modifier.objects.create(partner=self.partner, group=group, name="На тарілці",
                                        price="0.00")
        with self.assertRaises(OrderFlowError):
            resolve_staff_order_lines(partner_id=self.partner.id, items=[
                {"menu_item_id": str(self.item.pk), "quantity": 1, "modifier_ids": [plate.id]}])

    def test_at_the_counter_everything_still_sells(self):
        lines = resolve_staff_order_lines(partner_id=self.partner.id, channel="counter", items=[
            {"menu_item_id": str(self.own.pk), "quantity": 1}])
        self.assertEqual(lines[0]["item_name"], "Морс")


class NewOrderLineTests(TableFixture):
    def message(self, order):
        return StaffNotification.objects.get(
            order=order, category=StaffNotification.Category.ORDER_CREATED).message

    def test_the_staff_hear_it_waits_for_the_register(self):
        order = self.checkout()
        message = self.message(order)
        self.assertIn("кассу Poster", message)
        self.assertIn("«Прийняти»", message)

    def test_straight_into_the_check(self):
        PosterConnection.objects.filter(pk=self.connection.pk).update(table_accept=Accept.AUTO)
        self.poster.answers["orders"] = dict(IN_CHECK)
        message = self.message(self.checkout())
        self.assertIn("сразу в чеке стола", message)
        self.assertNotIn("«Прийняти»", message)

    def test_nothing_said_where_it_stays_in_botera(self):
        own = Table.objects.create(partner=self.partner, number=50, qr_token="own-t50")
        self.sit(own)
        add_items_to_cart_for_telegram_user(partner_id=self.partner.id, telegram_id=TG,
                                            raw_items="PICK0001x1")
        with self.captureOnCommitCallbacks(execute=True):
            order = checkout_active_cart_for_telegram_user(partner_id=self.partner.id,
                                                           telegram_id=TG)
        self.assertNotIn("Poster", self.message(order))

    def test_nor_for_a_line_not_from_poster(self):
        order = self.checkout()
        self.assertEqual(table_register_accept(order), Accept.WAIT)
        PosterRef.objects.filter(kind=Kind.PRODUCT).delete()
        self.assertIsNone(table_register_accept(order))

    def test_nor_without_a_waiter(self):
        PosterConnection.objects.filter(pk=self.connection.pk).update(poster_user_id=None)
        self.assertNotIn("кассу Poster", self.message(self.checkout()))


class ClosingTests(TableFixture):
    def setUp(self):
        super().setUp()
        mock.patch("apps.orders.services.send_guest_order_status_update").start()
        self.addCleanup(mock.patch.stopall)

    def test_a_table_is_not_closed_while_the_register_holds_its_order(self):
        order = self.checkout()
        session = order.table_session
        can_close, reason = can_close_table_session(session)
        self.assertFalse(can_close)
        self.assertIn("касса Poster", reason)
        with self.assertRaisesMessage(TableSessionError, "касса Poster"):
            close_table_visit(session.visit)

    def test_an_order_of_botera_unpaid_keeps_the_old_words(self):
        own = Table.objects.create(partner=self.partner, number=50, qr_token="own-t50")
        self.sit(own)
        add_items_to_cart_for_telegram_user(partner_id=self.partner.id, telegram_id=TG,
                                            raw_items="PICK0001x1")
        with self.captureOnCommitCallbacks(execute=True):
            order = checkout_active_cart_for_telegram_user(partner_id=self.partner.id,
                                                           telegram_id=TG)
        can_close, reason = can_close_table_session(order.table_session)
        self.assertFalse(can_close)
        self.assertNotIn("Poster", reason)
        with self.assertRaises(TableSessionError) as caught:
            close_table_visit(order.table_session.visit)
        self.assertNotIn("Poster", str(caught.exception))
