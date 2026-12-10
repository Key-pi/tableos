"""Warehouse step 1 (PQ-064): what was left in items and variants moves to
their stock items, with the history; back again keeps the levels."""

from decimal import Decimal

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from apps.partners.models import Partner

BEFORE = [("menu", "0013_translations")]
AFTER = [("menu", "0016_stock_items_required")]


class StockItemsMigrationTests(TransactionTestCase):
    def setUp(self):
        self.partner = Partner.objects.create(name="Migr", slug="migr-stock", status="active")
        executor = MigrationExecutor(connection)
        executor.migrate(BEFORE)
        self.old_apps = executor.loader.project_state(BEFORE).apps

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

    def _migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(target)
        return executor.loader.project_state(target).apps

    def _seed(self):
        apps = self.old_apps
        MenuCategory = apps.get_model("menu", "MenuCategory")
        MenuItem = apps.get_model("menu", "MenuItem")
        MenuItemVariant = apps.get_model("menu", "MenuItemVariant")
        StockMovement = apps.get_model("menu", "StockMovement")
        category = MenuCategory.objects.create(partner_id=self.partner.id, name="Товары")

        def item(name, **fields):
            return MenuItem.objects.create(
                partner_id=self.partner.id, category=category, name=name, price="10.00",
                public_id=name[:8].upper(), **fields,
            )

        mouthpiece = item("Mouthpiece", track_stock=True, stock_quantity=4)
        StockMovement.objects.create(
            partner_id=self.partner.id, item=mouthpiece, delta=5, balance_after=5,
            reason="count",
        )
        StockMovement.objects.create(
            partner_id=self.partner.id, item=mouthpiece, delta=-1, balance_after=4,
            reason="order", source_type="order", source_id="1",
        )
        shirt = item("Shirt", track_stock=True)
        size_m = MenuItemVariant.objects.create(
            partner_id=self.partner.id, item=shirt, name="M", price="10.00", stock_quantity=2,
        )
        StockMovement.objects.create(
            partner_id=self.partner.id, item=shirt, variant=size_m, delta=2, balance_after=2,
            reason="count",
        )
        latte = item("Latte")  # never counted
        left_over = item("Leftover", stock_quantity=3)  # counted once, tick off now
        return {name: row.id for name, row in (
            ("mouthpiece", mouthpiece), ("shirt", shirt), ("m", size_m), ("latte", latte),
            ("left_over", left_over),
        )}

    def test_levels_and_history_move_to_stock_items(self):
        ids = self._seed()
        apps = self._migrate(AFTER)
        MenuItem = apps.get_model("menu", "MenuItem")
        MenuItemVariant = apps.get_model("menu", "MenuItemVariant")
        StockMovement = apps.get_model("menu", "StockMovement")

        mouthpiece = MenuItem.objects.select_related("stock_item").get(id=ids["mouthpiece"])
        self.assertEqual((mouthpiece.stock_item.name, mouthpiece.stock_item.quantity,
                          mouthpiece.stock_item.unit), ("Mouthpiece", Decimal(4), "pcs"))
        size_m = MenuItemVariant.objects.select_related("stock_item").get(id=ids["m"])
        self.assertEqual((size_m.stock_item.name, size_m.stock_item.quantity),
                         ("Shirt, M", Decimal(2)))
        # The tracked item gets its own (empty) one too: a line without a variant.
        shirt = MenuItem.objects.select_related("stock_item").get(id=ids["shirt"])
        self.assertEqual(shirt.stock_item.quantity, 0)
        self.assertIsNone(MenuItem.objects.get(id=ids["latte"]).stock_item_id)
        self.assertEqual(
            MenuItem.objects.select_related("stock_item").get(id=ids["left_over"])
            .stock_item.quantity, 3,
        )
        self.assertEqual(
            sorted(StockMovement.objects.filter(stock_item=mouthpiece.stock_item)
                   .values_list("delta", flat=True)),
            [-1, 5],
        )
        self.assertFalse(StockMovement.objects.filter(stock_item__isnull=True).exists())
        self.assertEqual(
            StockMovement.objects.get(variant_id=ids["m"]).stock_item_id, size_m.stock_item_id
        )

    def test_back_again_keeps_the_levels(self):
        ids = self._seed()
        self._migrate(AFTER)
        apps = self._migrate(BEFORE)
        MenuItem = apps.get_model("menu", "MenuItem")
        MenuItemVariant = apps.get_model("menu", "MenuItemVariant")
        StockMovement = apps.get_model("menu", "StockMovement")
        self.assertEqual(MenuItem.objects.get(id=ids["mouthpiece"]).stock_quantity, 4)
        self.assertEqual(MenuItemVariant.objects.get(id=ids["m"]).stock_quantity, 2)
        self.assertEqual(MenuItem.objects.get(id=ids["left_over"]).stock_quantity, 3)
        self.assertEqual(StockMovement.objects.count(), 3)


class MenuNamedMigrationTests(TransactionTestCase):
    """Warehouse step 2: stock items made for menu rows so far follow the
    rows' names; goods made in the warehouse keep theirs."""

    def setUp(self):
        self.partner = Partner.objects.create(name="Migr", slug="migr-named", status="active")
        executor = MigrationExecutor(connection)
        executor.migrate([("menu", "0017_stock_documents")])
        apps = executor.loader.project_state([("menu", "0017_stock_documents")]).apps
        StockItem = apps.get_model("menu", "StockItem")
        MenuCategory = apps.get_model("menu", "MenuCategory")
        MenuItem = apps.get_model("menu", "MenuItem")
        own = StockItem.objects.create(partner_id=self.partner.id, name="Mouthpiece")
        self.ids = {
            "own": own.id,
            "warehouse": StockItem.objects.create(partner_id=self.partner.id, name="Cheese").id,
        }
        category = MenuCategory.objects.create(partner_id=self.partner.id, name="Goods")
        MenuItem.objects.create(partner_id=self.partner.id, category=category, name="Mouthpiece",
                                price="10.00", public_id="MOUTH", stock_item=own)

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_linked_ones_follow_the_menu(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate([("menu", "0018_stock_low_level")])
        StockItem = executor.loader.project_state([("menu", "0018_stock_low_level")]).apps \
            .get_model("menu", "StockItem")
        named = dict(StockItem.objects.values_list("id", "menu_named"))
        self.assertEqual((named[self.ids["own"]], named[self.ids["warehouse"]]), (True, False))
        self.assertEqual(StockItem.objects.get(id=self.ids["own"]).low_level, 5)
