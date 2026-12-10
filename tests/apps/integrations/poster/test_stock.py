"""Poster's stock → «нет в наличии» (owner 2026-12-10): products and their
sizes with nothing left on the spot's storages are hidden, back on sale when
stock comes back; a setting of the venue, off by default; while it is on,
Poster's stock wins — Botera does not count its own stock for Poster's
items. Poster is replaced by a mock of ``stock_sync.fetch_leftovers`` (the
menu — of ``menu_sync.fetch_menu``)."""

import threading
from datetime import timedelta
from decimal import Decimal
from unittest import mock, skipUnless

import httpx
from django.db import connection as db_connection
from django.db import transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.integrations.poster import floor_sync, menu_sync, stock_sync, tasks, webhooks
from apps.integrations.poster.client import PosterClient, PosterError
from apps.integrations.poster.menu_sync import PosterSyncError, sync_menu
from apps.integrations.poster.models import PosterConnection, PosterRef, PosterWebhookEvent
from apps.integrations.poster.selectors import poster_fields
from apps.integrations.poster.services import PosterConnectError
from apps.integrations.poster.stock_sync import fetch_leftovers, set_stock_mode, sync_stock
from apps.menu.models import MenuItem, MenuItemVariant
from apps.partners.models import PartnerBotSettings
from tests.apps.integrations.poster.test_connection import _owner
from tests.apps.integrations.poster.test_menu_sync import (
    SPOT,
    TOKEN,
    category,
    connect,
    product,
    ref,
)
from tests.apps.integrations.poster.test_webhooks import SECRET, signed
from tests.webapp.test_guest_api import make_venue

Kind = PosterRef.Kind


def stocked(row, ingredient_id):
    """A product with its own stock in Poster (``ingredient_id``)."""

    return {**row, "ingredient_id": str(ingredient_id)}


def stocked_variants(row, ids):
    """Sizes with stock: the modification row carries its ``ingredient_id``."""

    row = dict(row)
    row["modifications"] = [
        {**entry, "ingredient_id": str(ids[entry["modificator_id"]])}
        for entry in row["modifications"]
    ]
    return row


def menu():
    """Water and cola (products with stock), a tech card (no stock of its
    own) and a latte whose sizes have stock."""

    categories = [category(1, "Напої"), category(2, "Кухня")]
    products = [
        stocked(product(1, "Вода", 1, 2500), 101),
        stocked(product(2, "Кола", 1, 3000), 102),
        # A tech card: even with an ``ingredient_id`` it has no stock of its own.
        stocked(product(3, "Сирники", 2, 12000, type="2"), 103),
        stocked_variants(product(6, "Лате", 1, variants=[
            (1, "S", 5500, "1"), (2, "M", 6500, "1"),
        ]), {"1": 201, "2": 202}),
    ]
    return categories, products


class StockFixture(TestCase):
    def setUp(self):
        self.partner = make_venue("Kava")
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_options_enabled=True, module_stock_enabled=True,
        )
        self.owner = _owner(self.partner, "poster_stock_owner")
        self.connection = connect(self.partner)
        self.menu = menu()
        self.left = {"101": Decimal("5"), "102": Decimal("3"), "201": Decimal("2"),
                     "202": Decimal("4")}
        patches = [
            mock.patch.object(menu_sync, "fetch_menu", side_effect=lambda token: (
                [dict(row) for row in self.menu[0]], [dict(row) for row in self.menu[1]]
            )),
            mock.patch.object(floor_sync, "fetch_floor", return_value=([], [])),
            mock.patch.object(stock_sync, "fetch_leftovers",
                              side_effect=lambda token, spot: dict(self.left)),
        ]
        self.mocks = [patch.start() for patch in patches]
        self.leftovers_mock = self.mocks[2]
        self.addCleanup(mock.patch.stopall)
        sync_menu(connection_id=self.connection.pk)

    def item(self, poster_id):
        return MenuItem.objects.get(pk=ref(self.partner, Kind.PRODUCT, poster_id).object_id)

    def variant(self, key):
        return MenuItemVariant.objects.get(pk=ref(self.partner, Kind.VARIANT, key).object_id)

    def fresh(self):
        return PosterConnection.objects.get(pk=self.connection.pk)

    def turn_on(self):
        with self.captureOnCommitCallbacks(execute=True):
            return set_stock_mode(connection_id=self.connection.pk, user=self.owner, on=True)

    def stock(self, **left):
        self.left.update({key.removeprefix("i"): Decimal(value) for key, value in left.items()})
        return sync_stock(connection_id=self.connection.pk)


class OffByDefaultTests(StockFixture):
    def test_the_menu_keeps_where_the_stock_is(self):
        self.assertEqual(ref(self.partner, Kind.PRODUCT, 1).stock_id, "101")
        self.assertEqual(ref(self.partner, Kind.PRODUCT, 3).stock_id, "")  # a tech card
        self.assertEqual(ref(self.partner, Kind.VARIANT, "6:2").stock_id, "202")
        self.assertEqual(ref(self.partner, Kind.PRODUCT, 6).stock_id, "")  # its sizes have it

    def test_off_nothing_is_read_and_nothing_hidden(self):
        self.assertFalse(self.fresh().hide_out_of_stock)
        self.left["101"] = Decimal("0")
        report = sync_stock(connection_id=self.connection.pk)
        self.assertEqual((report.hidden, report.returned), (0, 0))
        self.leftovers_mock.assert_not_called()
        self.assertTrue(self.item(1).is_available)


class HidingTests(StockFixture):
    def setUp(self):
        super().setUp()
        self.left["101"] = Decimal("0")
        self.left["102"] = Decimal("-4")  # Poster lets stock go below zero
        self.left["103"] = Decimal("0")
        self.turn_on()

    def test_nothing_left_is_hidden_the_rest_stays(self):
        self.assertFalse(self.item(1).is_available)
        self.assertFalse(self.item(2).is_available)
        self.assertTrue(self.item(3).is_available)  # a tech card is not by stock
        self.assertTrue(self.item(6).is_available)
        self.assertTrue(ref(self.partner, Kind.PRODUCT, 1).out_of_stock)
        self.assertIsNotNone(self.fresh().stock_synced_at)

    def test_stock_back_on_sale_again(self):
        report = self.stock(i101="7")
        self.assertEqual(report.returned, 1)
        self.assertTrue(self.item(1).is_available)
        self.assertFalse(ref(self.partner, Kind.PRODUCT, 1).out_of_stock)

    def test_not_in_the_answer_is_not_counted_and_not_hidden(self):
        del self.left["102"]  # zero rows come too: Poster does not count it
        self.stock()
        self.assertTrue(self.item(2).is_available)

    def test_botera_stop_list_survives(self):
        self.stock(i101="7")
        MenuItem.objects.filter(pk=self.item(1).pk).update(is_available=False)
        self.stock(i101="6")  # Poster did not change its mind
        self.assertFalse(self.item(1).is_available)

    def test_hidden_in_poster_stays_hidden_when_stock_comes_back(self):
        self.menu[1][0] = {**self.menu[1][0], "hidden": "1"}
        sync_menu(connection_id=self.connection.pk)
        self.stock(i101="7")
        self.assertFalse(self.item(1).is_available)

    def test_the_menu_does_not_bring_back_what_has_no_stock(self):
        sync_menu(connection_id=self.connection.pk)
        self.assertFalse(self.item(1).is_available)
        self.left["101"] = Decimal("2")
        sync_menu(connection_id=self.connection.pk)  # the menu brings the stock too
        self.assertTrue(self.item(1).is_available)

    def test_sizes_and_their_item(self):
        self.stock(i201="0")
        self.assertFalse(self.variant("6:1").is_available)
        self.assertTrue(self.variant("6:2").is_available)
        self.assertTrue(self.item(6).is_available)
        self.stock(i202="0")
        self.assertFalse(self.item(6).is_available)  # no size left
        self.stock(i202="1")
        self.assertTrue(self.item(6).is_available)
        self.assertTrue(self.variant("6:2").is_available)
        self.assertFalse(self.variant("6:1").is_available)
        sync_menu(connection_id=self.connection.pk)
        self.assertFalse(self.variant("6:1").is_available)  # the menu keeps the stock


class SwitchTests(StockFixture):
    def test_on_botera_does_not_count_poster_items(self):
        MenuItem.objects.filter(partner=self.partner).update(track_stock=True)
        own = MenuItem.objects.get(partner=self.partner, name="Лате", category__name="Кава")
        connection = self.turn_on()
        self.assertTrue(connection.hide_out_of_stock)
        self.assertFalse(self.item(1).track_stock)
        self.assertFalse(self.item(6).track_stock)
        own.refresh_from_db()
        self.assertTrue(own.track_stock)  # Botera's own item keeps its stock
        self.assertIn("track_stock", poster_fields(self.item(1)))
        self.assertNotIn("track_stock", poster_fields(own))

    def test_off_brings_back_what_the_stock_hid(self):
        self.left["101"] = Decimal("0")
        self.turn_on()
        self.assertFalse(self.item(1).is_available)
        set_stock_mode(connection_id=self.connection.pk, user=self.owner, on=False)
        self.assertTrue(self.item(1).is_available)
        self.assertFalse(ref(self.partner, Kind.PRODUCT, 1).out_of_stock)
        self.assertNotIn("track_stock", poster_fields(self.item(1)))
        self.assertFalse(self.fresh().hide_out_of_stock)

    def test_only_the_owner(self):
        from tests.apps.integrations.poster.test_connection import _manager

        manager = _manager(self.partner, "poster_stock_manager")
        with self.assertRaises(PosterConnectError):
            set_stock_mode(connection_id=self.connection.pk, user=manager, on=True)
        self.assertFalse(self.fresh().hide_out_of_stock)

    def test_poster_failing_is_remembered_and_changes_nothing(self):
        self.leftovers_mock.side_effect = PosterError("no rights", code=20)
        self.left["101"] = Decimal("0")
        self.turn_on()
        self.assertTrue(self.item(1).is_available)
        self.assertIn("склад", self.fresh().last_error)
        with self.assertRaises(PosterSyncError):
            sync_stock(connection_id=self.connection.pk)

    def test_the_menu_failing_on_stock_is_a_note(self):
        self.turn_on()
        self.leftovers_mock.side_effect = PosterError("timeout")
        report = sync_menu(connection_id=self.connection.pk)
        self.assertTrue(any("склад" in note for note in report.notes()))


class LeftoversFromPosterTests(TestCase):
    def client_with(self, answers):
        calls = []

        def handler(request):
            method = request.url.path.rsplit("/", 1)[-1]
            calls.append((method, dict(request.url.params)))
            answer = answers[method]
            if callable(answer):
                answer = answer(dict(request.url.params))
            return httpx.Response(200, json=answer)

        return calls, PosterClient(TOKEN, transport=httpx.MockTransport(handler))

    def test_the_spots_storages_summed_with_zero_rows(self):
        spots = {"response": [
            {"spot_id": SPOT, "storages": [{"storage_id": 1}, {"storage_id": 2}]},
            {"spot_id": 5, "storages": [{"storage_id": 9}]},
        ]}

        def leftovers(params):
            rows = {
                ("1", "1"): [{"ingredient_id": "101", "storage_ingredient_left": "2.00000"}],
                ("2", "1"): [{"ingredient_id": "101", "storage_ingredient_left": "-1.0"},
                             {"ingredient_id": "102", "storage_ingredient_left": "0"}],
                ("1", "5"): [{"ingredient_id": "201", "storage_ingredient_left": "3"}],
                ("2", "5"): [],
            }
            return {"response": rows[(params["storage_id"], params["type"])]}

        calls, client = self.client_with({"access.getSpots": spots,
                                          "storage.getStorageLeftovers": leftovers})
        with mock.patch.object(stock_sync, "PosterClient", return_value=client):
            left = fetch_leftovers(TOKEN, SPOT)
        self.assertEqual(left, {"101": Decimal("1"), "102": Decimal("0"), "201": Decimal("3")})
        asked = [params for method, params in calls if method == "storage.getStorageLeftovers"]
        self.assertTrue(all(params["zero_leftovers"] == "true" for params in asked))
        self.assertEqual({params["storage_id"] for params in asked}, {"1", "2"})

    def test_without_the_spots_list_the_totals(self):
        def spots(params):
            raise AssertionError  # not reached: the handler answers an error

        answers = {
            "access.getSpots": {"error": 20, "message": "no rights"},
            "storage.getStorageLeftovers": lambda params: {"response": [
                {"ingredient_id": "101" if params["type"] == "1" else "201",
                 "ingredient_left": "4"},
            ]},
        }
        calls, client = self.client_with(answers)
        with mock.patch.object(stock_sync, "PosterClient", return_value=client):
            left = fetch_leftovers(TOKEN, SPOT)
        self.assertEqual(left, {"101": Decimal("4"), "201": Decimal("4")})


@override_settings(POSTER_APPLICATION_SECRET=SECRET)
class StockWebhookTests(StockFixture):
    URL = "/integrations/poster/webhook/"

    def post(self, body):
        import json

        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.URL, json.dumps(body), content_type="application/json")

    def stock_event(self, object_id=101, time="1795150999"):
        return signed(object="stock", object_id=object_id, time=time,
                      data='{"type":2,"element_id":101,"storage_id":1,"value_absolute":0}')

    def test_off_the_stock_webhook_is_not_ours(self):
        with mock.patch.object(tasks.sync_stock_due_task, "apply_async") as later:
            self.post(self.stock_event())
        later.assert_not_called()
        self.assertEqual(PosterWebhookEvent.objects.get().status,
                         PosterWebhookEvent.Status.IGNORED)

    def test_on_at_most_one_reading_a_minute(self):
        self.turn_on()
        with mock.patch.object(tasks.sync_stock_due_task, "apply_async") as later:
            self.post(self.stock_event(101))
            self.post(self.stock_event(102))
        later.assert_called_once()
        self.assertEqual(later.call_args.kwargs["countdown"], webhooks.STOCK_EVERY_SECONDS)
        due = self.fresh().stock_sync_due_at
        self.assertIsNotNone(due)

        self.left["101"] = Decimal("0")
        tasks.sync_stock_due_task(*later.call_args.args[0])
        self.assertFalse(self.item(1).is_available)
        self.assertIsNone(self.fresh().stock_sync_due_at)
        with mock.patch.object(tasks.sync_stock_due_task, "apply_async") as again:
            self.post(self.stock_event(101, time="1795151099"))
        again.assert_called_once()  # the next change after the reading

    def test_a_stale_due_time_does_not_block(self):
        self.turn_on()
        PosterConnection.objects.filter(pk=self.connection.pk).update(
            stock_sync_due_at=timezone.now() - timedelta(minutes=5))
        with mock.patch.object(tasks.sync_stock_due_task, "apply_async") as later:
            self.post(self.stock_event())
        later.assert_called_once()


class AdminTests(StockFixture):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.url = reverse("admin:poster_posterconnection_change", args=[self.connection.pk])
        self.act = reverse("admin:poster_posterconnection_act", args=[self.connection.pk])

    def codes(self):
        return [action.code for action in self.client.get(self.url).context["object_actions"]]

    def test_the_switch(self):
        self.assertIn("stock:on", self.codes())
        self.left["101"] = Decimal("0")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.act, {"object_action": "stock:on"}, follow=True)
        self.assertContains(response, "склад")
        self.assertTrue(self.fresh().hide_out_of_stock)
        self.assertFalse(self.item(1).is_available)
        self.assertIn("stock:off", self.codes())
        self.client.post(self.act, {"object_action": "stock:off"})
        self.assertFalse(self.fresh().hide_out_of_stock)
        self.assertTrue(self.item(1).is_available)

    def test_the_item_page_shows_the_stock_is_poster_s(self):
        self.turn_on()
        response = self.client.get(
            reverse("admin:menu_menuitem_change", args=[self.item(1).pk]))
        self.assertEqual(response.status_code, 200)
        self.assertIn("track_stock", response.context["adminform"].readonly_fields)


@skipUnless(db_connection.vendor == "postgresql", "нужны построчные блокировки")
class StockWhileMenuTests(TransactionTestCase):
    """A stock reading waits for a menu sync of the same venue (the
    connection row) and sees what it wrote: no lost change of «в наличии»."""

    def test_the_reading_waits_for_the_menu(self):
        partner = make_venue("poster-stock-race")
        owner = _owner(partner, "poster_stock_race_owner")
        connection = connect(partner)
        left = {"101": Decimal("5"), "102": Decimal("3"), "201": Decimal("2"),
                "202": Decimal("4")}
        with mock.patch.object(menu_sync, "fetch_menu", side_effect=lambda token: menu()), \
                mock.patch.object(floor_sync, "fetch_floor", return_value=([], [])), \
                mock.patch.object(stock_sync, "fetch_leftovers",
                                  side_effect=lambda token, spot: dict(left)):
            sync_menu(connection_id=connection.pk)
            set_stock_mode(connection_id=connection.pk, user=owner, on=True)
            left["101"] = Decimal("0")
            holding, done = threading.Event(), threading.Event()

            def reading():
                holding.wait(10)
                try:
                    sync_stock(connection_id=connection.pk)
                finally:
                    done.set()
                    db_connection.close()

            thread = threading.Thread(target=reading)
            thread.start()
            with transaction.atomic(), db_connection.cursor() as cursor:
                # FOR KEY SHARE stops only FOR UPDATE: the reading's own lock
                # of the row, not its later update of «прочитан».
                cursor.execute(
                    f"SELECT id FROM {PosterConnection._meta.db_table} WHERE id = %s "
                    "FOR KEY SHARE", [connection.pk],
                )
                holding.set()
                self.assertFalse(done.wait(1))  # waits for the connection row
            thread.join(10)
        water = MenuItem.objects.get(
            pk=PosterRef.objects.get(partner=partner, kind=Kind.PRODUCT, poster_id="1").object_id)
        self.assertFalse(water.is_available)
