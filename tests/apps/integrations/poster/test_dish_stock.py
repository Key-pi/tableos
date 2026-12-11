"""Poster's tech cards and their ingredients (warehouse step 7, PQ-064, owner
2026-12-11): Poster keeps the stock, Botera only reads. A dish is out for
guests when Poster's stock has less of an ingredient than one portion takes —
a venue's own setting, off by default, apart from hiding goods; a
semi-finished one (a prepack) counts by its own leftover. The item's page in
Admin shows the composition and cost Poster has, read only. Poster is a mock
of ``menu_sync.fetch_menu`` and ``stock_sync.fetch_leftovers`` /
``fetch_ingredient_leftovers``."""

import json
import threading
from decimal import Decimal
from unittest import mock, skipUnless

import httpx
from django.db import connection as db_connection
from django.db import transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from apps.integrations.poster import floor_sync, menu_sync, stock_sync, tasks
from apps.integrations.poster.client import PosterClient
from apps.integrations.poster.menu_sync import fetch_menu, sync_menu
from apps.integrations.poster.models import PosterConnection, PosterRef, PosterWebhookEvent
from apps.integrations.poster.services import PosterConnectError
from apps.integrations.poster.stock_sync import (
    fetch_ingredient_leftovers,
    needed,
    set_dish_mode,
    set_stock_mode,
    sync_stock,
)
from apps.menu.models import MenuItem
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
from tests.apps.integrations.poster.test_stock import stocked
from tests.apps.integrations.poster.test_webhooks import SECRET, signed
from tests.webapp.test_guest_api import make_venue

Kind = PosterRef.Kind


def part(ingredient_id, name, netto, *, unit="g", stock_unit="kg", prepack=False,
         selfprice="0"):
    """One line of a dish's tech card as Poster gives it."""

    return {
        "structure_id": str(ingredient_id), "ingredient_id": str(ingredient_id),
        "ingredient_name": name, "structure_unit": unit, "ingredient_unit": stock_unit,
        "structure_type": "2" if prepack else "1", "structure_brutto": str(netto),
        "structure_netto": str(netto), "structure_selfprice": selfprice,
    }


def dish(pid, name, price, parts):
    return {**product(pid, name, 2, price, type="2"), "ingredients": parts}


def menu():
    categories = [category(1, "Напої"), category(2, "Кухня")]
    products = [
        stocked(product(1, "Вода", 1, 2500), 101),
        # 150 g of cheese (kept in kg) and 30 g of the sauce (a prepack).
        dish(3, "Сирники", 12000, [
            part(301, "Сир", 150, selfprice="1800"),
            part(302, "Соус ягідний", 30, prepack=True, selfprice="450"),
        ]),
        # A dish whose ingredient Poster does not count.
        dish(4, "Чай", 4000, [part(303, "Чай листовий", 5)]),
    ]
    return categories, products


class DishFixture(TestCase):
    def setUp(self):
        self.partner = make_venue("Kava")
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_stock_enabled=True,
        )
        self.owner = _owner(self.partner, "poster_dish_owner")
        self.connection = connect(self.partner)
        self.menu = menu()
        self.goods = {"101": Decimal("0")}  # no water
        self.ingredients = {"301": Decimal("0.5"), "302": Decimal("0.2")}
        self.fetch_menu = mock.patch.object(
            menu_sync, "fetch_menu", side_effect=lambda token, **kwargs: (
                [dict(row) for row in self.menu[0]], [dict(row) for row in self.menu[1]]
            ),
        ).start()
        mock.patch.object(floor_sync, "fetch_floor", return_value=([], [])).start()
        self.goods_mock = mock.patch.object(
            stock_sync, "fetch_leftovers", side_effect=lambda token, spot: dict(self.goods),
        ).start()
        self.ingredients_mock = mock.patch.object(
            stock_sync, "fetch_ingredient_leftovers",
            side_effect=lambda token, spot: dict(self.ingredients),
        ).start()
        self.addCleanup(mock.patch.stopall)
        sync_menu(connection_id=self.connection.pk)

    def item(self, poster_id):
        return MenuItem.objects.get(pk=ref(self.partner, Kind.PRODUCT, poster_id).object_id)

    def fresh(self):
        return PosterConnection.objects.get(pk=self.connection.pk)

    def dishes_on(self):
        with self.captureOnCommitCallbacks(execute=True):
            return set_dish_mode(connection_id=self.connection.pk, user=self.owner, on=True)

    def stock(self, **left):
        self.ingredients.update({key.removeprefix("i"): Decimal(value)
                                 for key, value in left.items()})
        return sync_stock(connection_id=self.connection.pk)


class RecipeTests(DishFixture):
    def test_the_menu_keeps_each_dishs_composition(self):
        recipe = ref(self.partner, Kind.PRODUCT, 3).recipe
        self.assertEqual([(line["id"], line["name"], line["netto"], line["prepack"])
                          for line in recipe],
                         [("301", "Сир", "150", False), ("302", "Соус ягідний", "30", True)])
        self.assertEqual(ref(self.partner, Kind.PRODUCT, 1).recipe, [])

    def test_a_portion_in_the_unit_of_the_stock(self):
        self.assertEqual(needed({"netto": "150", "unit": "g", "stock_unit": "kg"}),
                         Decimal("0.150"))
        self.assertEqual(needed({"netto": "30", "unit": "ml", "stock_unit": "l"}),
                         Decimal("0.030"))
        self.assertEqual(needed({"netto": "2", "unit": "p", "stock_unit": "p"}), Decimal(2))
        self.assertEqual(needed({"netto": "0.2", "unit": "kg", "stock_unit": "kg"}),
                         Decimal("0.2"))

    def test_compositions_are_asked_only_when_wanted(self):
        self.assertEqual(self.fetch_menu.call_args.kwargs, {})
        self.dishes_on()
        self.assertEqual(self.fetch_menu.call_args.kwargs, {"recipes": True})
        PosterConnection.objects.filter(pk=self.connection.pk).update(hide_short_dishes=False)
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_tech_cards_enabled=True)
        sync_menu(connection_id=self.connection.pk)
        self.assertEqual(self.fetch_menu.call_args.kwargs, {"recipes": True})


class FetchCompositionTests(TestCase):
    """``menu.getProducts`` without a dish's ingredients: ``menu.getProduct``
    is asked for each such dish."""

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

    def answers(self):
        return {
            "menu.getCategories": {"response": [category(2, "Кухня")]},
            "menu.getProducts": {"response": [
                product(3, "Сирники", 2, 12000, type="2"),
                dish(4, "Чай", 4000, [part(303, "Чай листовий", 5)]),
                product(1, "Вода", 2, 2500),
            ]},
            "menu.getProduct": lambda params: {"response": {
                "product_id": params["product_id"],
                "ingredients": [part(301, "Сир", 150)],
            }},
        }

    def test_with_recipes_each_dish_without_them_is_asked(self):
        calls, client = self.client_with(self.answers())
        with mock.patch.object(menu_sync, "PosterClient", return_value=client):
            _categories, products = fetch_menu(TOKEN, recipes=True)
        asked = [params["product_id"] for method, params in calls
                 if method == "menu.getProduct"]
        self.assertEqual(asked, ["3"])
        by_id = {row["product_id"]: row for row in products}
        self.assertEqual(by_id["3"]["ingredients"][0]["ingredient_id"], "301")

    def test_without_them_nothing_more_is_asked(self):
        calls, client = self.client_with(self.answers())
        with mock.patch.object(menu_sync, "PosterClient", return_value=client):
            fetch_menu(TOKEN)
        self.assertNotIn("menu.getProduct", [method for method, _params in calls])



class IngredientLeftoversTests(TestCase):
    """Ingredients and semi-finished ones are asked of Poster's storages
    apart from goods (types 4 and 2, not 1 and 5)."""

    def test_only_ingredients_and_prepacks_are_asked(self):
        calls = []

        def handler(request):
            method = request.url.path.rsplit("/", 1)[-1]
            params = dict(request.url.params)
            calls.append((method, params))
            if method == "access.getSpots":
                return httpx.Response(200, json={"response": [
                    {"spot_id": SPOT, "storages": [{"storage_id": 1}]},
                ]})
            rows = {
                "4": [{"ingredient_id": "301", "storage_ingredient_left": "0.12"}],
                "2": [{"ingredient_id": "302", "storage_ingredient_left": "1.5"}],
                "1": [{"ingredient_id": "101", "storage_ingredient_left": "7"}],
                "5": [{"ingredient_id": "501", "storage_ingredient_left": "7"}],
            }
            return httpx.Response(200, json={"response": rows[params["type"]]})

        client = PosterClient(TOKEN, transport=httpx.MockTransport(handler))
        with mock.patch.object(stock_sync, "PosterClient", return_value=client):
            left = fetch_ingredient_leftovers(TOKEN, SPOT)
        self.assertEqual(left, {"301": Decimal("0.12"), "302": Decimal("1.5")})
        asked = {params["type"] for method, params in calls
                 if method == "storage.getStorageLeftovers"}
        self.assertEqual(asked, {"4", "2"})


class HidingTests(DishFixture):
    def test_off_by_default_nothing_is_read_or_hidden(self):
        self.assertFalse(self.fresh().hide_short_dishes)
        self.stock(i301="0")
        self.ingredients_mock.assert_not_called()
        self.assertTrue(self.item(3).is_available)

    def test_short_of_a_portion_the_dish_is_out(self):
        self.dishes_on()
        self.assertTrue(self.item(3).is_available)  # 0.5 kg of cheese, 0.2 l of sauce
        self.stock(i301="0.149")
        self.assertFalse(self.item(3).is_available)
        self.stock(i301="0.150")
        self.assertTrue(self.item(3).is_available)

    def test_a_prepack_by_its_own_leftover(self):
        self.dishes_on()
        self.stock(i302="0.02")
        self.assertFalse(self.item(3).is_available)

    def test_not_counted_by_poster_is_not_hidden(self):
        self.dishes_on()
        self.assertNotIn("303", self.ingredients)
        self.assertTrue(self.item(4).is_available)

    def test_goods_are_apart(self):
        self.dishes_on()
        self.assertTrue(self.item(1).is_available)  # no water, but goods are not hidden
        with self.captureOnCommitCallbacks(execute=True):
            set_stock_mode(connection_id=self.connection.pk, user=self.owner, on=True)
        self.assertFalse(self.item(1).is_available)
        self.stock(i301="0")
        self.assertFalse(self.item(3).is_available)
        set_stock_mode(connection_id=self.connection.pk, user=self.owner, on=False)
        self.assertTrue(self.item(1).is_available)
        self.assertFalse(self.item(3).is_available)  # the dish still by its ingredients
        with self.captureOnCommitCallbacks(execute=True):
            set_stock_mode(connection_id=self.connection.pk, user=self.owner, on=True)
        set_dish_mode(connection_id=self.connection.pk, user=self.owner, on=False)
        self.assertTrue(self.item(3).is_available)
        self.assertFalse(self.item(1).is_available)  # goods still by their stock
        self.ingredients_mock.reset_mock()
        self.stock()
        self.ingredients_mock.assert_not_called()  # no dishes: no ingredients asked

    def test_off_brings_back_what_it_hid(self):
        self.dishes_on()
        self.stock(i301="0")
        set_dish_mode(connection_id=self.connection.pk, user=self.owner, on=False)
        self.assertTrue(self.item(3).is_available)
        self.assertFalse(self.fresh().hide_short_dishes)

    def test_botera_stop_list_survives(self):
        self.dishes_on()
        MenuItem.objects.filter(pk=self.item(3).pk).update(is_available=False)
        self.stock(i301="0.9")  # Poster did not change its mind
        self.assertFalse(self.item(3).is_available)

    def test_the_menu_does_not_bring_back_a_short_dish(self):
        self.dishes_on()
        self.stock(i301="0")
        self.assertFalse(self.item(3).is_available)
        with mock.patch.object(stock_sync, "sync_stock"):  # no reading after the menu
            sync_menu(connection_id=self.connection.pk)
        self.assertFalse(self.item(3).is_available)
        self.stock(i301="1")  # the menu kept what the stock said: it comes back
        self.assertTrue(self.item(3).is_available)

    def test_only_the_owner(self):
        from apps.users.constants import AdminAccessPreset
        from tests.apps.users.test_admin_navigation import admin_user

        cashier = admin_user(self.partner, "poster_dish_cashier", AdminAccessPreset.CASHIER)
        with self.assertRaises(PosterConnectError):
            set_dish_mode(connection_id=self.connection.pk, user=cashier, on=True)
        self.assertFalse(self.fresh().hide_short_dishes)


@override_settings(POSTER_APPLICATION_SECRET=SECRET)
class DishWebhookTests(DishFixture):
    def test_a_stock_change_is_read_for_dishes_too(self):
        self.dishes_on()
        body = signed(object="stock", object_id=301,
                      data='{"type":4,"element_id":301,"storage_id":1,"value_absolute":0}')
        with mock.patch.object(tasks.sync_stock_due_task, "apply_async") as later, \
                self.captureOnCommitCallbacks(execute=True):
            self.client.post("/integrations/poster/webhook/", json.dumps(body),
                             content_type="application/json")
        later.assert_called_once()
        self.assertEqual(PosterWebhookEvent.objects.get().status,
                         PosterWebhookEvent.Status.PROCESSED)


class DishAdminTests(DishFixture):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.url = reverse("admin:poster_posterconnection_change", args=[self.connection.pk])
        self.act = reverse("admin:poster_posterconnection_act", args=[self.connection.pk])

    def codes(self):
        return [action.code for action in self.client.get(self.url).context["object_actions"]]

    def test_the_switch(self):
        self.assertIn("dishes:on", self.codes())
        self.ingredients["301"] = Decimal("0")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.act, {"object_action": "dishes:on"}, follow=True)
        self.assertContains(response, "ингредиент")
        self.assertFalse(self.item(3).is_available)
        self.assertIn("dishes:off", self.codes())
        self.client.post(self.act, {"object_action": "dishes:off"})
        self.assertTrue(self.item(3).is_available)

    def test_the_item_page_shows_poster_s_tech_card(self):
        page = self.client.get(reverse("admin:menu_menuitem_change", args=[self.item(3).pk]))
        self.assertContains(page, "Техкарта Poster")
        self.assertContains(page, "Сир — 150 g")
        self.assertContains(page, "Соус ягідний — 30 g (полуфабрикат)")
        self.assertRegex(page.content.decode(), r"Себестоимость по Poster: 22[.,]50")
        water = self.client.get(reverse("admin:menu_menuitem_change", args=[self.item(1).pk]))
        self.assertNotContains(water, "Техкарта Poster")


@skipUnless(db_connection.vendor == "postgresql", "нужны построчные блокировки")
class DishSwitchWhileMenuTests(TransactionTestCase):
    """Turning the dishes off waits for a menu sync or a reading of the same
    venue (the connection row) and then brings back what they hid."""

    def test_the_switch_waits_for_the_connection(self):
        partner = make_venue("poster-dish-race")
        owner = _owner(partner, "poster_dish_race_owner")
        connection = connect(partner)
        ingredients = {"301": Decimal("0"), "302": Decimal("1")}
        with mock.patch.object(menu_sync, "fetch_menu",
                               side_effect=lambda token, **kwargs: menu()), \
                mock.patch.object(floor_sync, "fetch_floor", return_value=([], [])), \
                mock.patch.object(stock_sync, "fetch_ingredient_leftovers",
                                  side_effect=lambda token, spot: dict(ingredients)):
            sync_menu(connection_id=connection.pk)
            PosterConnection.objects.filter(pk=connection.pk).update(hide_short_dishes=True)
            sync_stock(connection_id=connection.pk)
            holding, done = threading.Event(), threading.Event()

            def switching():
                holding.wait(10)
                try:
                    set_dish_mode(connection_id=connection.pk, user=owner, on=False)
                finally:
                    done.set()
                    db_connection.close()

            thread = threading.Thread(target=switching)
            thread.start()
            with transaction.atomic(), db_connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT id FROM {PosterConnection._meta.db_table} WHERE id = %s "
                    "FOR KEY SHARE", [connection.pk],
                )
                holding.set()
                self.assertFalse(done.wait(1))  # waits for the connection row
            thread.join(10)
        dish = MenuItem.objects.get(
            pk=PosterRef.objects.get(partner=partner, kind=Kind.PRODUCT, poster_id="3").object_id)
        self.assertTrue(dish.is_available)
        self.assertFalse(PosterConnection.objects.get(pk=connection.pk).hide_short_dishes)
