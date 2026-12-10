"""Warehouse reports (step 6, PQ-064, owner 2026-12-10): the flow of each
stock item over a period, losses and what to buy — read only, from the
stock movements (``StockMovement``), each of which keeps the cost of a unit
at its moment (``unit_cost``) and the average after it (``cost_after``).
Movements made before step 6 have no cost: their money is unknown (None).

The margin of what was sold needs orders and refunds too:
``apps/analytics/stock_reports.py``. Admin shows all four in «Отчёты».
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")
TENTH = Decimal("0.1")
USE_DAYS = 14  # «Что закупить»: the use of the last two weeks

# Columns of the flow: what moved a stock item, by kind.
FLOW_GROUPS = {
    "receipt": ("receipt",),
    "sales": ("order", "quick_sale", "cancel", "refund"),
    "write_off": ("write_off",),
    "production": ("production",),
    "counts": ("inventory", "count"),
}
# What uses goods up (``to_buy``): sales net of what came back, write-offs
# and what productions took (not what they made).
USE = ("order", "quick_sale", "cancel", "refund", "write_off")


@dataclass
class Amount:
    quantity: Decimal = Decimal(0)
    value: Decimal | None = Decimal(0)

    def add(self, quantity, unit_cost) -> None:
        self.quantity += Decimal(quantity)
        if unit_cost is None or self.value is None:
            self.value = None
        else:
            self.value = (self.value + Decimal(quantity) * Decimal(unit_cost)).quantize(CENT)


@dataclass
class FlowRow:
    stock: object
    opening: Amount
    closing: Amount
    moves: dict = field(default_factory=dict)


def _balance(movement) -> Amount:
    if movement is None:
        return Amount()
    quantity, cost_after = movement
    value = None if cost_after is None else (quantity * cost_after).quantize(CENT)
    return Amount(quantity=Decimal(quantity), value=value)


def _last_before(partner_id, moment) -> dict:
    """{stock item id: (balance, cost after)} of its last movement before
    ``moment``."""

    from apps.menu.models import StockMovement

    last: dict = {}
    for stock_id, balance, cost_after in StockMovement.objects.filter(
        partner_id=partner_id, created_at__lt=moment
    ).order_by("stock_item_id", "created_at").values_list(
        "stock_item_id", "balance_after", "cost_after"
    ):
        last[stock_id] = (balance, cost_after)
    return last


def flow(partner_id, start, end) -> list[FlowRow]:
    """Each stock item that moved in [start, end) or has something: what
    there was, what moved it by kind and what there is at the end — in its
    unit and in money."""

    from apps.menu.models import StockItem, StockMovement

    group_of = {reason: group for group, reasons in FLOW_GROUPS.items() for reason in reasons}
    opening, closing = _last_before(partner_id, start), _last_before(partner_id, end)
    moves: dict = {}
    for stock_id, reason, delta, unit_cost in StockMovement.objects.filter(
        partner_id=partner_id, created_at__gte=start, created_at__lt=end
    ).values_list("stock_item_id", "reason", "delta", "unit_cost"):
        by_group = moves.setdefault(stock_id, {group: Amount() for group in FLOW_GROUPS})
        by_group[group_of[reason]].add(delta, unit_cost)
    rows = []
    for stock in StockItem.objects.filter(partner_id=partner_id).order_by("name"):
        row = FlowRow(
            stock=stock, opening=_balance(opening.get(stock.id)),
            closing=_balance(closing.get(stock.id)),
            moves=moves.get(stock.id, {group: Amount() for group in FLOW_GROUPS}),
        )
        if stock.id in moves or row.opening.quantity or row.closing.quantity:
            rows.append(row)
    return rows


@dataclass
class LossRow:
    stock: object
    kind: str  # a write-off reason, "shortage" or "surplus"
    quantity: Decimal
    value: Decimal | None


def losses(partner_id, start, end) -> tuple[list[LossRow], dict]:
    """Write-offs by their reason and what stocktakes and counts found
    missing (``shortage``) or over (``surplus``) in [start, end), with the
    money of each kind."""

    from apps.menu.models import StockDocument, StockMovement
    from apps.menu.warehouse import DOCUMENT_SOURCE

    movements = list(
        StockMovement.objects.filter(
            partner_id=partner_id, created_at__gte=start, created_at__lt=end,
            reason__in=("write_off", "inventory", "count"),
        ).select_related("stock_item").order_by("stock_item__name")
    )
    reasons = dict(
        StockDocument.objects.filter(
            id__in={m.source_id for m in movements if m.source_type == DOCUMENT_SOURCE}
        ).values_list("id", "reason")
    )
    found: dict = {}
    for movement in movements:
        if movement.reason == "write_off":
            kind = reasons.get(_uuid(movement.source_id)) or "other"
        else:
            kind = "shortage" if movement.delta < 0 else "surplus"
        amount = found.setdefault((kind, movement.stock_item_id), (movement.stock_item, Amount()))
        amount[1].add(abs(movement.delta), movement.unit_cost)
    rows = [LossRow(stock=stock, kind=kind, quantity=amount.quantity, value=amount.value)
            for (kind, _stock_id), (stock, amount) in found.items()]
    rows.sort(key=lambda row: (row.kind, -(row.value or 0), row.stock.name))
    totals: dict = {}
    for row in rows:
        if row.value is not None:
            totals[row.kind] = totals.get(row.kind, Decimal(0)) + row.value
    return rows, totals


def _uuid(value):
    from uuid import UUID

    try:
        return UUID(value)
    except (TypeError, ValueError):
        return None


@dataclass
class BuyRow:
    stock: object
    quantity: Decimal
    low_level: Decimal
    per_day: Decimal | None  # used a day over the last ``USE_DAYS`` days
    days_left: Decimal | None  # None — nothing was used
    last_price: Decimal | None  # of the last receipt
    semi_finished: bool  # made in «Приготовлениях», not bought


def to_buy(partner_id, *, now) -> list[BuyRow]:
    """The stock items at their «Осталось мало» or below, with how much a
    day went over the last two weeks and for how many days what is left
    lasts — the soonest first."""

    from django.db.models import F

    from apps.menu.models import StockItem, StockMovement

    stocks = list(
        StockItem.objects.filter(partner_id=partner_id, quantity__lte=F("low_level"))
        .prefetch_related("recipes")
    )
    ids = [stock.id for stock in stocks]
    used: dict = {}
    for stock_id, reason, delta in StockMovement.objects.filter(
        stock_item_id__in=ids, created_at__gte=now - timedelta(days=USE_DAYS),
        created_at__lt=now, reason__in=(*USE, "production"),
    ).values_list("stock_item_id", "reason", "delta"):
        if reason == "production" and delta > 0:
            continue  # what was made is not used up
        used[stock_id] = used.get(stock_id, Decimal(0)) - delta
    prices: dict = {}
    for stock_id, unit_cost in StockMovement.objects.filter(
        stock_item_id__in=ids, reason="receipt"
    ).order_by("created_at").values_list("stock_item_id", "unit_cost"):
        prices[stock_id] = unit_cost
    rows = []
    for stock in stocks:
        use = used.get(stock.id, Decimal(0))
        per_day = (use / USE_DAYS).quantize(TENTH, rounding=ROUND_HALF_UP) if use > 0 else None
        days_left = None
        if per_day:
            days_left = (max(stock.quantity, Decimal(0)) / (use / USE_DAYS)).quantize(
                TENTH, rounding=ROUND_HALF_UP
            )
        rows.append(BuyRow(
            stock=stock, quantity=stock.quantity, low_level=stock.low_level, per_day=per_day,
            days_left=days_left, last_price=prices.get(stock.id),
            semi_finished=bool(stock.recipes.all()),
        ))
    rows.sort(key=lambda row: (row.days_left is None, row.days_left or 0, row.stock.name))
    return rows
