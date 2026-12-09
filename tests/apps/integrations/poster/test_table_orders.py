"""Orders at a table go to the Poster register, step v3.3 (owner 2026-12-09):
«Создать чек» on the Poster table, each order its own check, the waiter and
«Прийняти» from the venue's settings, the guest's phone, the table first in
the comment, one product with one choice — one line. From v3.4 the
register holds such an order (``test_table_register.py``). Poster is replaced by ``FakePoster``;
the answers copy the table check of 2026-12-09 (docs/architecture/POSTER.md,
«Итоги проверки стола»)."""

from unittest import mock

from django.test import TestCase
from django.utils import timezone

from apps.integrations.poster import orders
from apps.integrations.poster.client import PosterError
from apps.integrations.poster.models import PosterConnection, PosterOrderPush, PosterRef
from apps.integrations.poster.selectors import register_holds
from apps.menu.models import MenuItemVariant, Modifier, ModifierGroup
from apps.orders.models import Order
from apps.orders.services import (
    add_items_to_cart_for_telegram_user,
    checkout_active_cart_for_telegram_user,
    create_staff_table_order,
)
from apps.partners.models import PartnerBotSettings
from apps.tables.models import Table, TableVisit
from apps.tables.services import activate_table_session
from tests.apps.billing.test_remote_orders import TG
from tests.apps.integrations.poster.test_orders import FakePoster, OrderSetup, temporary

Push = PosterOrderPush.Status
Kind = PosterRef.Kind
Accept = PosterConnection.TableAccept
# What «Создать чек» answered on the trial account (S1, S4).
WAITING = {"id": 66, "status": 0, "sum": 200, "spotId": 1, "tableId": 0, "waiterId": 4,
           "guestsCount": 2, "serviceMode": 1, "client": {}}
IN_CHECK = {**WAITING, "id": 68, "status": 1, "tableId": 10}


class TableFixture(OrderSetup, TestCase):
    def setUp(self):
        super().setUp()
        self.table = Table.objects.create(partner=self.partner, number=3, qr_token="poster-t3")
        PosterRef.objects.create(partner=self.partner, kind=Kind.TABLE, poster_id="10",
                                 object_id=self.table.pk)
        PosterConnection.objects.filter(pk=self.connection.pk).update(
            poster_user_id=4, poster_user_name="Власник Тест")
        self.poster = FakePoster(orders=dict(WAITING))
        patcher = mock.patch.object(orders, "PosterClient", self.poster)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sit(self, table=None):
        return activate_table_session(partner_id=self.partner.id, telegram_id=TG,
                                      payload=(table or self.table).deep_link_payload)

    def checkout(self, items="PICK0001x2", comment=""):
        """The guest orders at the table from the bot; the signal after the
        commit sends it."""

        self.sit()
        add_items_to_cart_for_telegram_user(partner_id=self.partner.id, telegram_id=TG,
                                            raw_items=items)
        with self.captureOnCommitCallbacks(execute=True):
            return checkout_active_cart_for_telegram_user(
                partner_id=self.partner.id, telegram_id=TG, comment=comment)

    def sent(self):
        return [body for method, _params, body in self.poster.calls if method == "orders"]


class WhatIsSentTests(TableFixture):
    def test_a_guests_order_becomes_a_check_on_the_poster_table(self):
        order = self.checkout(comment="Без цибулі")
        push = PosterOrderPush.objects.get(order=order)
        self.assertEqual((push.status, push.transaction_id, push.incoming_order_id,
                          push.poster_status), (Push.SENT, 66, None, 0))
        [body] = self.sent()
        self.assertEqual(body["spotId"], 1)
        self.assertEqual(body["tableId"], 10)
        self.assertEqual(body["waiterId"], 4)
        self.assertEqual(body["guestsCount"], 1)
        self.assertEqual(body["serviceMode"], 1)
        self.assertFalse(body["autoAccept"])  # waits for «Прийняти» by default
        self.assertEqual(body["products"], [{"id": 1, "count": 2}])
        lines = body["comment"].split("\n")
        self.assertEqual(lines[0], "Стол 3")  # Poster drops the table while it waits
        self.assertEqual(lines[1:], ["Без цибулі", f"Botera #{order.public_id}"])
        self.assertEqual(body["client"], {"phone": "+380501112233", "firstName": "Гость Botera"})
        self.assertNotIn("price", body["products"][0])  # the register's prices

    def test_straight_into_the_check_when_the_venue_says_so(self):
        PosterConnection.objects.filter(pk=self.connection.pk).update(table_accept=Accept.AUTO)
        self.poster.answers["orders"] = dict(IN_CHECK)
        order = self.checkout()
        self.assertTrue(self.sent()[0]["autoAccept"])
        self.assertEqual(PosterOrderPush.objects.get(order=order).poster_status, 1)

    def test_the_chosen_waiter_and_the_headcount(self):
        PosterConnection.objects.filter(pk=self.connection.pk).update(
            table_waiter_id=7, table_waiter_name="Офіціант Тест")
        self.sit()
        TableVisit.objects.filter(table=self.table).update(guests_count=4)
        order = self.checkout()
        body = self.sent()[0]
        self.assertEqual((body["waiterId"], body["guestsCount"]), (7, 4))
        self.assertEqual(order.table, self.table)

    def test_a_table_with_a_name(self):
        Table.objects.filter(pk=self.table.pk).update(name="Бар")
        self.checkout()
        self.assertEqual(self.sent()[0]["comment"].split("\n")[0], "Стол 3 (Бар)")

    def test_a_second_order_is_a_second_check(self):
        first = self.checkout()
        self.poster.answers["orders"] = {**WAITING, "id": 67}
        add_items_to_cart_for_telegram_user(partner_id=self.partner.id, telegram_id=TG,
                                            raw_items="PICK0001x1")
        with self.captureOnCommitCallbacks(execute=True):
            second = checkout_active_cart_for_telegram_user(partner_id=self.partner.id,
                                                            telegram_id=TG)
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual(
            [PosterOrderPush.objects.get(order=order).transaction_id for order in (first, second)],
            [66, 67])

    def test_without_a_phone_no_client(self):
        self.guest.phone = ""
        self.guest.save(update_fields=["phone"])
        self.checkout()
        self.assertNotIn("client", self.sent()[0])


class LinesTests(TableFixture):
    def order(self, lines):
        self.sit()
        order = super().order(channel=Order.Channel.TABLE, payment="", lines=lines,
                              table=self.table, table_session=self.guest.table_sessions.first())
        return order

    def body(self, order):
        return orders.build_table_order(order, PosterConnection.objects.get(pk=self.connection.pk),
                                        "ru")

    def test_a_variant_and_add_ons(self):
        latte = MenuItemVariant.objects.create(item=self.item, name="M 350 мл", price="65.00")
        PosterRef.objects.create(partner=self.partner, kind=Kind.VARIANT, poster_id="1:2",
                                 object_id=latte.pk)
        sauce = ModifierGroup.objects.create(partner=self.partner, name="Соус")
        cream = Modifier.objects.create(group=sauce, name="Сметана", price="15.00")
        PosterRef.objects.create(partner=self.partner, kind=Kind.MODIFIER, poster_id="1:5",
                                 object_id=cream.pk)
        order = self.order([{"variant": latte,
                             "modifiers": [{"id": str(cream.pk), "name": "Сметана"}] * 2}])
        self.assertEqual(self.body(order)["products"], [
            {"id": 1, "count": 1, "modificatorId": 2, "modification": [{"id": 5, "count": 2}]},
        ])

    def test_one_product_twice_is_one_line_with_both_comments(self):
        order = self.order([{"quantity": 1}, {"quantity": 2}])
        lines = list(order.items.order_by("created_at", "id"))
        lines[0].comment, lines[1].comment = "без цибулі", "гостріше"
        for line in lines:
            line.save(update_fields=["comment"])
        self.assertEqual(self.body(order)["products"],
                         [{"id": 1, "count": 3, "comment": "без цибулі; гостріше"}])

    def test_another_choice_is_another_line(self):
        latte = MenuItemVariant.objects.create(item=self.item, name="M 350 мл", price="65.00")
        PosterRef.objects.create(partner=self.partner, kind=Kind.VARIANT, poster_id="1:2",
                                 object_id=latte.pk)
        order = self.order([{}, {"variant": latte}])
        self.assertEqual(self.body(order)["products"],
                         [{"id": 1, "count": 1}, {"id": 1, "count": 1, "modificatorId": 2}])


class NotSentTests(TableFixture):
    def test_a_table_of_botera_is_not_sent(self):
        own = Table.objects.create(partner=self.partner, number=50, qr_token="own-t50")
        self.sit(own)
        add_items_to_cart_for_telegram_user(partner_id=self.partner.id, telegram_id=TG,
                                            raw_items="PICK0001x1")
        with self.captureOnCommitCallbacks(execute=True):
            order = checkout_active_cart_for_telegram_user(partner_id=self.partner.id,
                                                           telegram_id=TG)
        self.assertFalse(PosterOrderPush.objects.filter(order=order).exists())
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.staff_messages(), [])

    def test_a_table_removed_in_poster_is_not_sent(self):
        PosterRef.objects.filter(kind=Kind.TABLE).update(removed_in_poster=True)
        order = self.checkout()
        self.assertFalse(PosterOrderPush.objects.filter(order=order).exists())

    def test_poster_disconnected_nothing_is_queued(self):
        PosterConnection.objects.filter(pk=self.connection.pk).update(
            status=PosterConnection.Status.DISCONNECTED)
        order = self.checkout()
        self.assertFalse(PosterOrderPush.objects.filter(order=order).exists())

    def test_without_a_waiter_the_staff_hear_why(self):
        PosterConnection.objects.filter(pk=self.connection.pk).update(poster_user_id=None)
        order = self.checkout()
        push = PosterOrderPush.objects.get(order=order)
        self.assertEqual(push.status, Push.FAILED)
        self.assertIn("официант", push.last_error)
        self.assertEqual(self.sent(), [])
        [(title, message)] = self.staff_messages()
        self.assertIn(order.public_id, title)
        self.assertIn("официант", message)

    def test_an_item_not_from_poster_is_not_sent(self):
        """Unlinked between the checkout and the push: since v3.5 the guest
        cannot order Botera's own item at a Poster table at all."""

        self.sit()
        add_items_to_cart_for_telegram_user(partner_id=self.partner.id, telegram_id=TG,
                                            raw_items="PICK0001x1")
        with self.captureOnCommitCallbacks() as callbacks:
            order = checkout_active_cart_for_telegram_user(partner_id=self.partner.id,
                                                           telegram_id=TG)
        PosterRef.objects.filter(kind=Kind.PRODUCT).delete()
        with self.captureOnCommitCallbacks(execute=True):
            for callback in callbacks:
                callback()
        push = PosterOrderPush.objects.get(order=order)
        self.assertEqual(push.status, Push.FAILED)
        self.assertIn("Бургер", push.last_error)

    def test_poster_refusing_is_failed(self):
        self.poster.answers["orders"] = PosterError("products cannot be duplicated", code=99,
                                                    http_status=404)
        order = self.checkout()
        push = PosterOrderPush.objects.get(order=order)
        self.assertEqual(push.status, Push.FAILED)
        self.assertIn("products cannot be duplicated", push.last_error)


class StaffOrderTests(TableFixture):
    def test_the_staffs_order_goes_straight_into_the_check(self):
        """Accepted when the waiter made it: no «Прийняти» at the register."""

        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_floor_plan_enabled=True, module_table_orders_enabled=True)
        waiter = self.cashier.employee_profile
        with self.captureOnCommitCallbacks(execute=True):
            order = create_staff_table_order(
                partner_id=self.partner.id, actor=waiter, table_id=self.table.pk,
                items=[{"menu_item_id": str(self.item.pk), "quantity": 1}],
            )
        self.assertEqual(order.status, Order.Status.ACCEPTED)
        [body] = self.sent()
        self.assertTrue(body["autoAccept"])
        self.assertNotIn("client", body)  # the anonymous guest of the visit


class RepeatTests(TableFixture):
    def setUp(self):
        super().setUp()
        later = mock.patch.object(orders, "_retry_later")
        self.later = later.start()
        self.addCleanup(later.stop)

    def test_an_unclear_answer_looks_for_the_check_first(self):
        self.poster.answers["orders"] = temporary()
        order = self.checkout()
        push = PosterOrderPush.objects.get(order=order)
        self.assertEqual(push.status, Push.UNKNOWN)

        def open_checks(params, body):
            return [{"transaction_id": "55", "spot_id": "1", "transaction_comment": "чужий"},
                    {"transaction_id": "66", "spot_id": "1",
                     "transaction_comment": f"Стол 3\nBotera #{order.public_id}"}]

        self.poster.answers["dash.getTransactions"] = open_checks
        self.assertEqual(orders.push_order(push.pk), Push.SENT)
        push.refresh_from_db()
        self.assertEqual(push.transaction_id, 66)
        self.assertEqual(len(self.sent()), 1)  # no second check

    def test_not_found_is_sent_again(self):
        self.poster.answers["orders"] = [temporary(), dict(WAITING)]
        self.poster.answers["dash.getTransactions"] = lambda params, body: []
        order = self.checkout()
        push = PosterOrderPush.objects.get(order=order)
        self.assertEqual(orders.push_order(push.pk), Push.SENT)
        self.assertEqual(len(self.sent()), 2)


class HeldTests(TableFixture):
    def test_the_register_holds_a_table_order_from_v34(self):
        order = self.checkout()
        self.assertEqual(PosterOrderPush.objects.get(order=order).status, Push.SENT)
        self.assertTrue(register_holds(Order.objects.get(pk=order.pk)))
        self.assertLess(PosterOrderPush.objects.get(order=order).sent_at, timezone.now())
