"""Warehouse step 1 (PQ-064, owner 2026-12-10): stock items, receipts with
the purchase price, write-offs and inventories — a draft, then «Провести»
once; the right «Склад» keeps the stock without the rest of Admin."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from unittest import skipUnless

from django.contrib.admin import site
from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, connection
from django.test import RequestFactory, TestCase, TransactionTestCase
from django.urls import reverse

from apps.menu.models import (
    MenuItem,
    StockDocument,
    StockDocumentLine,
    StockInventory,
    StockItem,
    StockMovement,
    StockReceipt,
    StockWriteOff,
)
from apps.menu.warehouse import WarehouseError, post_document
from apps.orders.models import Order
from apps.orders.services import create_order
from apps.users.constants import AdminAccessPreset
from apps.users.models import AdminSectionPermission, GuestProfile, TelegramAccount
from tests.apps.menu.test_stock import stock_module
from tests.apps.users.test_admin_navigation import admin_user
from tests.stock import set_stock, stock_of
from tests.webapp.test_guest_api import make_venue

G = StockItem.Unit.GRAM


def document(model, partner, *lines, **fields):
    """A draft with ``lines`` of (stock item, quantity[, price])."""

    doc = model.objects.create(partner=partner, **fields)
    for line in lines:
        stock, quantity, *price = line
        StockDocumentLine.objects.create(
            document=doc, stock_item=stock, quantity=Decimal(str(quantity)),
            price=Decimal(str(price[0])) if price else None,
        )
    return doc


class WarehouseFixture(TestCase):
    def setUp(self):
        self.partner = make_venue("Склад")
        stock_module(self.partner)
        self.owner = admin_user(self.partner, "wh_owner", AdminAccessPreset.OWNER, owner=True)
        self.cheese = StockItem.objects.create(partner=self.partner, name="Сыр", unit=G)
        self.tobacco = StockItem.objects.create(partner=self.partner, name="Табак 50 г")

    def post(self, doc, actor="owner"):
        post_document(document_id=doc.id, actor=self.owner if actor == "owner" else actor)
        doc.refresh_from_db()
        return doc

    def left(self, stock):
        stock.refresh_from_db()
        return stock.quantity


class ReceiptTests(WarehouseFixture):
    def test_a_receipt_adds_and_averages_the_cost(self):
        doc = self.post(document(StockReceipt, self.partner, (self.cheese, 1000, "0.40"),
                                 supplier="Молочарня"))
        self.cheese.refresh_from_db()
        self.assertEqual((self.cheese.quantity, self.cheese.cost), (1000, Decimal("0.40")))
        self.assertEqual((doc.status, doc.posted_by), (StockDocument.Status.POSTED, self.owner))
        self.post(document(StockReceipt, self.partner, (self.cheese, 500, "0.55")))
        self.cheese.refresh_from_db()
        self.assertEqual((self.cheese.quantity, self.cheese.cost), (1500, Decimal("0.4500")))
        movement = StockMovement.objects.filter(reason="receipt").order_by("created_at").first()
        self.assertEqual(
            (movement.stock_item, movement.delta, movement.balance_after, movement.source_type,
             movement.source_id, movement.actor),
            (self.cheese, 1000, 1000, "stock_document", str(doc.id), self.owner),
        )

    def test_below_zero_the_new_price_is_the_cost(self):
        StockItem.objects.filter(pk=self.tobacco.pk).update(quantity=-2, cost=Decimal("99"))
        self.post(document(StockReceipt, self.partner, (self.tobacco, 10, "120.00")))
        self.tobacco.refresh_from_db()
        self.assertEqual((self.tobacco.quantity, self.tobacco.cost), (8, Decimal("120.00")))

    def test_a_menu_items_stock_is_received_and_then_sold(self):
        item = MenuItem.objects.filter(partner=self.partner).first()
        MenuItem.objects.filter(pk=item.pk).update(track_stock=True, available_for_pickup=True)
        set_stock(item, 0)
        item.refresh_from_db()
        self.post(document(StockReceipt, self.partner, (item.stock_item, 3, "10.00")))
        guest = GuestProfile.objects.create(
            partner=self.partner, telegram_account=TelegramAccount.objects.create(telegram_id=1)
        )
        create_order(
            partner_id=self.partner.id, guest=guest, channel=Order.Channel.PICKUP,
            payment_timing=Order.PaymentTiming.ON_RECEIPT, notify_staff=False,
            items=[{"menu_item_id": item.id, "item_name": item.name,
                    "unit_price": item.price, "quantity": 2}],
        )
        self.assertEqual(stock_of(item), 1)


class WriteOffAndInventoryTests(WarehouseFixture):
    def setUp(self):
        super().setUp()
        self.post(document(StockReceipt, self.partner, (self.cheese, 1000, "0.40"),
                           (self.tobacco, 5, "100.00")))

    def test_a_write_off_takes_away_no_more_than_is_left(self):
        doc = document(StockWriteOff, self.partner, (self.cheese, 600), (self.cheese, 500),
                       reason="spoiled")
        with self.assertRaisesMessage(WarehouseError, "Сыр"):
            self.post(doc)
        self.assertEqual(self.left(self.cheese), 1000)
        self.assertEqual(doc.status, StockDocument.Status.DRAFT)
        self.post(document(StockWriteOff, self.partner, (self.cheese, "250.5"),
                           reason="own_needs"))
        self.assertEqual(self.left(self.cheese), Decimal("749.5"))
        self.assertTrue(StockMovement.objects.filter(reason="write_off", delta=Decimal("-250.5"))
                        .exists())

    def test_an_inventory_sets_what_is_there_and_keeps_the_books(self):
        doc = self.post(document(StockInventory, self.partner, (self.cheese, 980),
                                 (self.tobacco, 0)))
        self.assertEqual((self.left(self.cheese), self.left(self.tobacco)), (980, 0))
        self.assertEqual(
            sorted(doc.lines.values_list("expected", "quantity")),
            [(Decimal(5), Decimal(0)), (Decimal(1000), Decimal(980))],
        )
        self.assertEqual(
            sorted(StockMovement.objects.filter(reason="inventory")
                   .values_list("delta", flat=True)),
            [-20, -5],
        )

    def test_an_inventory_of_what_is_right_moves_nothing(self):
        self.post(document(StockInventory, self.partner, (self.tobacco, 5)))
        self.assertFalse(StockMovement.objects.filter(reason="inventory").exists())

    def test_the_same_goods_twice_in_an_inventory_are_refused(self):
        with self.assertRaises(WarehouseError):
            self.post(document(StockInventory, self.partner, (self.tobacco, 1),
                               (self.tobacco, 2)))


class PostingRulesTests(WarehouseFixture):
    def test_posted_once(self):
        doc = self.post(document(StockReceipt, self.partner, (self.tobacco, 2, "1.00")))
        with self.assertRaisesMessage(WarehouseError, "уже проведён"):
            self.post(doc)
        self.assertEqual(self.left(self.tobacco), 2)

    def test_what_cannot_be_posted(self):
        cases = {
            "empty": document(StockReceipt, self.partner),
            "no price": document(StockReceipt, self.partner, (self.tobacco, 2)),
            "zero": document(StockReceipt, self.partner, (self.tobacco, 0, "1.00")),
            "a piece in parts": document(StockReceipt, self.partner, (self.tobacco, "1.5", "1")),
        }
        for name, doc in cases.items():
            with self.subTest(name), self.assertRaises(WarehouseError):
                self.post(doc)
        self.assertEqual(self.left(self.tobacco), 0)
        self.assertFalse(StockMovement.objects.exists())

    def test_goods_of_another_venue_are_refused(self):
        other = make_venue("Чужое")
        theirs = StockItem.objects.create(partner=other, name="Чужой сыр", unit=G)
        doc = document(StockReceipt, self.partner, (theirs, 5, "1.00"))
        with self.assertRaises(WarehouseError):
            self.post(doc)
        self.assertEqual(self.left(theirs), 0)

    def test_who_may_post(self):
        keeper = admin_user(self.partner, "wh_keeper", AdminAccessPreset.STOREKEEPER)
        cashier = admin_user(self.partner, "wh_cashier", AdminAccessPreset.CASHIER)
        stranger = admin_user(make_venue("Другое"), "wh_stranger", AdminAccessPreset.OWNER,
                              owner=True)
        for actor in (cashier, stranger, None):
            with self.subTest(actor), self.assertRaises(WarehouseError):
                self.post(document(StockReceipt, self.partner, (self.tobacco, 1, "1")), actor)
        self.post(document(StockReceipt, self.partner, (self.tobacco, 1, "1")), keeper)
        self.assertEqual(self.left(self.tobacco), 1)


class WarehouseAdminTests(WarehouseFixture):
    def page(self, name, *args):
        return reverse(f"admin:menu_{name}", args=args)

    def test_the_storekeeper_sees_the_warehouse_only(self):
        keeper = admin_user(self.partner, "wh_keeper2", AdminAccessPreset.STOREKEEPER)
        self.client.force_login(keeper)
        for name in ("stockitem", "stockreceipt", "stockwriteoff", "stockinventory",
                     "stockmovement"):
            with self.subTest(name):
                self.assertEqual(self.client.get(self.page(f"{name}_changelist")).status_code,
                                 200)
        self.assertEqual(self.client.get(self.page("menuitem_changelist")).status_code, 403)
        self.assertEqual(
            self.client.get(reverse("admin:orders_order_changelist")).status_code, 403
        )
        groups = {str(group.get("title", "")) for group in
                  self.client.get(reverse("admin:index")).context["sidebar_navigation"]}
        # "" — the start page; «Отчёты» — the warehouse reports (step 6).
        self.assertEqual(groups - {""}, {"Склад", "Отчёты"})

    def test_the_pages_follow_the_module(self):
        self.client.force_login(self.owner)
        stock_module(self.partner, on=False)
        groups = {str(group.get("title", "")) for group in
                  self.client.get(reverse("admin:index")).context["sidebar_navigation"]}
        self.assertNotIn("Склад", groups)

    def test_a_receipt_is_filled_in_and_posted_by_its_button(self):
        self.client.force_login(self.owner)
        response = self.client.post(self.page("stockreceipt_add"), {
            "supplier": "Тютюн-опт", "comment": "",
            "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "0",
            "lines-0-stock_item": str(self.tobacco.pk), "lines-0-quantity": "10",
            "lines-0-price": "120.00",
        })
        self.assertEqual(response.status_code, 302, getattr(response, "context", None) and [
            response.context["adminform"].form.errors,
            [inline.formset.errors for inline in response.context["inline_admin_formsets"]],
        ])
        doc = StockReceipt.objects.get()
        self.assertEqual((doc.kind, doc.partner, self.left(self.tobacco)),
                         (StockDocument.Kind.RECEIPT, self.partner, 0))
        self.client.post(self.page("stockreceipt_act", doc.pk), {"object_action": "post"})
        self.assertEqual(self.left(self.tobacco), 10)
        # Posted: read only, stays.
        page = self.client.get(self.page("stockreceipt_change", doc.pk))
        self.assertNotContains(page, 'name="object_action"')
        self.assertEqual(
            self.client.post(self.page("stockreceipt_change", doc.pk), {}).status_code, 403
        )
        self.assertEqual(
            self.client.post(self.page("stockreceipt_delete", doc.pk), {"post": "yes"})
            .status_code, 403,
        )
        self.assertTrue(StockReceipt.objects.filter(pk=doc.pk).exists())

    def test_a_page_saved_after_posting_changes_nothing(self):
        doc = document(StockReceipt, self.partner, (self.tobacco, 1, "1.00"), supplier="A")
        stale = StockReceipt.objects.get(pk=doc.pk)  # the page loaded the draft
        self.post(doc)
        stale.supplier = "B"
        request = RequestFactory().post("/")
        request.user = self.owner
        with self.assertRaises(PermissionDenied):
            site._registry[StockReceipt].save_model(request, stale, None, True)
        doc.refresh_from_db()
        self.assertEqual(doc.supplier, "A")

    def test_lines_offer_this_venues_goods_only(self):
        other = make_venue("Сусіди")
        StockItem.objects.create(partner=other, name="Сусідський сир", unit=G)
        self.client.force_login(self.owner)
        page = self.client.get(self.page("stockwriteoff_add"))
        choices = page.context["inline_admin_formsets"][0].formset.forms[0] \
            .fields["stock_item"].queryset
        self.assertEqual(set(choices), {self.cheese, self.tobacco})

    def test_a_write_off_needs_its_reason(self):
        self.client.force_login(self.owner)
        response = self.client.post(self.page("stockwriteoff_add"), {
            "reason": "", "comment": "",
            "lines-TOTAL_FORMS": "0", "lines-INITIAL_FORMS": "0",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("reason", response.context["adminform"].form.errors)

    def test_the_stock_item_of_a_menu_row_keeps_its_name_and_unit(self):
        item = MenuItem.objects.filter(partner=self.partner).first()
        set_stock(item, 4)
        self.client.force_login(self.owner)
        form = self.client.get(self.page("stockitem_change", item.stock_item_id)) \
            .context["adminform"].form
        self.assertNotIn("name", form.fields)
        self.assertNotIn("unit", form.fields)
        self.assertIn("unit", self.client.get(self.page("stockitem_change", self.cheese.pk))
                      .context["adminform"].form.fields)

    def test_existing_managers_keep_the_journal(self):
        manager = admin_user(self.partner, "wh_manager", AdminAccessPreset.MANAGER)
        self.assertTrue(AdminSectionPermission.objects.filter(
            profile=manager.admin_access_profile, section="warehouse", can_change=True
        ).exists())


@skipUnless(connection.vendor == "postgresql", "PostgreSQL concurrency test")
class PostTwiceAtOnceTests(TransactionTestCase):
    """Two presses of «Провести» at once: the stock changes once."""

    def setUp(self):
        self.partner = make_venue("Race")
        self.owner = admin_user(self.partner, "race_owner", AdminAccessPreset.OWNER, owner=True)
        self.stock = StockItem.objects.create(partner=self.partner, name="Табак")
        self.doc = document(StockReceipt, self.partner, (self.stock, 5, "10.00"))

    def _post(self, barrier):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            post_document(document_id=self.doc.id, actor=self.owner)
            return True
        except WarehouseError:
            return False
        finally:
            close_old_connections()

    def test_once(self):
        barrier = Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _n: self._post(barrier), range(2)))
        self.assertEqual(sorted(results), [False, True])
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, 5)
        self.assertEqual(StockMovement.objects.count(), 1)
