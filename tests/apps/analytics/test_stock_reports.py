"""Warehouse step 6 (PQ-064, owner 2026-12-10): reports in Admin «Отчёты» —
margin by item, the flow of each stock item, losses and what to buy. The
cost of what was sold is the one at the moment of the sale: every stock
movement keeps the cost of a unit (``StockMovement.unit_cost``) and the
average after it (``cost_after``)."""

from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.analytics.stock_reports import margin
from apps.billing.counter_sales import sell_at_counter
from apps.billing.models import Payment
from apps.billing.services import cancel_order, refund_bill_lines
from apps.menu.models import (
    MenuItem,
    MenuItemVariant,
    StockInventory,
    StockItem,
    StockMovement,
    StockProduction,
    StockReceipt,
    StockWriteOff,
)
from apps.menu.stock_reports import flow, losses, to_buy
from apps.menu.warehouse import post_document
from apps.orders.models import Order
from apps.orders.services import create_order
from apps.partners.models import PartnerBotSettings
from apps.users.constants import AdminAccessPreset
from apps.users.models import GuestProfile, TelegramAccount, User
from tests.apps.billing.test_counter_sale import make_staff
from tests.apps.menu.test_options import options_module
from tests.apps.menu.test_semi_finished import recipe, stocked
from tests.apps.menu.test_stock import stock_module
from tests.apps.menu.test_tech_cards import card, tech_cards_module
from tests.apps.menu.test_warehouse import document
from tests.apps.users.test_admin_navigation import admin_user
from tests.webapp.test_guest_api import make_venue

G = StockItem.Unit.GRAM
ML = StockItem.Unit.MILLILITRE


class ReportsFixture(TestCase):
    """Лате (80.00): 18 г кави (0.90 / г) і 200 мл молока (0.05 / мл) —
    26.20 a portion."""

    def setUp(self):
        self.partner = make_venue("Звіти")
        stock_module(self.partner)
        tech_cards_module(self.partner)
        PartnerBotSettings.objects.filter(partner=self.partner).update(
            module_quick_sale_enabled=True, module_billing_enabled=True,
        )
        self.owner = admin_user(self.partner, "rep_owner", AdminAccessPreset.OWNER, owner=True)
        self.seller = make_staff(self.partner)
        self.latte = MenuItem.objects.get(partner=self.partner, name="Лате")
        MenuItem.objects.filter(pk=self.latte.pk).update(available_for_pickup=True)
        self.coffee = stocked(self.partner, "Кава")
        self.milk = stocked(self.partner, "Молоко", unit=ML)
        self.receive((self.coffee, 1000, "0.90"), (self.milk, 5000, "0.05"))
        card([(self.coffee, 18), (self.milk, 200)], item=self.latte)
        self.now = timezone.now()

    def receive(self, *lines):
        post_document(document_id=document(StockReceipt, self.partner, *lines, supplier="A").id,
                      actor=self.owner)

    def sell(self, *lines):
        return sell_at_counter(
            partner_id=self.partner.id, seller=self.seller, customer_code="",
            items=[{"menu_item_id": item.id, "quantity": quantity, **extra}
                   for item, quantity, *rest in lines for extra in [rest[0] if rest else {}]],
            payment=Payment.Method.CASH,
        )

    def period(self, days=1):
        return self.now - timedelta(days=days), self.now + timedelta(minutes=5)


class MovementCostTests(ReportsFixture):
    def test_a_receipt_keeps_its_price_and_the_new_average(self):
        self.receive((self.coffee, 1000, "1.10"))
        move = StockMovement.objects.filter(stock_item=self.coffee).order_by("created_at").last()
        self.assertEqual((move.unit_cost, move.cost_after), (Decimal("1.10"), Decimal("1.0000")))

    def test_a_sale_takes_the_average_of_its_moment(self):
        self.sell((self.latte, 1))
        self.receive((self.coffee, 1000, "1.10"))  # later prices do not change it
        move = StockMovement.objects.get(stock_item=self.coffee,
                                         reason=StockMovement.Reason.QUICK_SALE)
        self.assertEqual((move.unit_cost, move.cost_after), (Decimal("0.90"), Decimal("0.90")))

    def test_a_cancel_gives_back_at_the_cost_it_took(self):
        guest = GuestProfile.objects.create(
            partner=self.partner, telegram_account=TelegramAccount.objects.create(telegram_id=8)
        )
        order = create_order(
            partner_id=self.partner.id, guest=guest, channel=Order.Channel.PICKUP,
            payment_timing=Order.PaymentTiming.ON_RECEIPT, notify_staff=False,
            items=[{"menu_item_id": self.latte.id, "item_name": "Лате",
                    "unit_price": self.latte.price, "quantity": 1}],
        )
        self.receive((self.coffee, 982, "2.00"))  # the average moves to 1.45
        cancel_order(order=order)
        back = StockMovement.objects.get(stock_item=self.coffee, reason=StockMovement.Reason.CANCEL)
        self.assertEqual(back.unit_cost, Decimal("0.90"))

    def test_production_puts_it_in_at_its_batch_cost(self):
        sauce = stocked(self.partner, "Соус")
        recipe(sauce, 100, [(self.milk, 100)])
        for _batch in range(2):
            post_document(document_id=document(StockProduction, self.partner, (sauce, 100)).id,
                          actor=self.owner)
            # The milk costs more for the second batch: 0.10 on average.
            self.receive((self.milk, 4900, "0.15"))
        made = StockMovement.objects.filter(stock_item=sauce).order_by("created_at")
        used = StockMovement.objects.filter(
            stock_item=self.milk, reason=StockMovement.Reason.PRODUCTION
        ).order_by("created_at")
        self.assertEqual([move.unit_cost for move in made], [Decimal("0.05"), Decimal("0.10")])
        self.assertEqual([move.unit_cost for move in used], [Decimal("0.05"), Decimal("0.10")])
        self.assertEqual(made.last().cost_after, Decimal("0.0750"))


class MarginTests(ReportsFixture):
    def row(self, rows, name):
        return next(row for row in rows if row.name == name)

    def test_what_was_sold_its_revenue_cost_and_margin(self):
        self.sell((self.latte, 2))
        rows, totals = margin(self.partner.id, *self.period())
        latte = self.row(rows, "Лате")
        self.assertEqual((latte.quantity, latte.revenue, latte.cost, latte.margin),
                         (2, Decimal("160.00"), Decimal("52.40"), Decimal("107.60")))
        self.assertEqual(latte.margin_share, Decimal("67.3"))
        self.assertEqual((totals.revenue, totals.cost, totals.margin),
                         (Decimal("160.00"), Decimal("52.40"), Decimal("107.60")))

    def test_the_cost_of_its_moment_stays(self):
        self.sell((self.latte, 1))
        self.receive((self.coffee, 1000, "1.90"))
        self.assertEqual(self.row(margin(self.partner.id, *self.period())[0], "Лате").cost,
                         Decimal("26.20"))

    def test_only_paid_in_the_period(self):
        guest = GuestProfile.objects.create(
            partner=self.partner, telegram_account=TelegramAccount.objects.create(telegram_id=9)
        )
        create_order(  # not paid
            partner_id=self.partner.id, guest=guest, channel=Order.Channel.PICKUP,
            payment_timing=Order.PaymentTiming.ON_RECEIPT, notify_staff=False,
            items=[{"menu_item_id": self.latte.id, "item_name": "Лате",
                    "unit_price": self.latte.price, "quantity": 1}],
        )
        old = self.sell((self.latte, 3)).order
        Order.objects.filter(pk=old.pk).update(paid_at=self.now - timedelta(days=10))
        self.assertEqual(margin(self.partner.id, *self.period())[0], [])
        rows, _totals = margin(self.partner.id, *self.period(days=30))
        self.assertEqual(self.row(rows, "Лате").quantity, 3)

    def test_an_item_with_no_cost_is_left_out_of_the_margin(self):
        tea = MenuItem.objects.create(partner=self.partner, category=self.latte.category,
                                      name="Чай", price="40.00")
        self.sell((self.latte, 1), (tea, 1))
        rows, totals = margin(self.partner.id, *self.period())
        tea_row = self.row(rows, "Чай")
        self.assertEqual((tea_row.revenue, tea_row.cost, tea_row.margin),
                         (Decimal("40.00"), None, None))
        self.assertEqual((totals.revenue, totals.counted_revenue, totals.margin),
                         (Decimal("120.00"), Decimal("80.00"), Decimal("53.80")))

    def test_variants_are_rows_of_their_own(self):
        options_module(self.partner)
        small = MenuItemVariant.objects.create(item=self.latte, name="250 мл", price="80.00")
        big = MenuItemVariant.objects.create(item=self.latte, name="400 мл", price="95.00")
        card([(self.coffee, 18), (self.milk, 300)], item=self.latte, variant=big)
        self.sell((self.latte, 1, {"variant_id": small.id}),
                  (self.latte, 1, {"variant_id": big.id}))
        rows, _totals = margin(self.partner.id, *self.period())
        self.assertEqual(
            (self.row(rows, "Лате, 250 мл").cost, self.row(rows, "Лате, 400 мл").cost),
            (Decimal("26.20"), Decimal("31.20")),
        )

    def test_a_refund_takes_back_its_revenue_and_what_came_back(self):
        sale = self.sell((self.latte, 1), (self.latte, 2))
        lines = list(sale.bill.items.order_by("quantity"))
        refund_bill_lines(bill=sale.bill, bill_item_ids=[lines[0].id], actor=self.owner,
                          reason_code="input_error", method="cash", restock=True)
        latte = self.row(margin(self.partner.id, *self.period())[0], "Лате")
        self.assertEqual((latte.quantity, latte.revenue, latte.cost),
                         (2, Decimal("160.00"), Decimal("52.40")))

    def test_a_refund_without_restock_keeps_the_cost(self):
        sale = self.sell((self.latte, 1))
        refund_bill_lines(bill=sale.bill, bill_item_ids=[sale.bill.items.get().id],
                          actor=self.owner, reason_code="input_error", method="cash")
        latte = self.row(margin(self.partner.id, *self.period())[0], "Лате")
        self.assertEqual((latte.quantity, latte.revenue, latte.cost, latte.margin),
                         (0, Decimal("0.00"), Decimal("26.20"), Decimal("-26.20")))

    def test_another_venue_is_not_counted(self):
        self.sell((self.latte, 1))
        rows, totals = margin(make_venue("Інша").id, *self.period())
        self.assertEqual((rows, totals.revenue), ([], Decimal("0.00")))


class FlowTests(ReportsFixture):
    def row(self, stock, *period):
        return next(row for row in flow(self.partner.id, *(period or self.period()))
                    if row.stock == stock)

    def test_opening_moves_and_closing_in_units_and_money(self):
        StockMovement.objects.filter(stock_item=self.coffee).update(
            created_at=self.now - timedelta(days=3)
        )
        self.sell((self.latte, 2))  # 36 g
        post_document(document_id=document(StockWriteOff, self.partner, (self.coffee, 10),
                                           reason="spoiled").id, actor=self.owner)
        self.receive((self.coffee, 100, "1.40"))
        coffee = self.row(self.coffee)
        self.assertEqual((coffee.opening.quantity, coffee.opening.value),
                         (Decimal(1000), Decimal("900.00")))
        self.assertEqual((coffee.moves["receipt"].quantity, coffee.moves["receipt"].value),
                         (Decimal(100), Decimal("140.00")))
        self.assertEqual((coffee.moves["sales"].quantity, coffee.moves["sales"].value),
                         (Decimal(-36), Decimal("-32.40")))
        self.assertEqual(coffee.moves["write_off"].quantity, Decimal(-10))
        self.assertEqual(coffee.closing.quantity, Decimal(1054))

    def test_production_and_counts(self):
        sauce = stocked(self.partner, "Соус")
        recipe(sauce, 100, [(self.milk, 100)])
        post_document(document_id=document(StockProduction, self.partner, (sauce, 200)).id,
                      actor=self.owner)
        post_document(document_id=document(StockInventory, self.partner, (sauce, 150)).id,
                      actor=self.owner)
        sauce_row, milk_row = self.row(sauce), self.row(self.milk)
        self.assertEqual((sauce_row.moves["production"].quantity,
                          sauce_row.moves["counts"].quantity, sauce_row.closing.quantity),
                         (Decimal(200), Decimal(-50), Decimal(150)))
        self.assertEqual(milk_row.moves["production"].quantity, Decimal(-200))

    def test_quiet_goods_are_not_listed(self):
        stocked(self.partner, "Нічого")
        self.assertEqual({row.stock.name for row in flow(self.partner.id, *self.period())},
                         {"Кава", "Молоко"})


class LossesTests(ReportsFixture):
    def test_write_offs_by_reason_and_stocktake_shortages(self):
        for reason, quantity in (("spoiled", 10), ("own_needs", 5), ("spoiled", 20)):
            post_document(document_id=document(StockWriteOff, self.partner,
                                               (self.coffee, quantity), reason=reason).id,
                          actor=self.owner)
        post_document(document_id=document(StockInventory, self.partner, (self.milk, 4900)).id,
                      actor=self.owner)
        rows, totals = losses(self.partner.id, *self.period())
        self.assertEqual(
            {(row.kind, row.stock.name): (row.quantity, row.value) for row in rows},
            {("spoiled", "Кава"): (Decimal(30), Decimal("27.00")),
             ("own_needs", "Кава"): (Decimal(5), Decimal("4.50")),
             ("shortage", "Молоко"): (Decimal(100), Decimal("5.00"))},
        )
        self.assertEqual(totals["spoiled"], Decimal("27.00"))
        self.assertEqual(sum(totals.values()), Decimal("36.50"))

    def test_a_surplus_is_its_own_line(self):
        post_document(document_id=document(StockInventory, self.partner, (self.milk, 5010)).id,
                      actor=self.owner)
        rows, totals = losses(self.partner.id, *self.period())
        self.assertEqual([(row.kind, row.quantity) for row in rows], [("surplus", Decimal(10))])
        self.assertEqual(totals, {"surplus": Decimal("0.50")})


class ToBuyTests(ReportsFixture):
    def test_at_its_level_or_below_with_the_days_it_lasts(self):
        StockItem.objects.filter(pk=self.coffee.pk).update(low_level=1000)
        StockMovement.objects.filter(stock_item=self.coffee).update(
            created_at=self.now - timedelta(days=30)
        )
        self.sell((self.latte, 14))  # 252 g in 14 days: 18 g a day
        sugar = stocked(self.partner, "Цукор", 24, "0.03")
        StockItem.objects.filter(pk=sugar.pk).update(low_level=100)
        post_document(document_id=document(StockWriteOff, self.partner, (sugar, 14),
                                           reason="spoiled").id, actor=self.owner)
        rows = to_buy(self.partner.id, now=self.now + timedelta(minutes=1))
        # The soonest first: sugar lasts 10 days (1 g a day).
        self.assertEqual([(row.stock, row.days_left) for row in rows],
                         [(sugar, Decimal("10.0")), (self.coffee, Decimal("41.6"))])
        coffee = rows[1]
        self.assertEqual((coffee.quantity, coffee.per_day, coffee.days_left, coffee.last_price),
                         (Decimal(748), Decimal("18.0"), Decimal("41.6"), Decimal("0.90")))

    def test_without_use_the_days_are_unknown_and_below_zero_none(self):
        StockItem.objects.filter(pk=self.milk.pk).update(low_level=5000)
        rows = to_buy(self.partner.id, now=self.now)
        self.assertEqual([(row.stock, row.per_day, row.days_left) for row in rows],
                         [(self.milk, None, None)])
        StockItem.objects.filter(pk=self.coffee.pk).update(quantity=-5)
        self.sell((self.latte, 1))
        coffee = next(row for row in to_buy(self.partner.id, now=self.now + timedelta(minutes=1))
                      if row.stock == self.coffee)
        self.assertEqual(coffee.days_left, Decimal(0))

    def test_a_semi_finished_one_is_marked_and_making_it_is_no_use(self):
        sauce = stocked(self.partner, "Соус")
        StockItem.objects.filter(pk=sauce.pk).update(low_level=1000)
        recipe(sauce, 100, [(self.milk, 100)])
        post_document(document_id=document(StockProduction, self.partner, (sauce, 100)).id,
                      actor=self.owner)
        post_document(document_id=document(StockWriteOff, self.partner, (sauce, 28),
                                           reason="spoiled").id, actor=self.owner)
        row = next(row for row in to_buy(self.partner.id, now=self.now + timedelta(minutes=1))
                   if row.stock == sauce)
        # 28 g in 14 days used; the 100 g made are not.
        self.assertEqual((row.semi_finished, row.per_day), (True, Decimal("2.0")))


class ReportPagesTests(ReportsFixture):
    def page(self, name, **params):
        return self.client.get(reverse(f"admin:analytics_partnerdailymetric_{name}"), params)

    def groups(self):
        navigation = self.client.get(reverse("admin:index")).context["sidebar_navigation"]
        return {str(group.get("title", "")): [str(entry["title"]) for entry in group["items"]]
                for group in navigation}

    def test_the_owner_sees_the_four_in_reports(self):
        self.client.force_login(self.owner)
        self.sell((self.latte, 2))
        self.assertTrue({"Маржа по позициям", "Движение по складу", "Потери",
                         "Что закупить"} <= set(self.groups()["Отчёты"]))
        page = self.page("margin")
        self.assertContains(page, "Лате")
        self.assertRegex(page.content.decode(), r"107[.,]60")
        for name in ("stock_flow", "stock_losses", "stock_purchase"):
            with self.subTest(name):
                self.assertEqual(self.page(name).status_code, 200)

    def test_the_period_is_chosen(self):
        self.client.force_login(self.owner)
        old = self.sell((self.latte, 1)).order
        Order.objects.filter(pk=old.pk).update(paid_at=self.now - timedelta(days=40))
        today = timezone.localdate()
        self.assertNotContains(self.page("margin"), "Лате")
        page = self.page("margin", start=(today - timedelta(days=45)).isoformat(),
                         end=today.isoformat())
        self.assertContains(page, "Лате")

    def test_the_storekeeper_sees_the_stock_reports_but_not_the_money(self):
        keeper = admin_user(self.partner, "rep_keeper", AdminAccessPreset.STOREKEEPER)
        self.client.force_login(keeper)
        self.assertEqual(self.page("margin").status_code, 403)
        self.assertEqual(self.page("stock_flow").status_code, 200)
        self.assertEqual(set(self.groups()["Отчёты"]),
                         {"Движение по складу", "Потери", "Что закупить"})

    def test_a_cashier_sees_none(self):
        self.client.force_login(admin_user(self.partner, "rep_cashier", AdminAccessPreset.CASHIER))
        for name in ("margin", "stock_flow", "stock_losses", "stock_purchase"):
            with self.subTest(name):
                self.assertEqual(self.page(name).status_code, 403)

    def test_hidden_without_the_warehouse(self):
        self.client.force_login(self.owner)
        stock_module(self.partner, on=False)
        self.assertFalse({"Маржа по позициям", "Движение по складу"}
                         & set(self.groups().get("Отчёты", [])))
        self.assertEqual(self.page("stock_flow").status_code, 403)

    def test_only_this_venues_goods(self):
        other = make_venue("Сусіди")
        stock_module(other)
        StockItem.objects.create(partner=other, name="Сусідська кава", unit=G, quantity=5)
        self.client.force_login(self.owner)
        self.assertNotContains(self.page("stock_purchase"), "Сусідська")
        self.assertNotContains(self.page("stock_flow"), "Сусідська")

    def test_the_platform_picks_the_venue(self):
        root = User.objects.create_superuser(username="rep_root", password="x")
        self.client.force_login(root)
        make_venue("Альфа")  # the first by name
        self.sell((self.latte, 1))
        page = self.page("margin", partner=str(self.partner.id))
        self.assertContains(page, "Лате")
