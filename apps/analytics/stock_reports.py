"""«Маржа по позициям» (warehouse step 6, PQ-064, owner 2026-12-10): what
was sold in a period, its revenue, the cost of what it took from the stock
at the moment of the sale and the margin — by menu item and variant.

- Sold — the item lines of orders paid in the period (``Order.paid_at``),
  at the prices of their lines (before discounts of the bill and bonuses).
- Cost — what those orders took from the stock (``StockMovement`` of the
  order, at each one's ``unit_cost``): goods or a tech card's ingredients.
- A refund made in the period takes back its lines' revenue; what it put
  back in stock (the staff's tick) takes back its cost. Goods not put back
  stay a cost.
- An item that took nothing from the stock (no goods counted, no tech card)
  has no cost: it is listed without margin and left out of the margin total.

The other stock reports: ``apps/menu/stock_reports.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")


@dataclass
class MarginRow:
    name: str
    quantity: int
    revenue: Decimal
    cost: Decimal | None  # None — nothing was taken from the stock

    @property
    def margin(self) -> Decimal | None:
        return None if self.cost is None else self.revenue - self.cost

    @property
    def margin_share(self) -> Decimal | None:
        """The margin in percent of the revenue."""

        if self.margin is None or not self.revenue:
            return None
        return (self.margin / self.revenue * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


@dataclass
class MarginTotals:
    revenue: Decimal
    counted_revenue: Decimal  # of the items with a cost
    cost: Decimal
    unknown: int  # movements made before step 6, without a cost

    @property
    def margin(self) -> Decimal:
        return self.counted_revenue - self.cost

    @property
    def margin_share(self) -> Decimal | None:
        if not self.counted_revenue:
            return None
        return (self.margin / self.counted_revenue * 100).quantize(
            Decimal("0.1"), rounding=ROUND_HALF_UP
        )


def _money(value) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def margin(partner_id, start, end) -> tuple[list[MarginRow], MarginTotals]:
    from apps.billing.models import RefundLine
    from apps.menu.models import MenuItem, MenuItemVariant, StockMovement
    from apps.menu.stock import ORDER_SOURCE
    from apps.orders.models import Order, OrderItem

    paid = list(
        Order.objects.filter(partner_id=partner_id, paid_at__gte=start, paid_at__lt=end)
        .exclude(status=Order.Status.CANCELED).values_list("id", flat=True)
    )
    sold: dict = {}  # key -> [quantity, revenue]
    for item_id, variant_id, quantity, unit_price in OrderItem.objects.filter(
        order_id__in=paid, kind=OrderItem.Kind.ITEM, menu_item__isnull=False
    ).values_list("menu_item_id", "variant_id", "quantity", "unit_price"):
        line = sold.setdefault((item_id, variant_id), [0, Decimal(0)])
        line[0] += quantity
        line[1] += Decimal(unit_price) * quantity
    for item_id, variant_id, quantity, line_total in RefundLine.objects.filter(
        refund__partner_id=partner_id, refund__created_at__gte=start, refund__created_at__lt=end,
        bill_item__order_item__menu_item__isnull=False,
    ).values_list(
        "bill_item__order_item__menu_item_id", "bill_item__order_item__variant_id",
        "bill_item__quantity", "bill_item__line_total",
    ):
        line = sold.setdefault((item_id, variant_id), [0, Decimal(0)])
        line[0] -= quantity
        line[1] -= Decimal(line_total)

    costs: dict = {}
    unknown = 0
    taken = StockMovement.objects.filter(
        partner_id=partner_id, source_type=ORDER_SOURCE,
        source_id__in=[str(order_id) for order_id in paid],
        reason__in=(StockMovement.Reason.ORDER, StockMovement.Reason.QUICK_SALE),
    )
    put_back = StockMovement.objects.filter(
        partner_id=partner_id, reason=StockMovement.Reason.REFUND,
        created_at__gte=start, created_at__lt=end,
    )
    for queryset in (taken, put_back):
        for item_id, variant_id, delta, unit_cost in queryset.values_list(
            "item_id", "variant_id", "delta", "unit_cost"
        ):
            key = (item_id, variant_id)
            if unit_cost is None:
                unknown += 1
                costs.setdefault(key, Decimal(0))
                continue
            costs[key] = costs.get(key, Decimal(0)) - Decimal(delta) * Decimal(unit_cost)

    keys = set(sold) | set(costs)
    items = dict(MenuItem.objects.filter(id__in={key[0] for key in keys}).values_list("id",
                                                                                       "name"))
    variants = dict(MenuItemVariant.objects.filter(
        id__in={key[1] for key in keys if key[1]}
    ).values_list("id", "name"))
    rows = []
    for key in keys:
        quantity, revenue = sold.get(key, [0, Decimal(0)])
        name = items.get(key[0], "—")
        if key[1]:
            name = f"{name}, {variants.get(key[1], '—')}"
        cost = _money(costs[key]) if key in costs else None
        rows.append(MarginRow(name=name, quantity=quantity, revenue=_money(revenue), cost=cost))
    rows.sort(key=lambda row: (-(row.margin if row.margin is not None else row.revenue),
                               row.name))
    totals = MarginTotals(
        revenue=sum((row.revenue for row in rows), Decimal("0.00")),
        counted_revenue=sum((row.revenue for row in rows if row.cost is not None),
                            Decimal("0.00")),
        cost=sum((row.cost for row in rows if row.cost is not None), Decimal("0.00")),
        unknown=unknown,
    )
    return rows, totals
