"""Stock documents (warehouse step 1, PQ-064): a receipt, a write-off or
an inventory is a draft the staff fill in; «Провести» changes the stock once.

Owner's decisions 2026-12-10: one module «Склад» (the stock of items is its
simple mode); a receipt has the purchase price at once (a list of suppliers
— later); one storage; the right «Склад» lets a storekeeper keep it without
the rest of Admin.

- **Receipt** adds what came in; the cost of a unit becomes the average
  purchase price of what is left (``StockItem.cost``).
- **Write-off** takes away no more than is left: count first.
- **Inventory** sets what is really there; the line keeps what the books
  said (``expected``).
- **Production** (step 5, owner 2026-12-10) makes semi-finished goods in
  advance: each line writes off what its tech card's batch is made of, in
  proportion to how much was made — below zero if need be, the kitchen is
  not stopped — and puts it in stock at the cost of what went into it (the
  average, as a receipt). Lines go in their order: dough made by the first
  is there for the bases of the next.

A posted document is not changed or deleted (Admin shows it read only): a
mistake is put right by a new document. Every change is a
``StockMovement`` of the document (``source_type`` ``stock_document``).

Locks: the document row, then its stock items in id order
(``apps/menu/stock.py:_lock_stock``) — as everywhere, stock items last; a
production locks what its lines are made of with them.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from core.i18n import _

DOCUMENT_SOURCE = "stock_document"
WAREHOUSE_SECTION = "warehouse"


class WarehouseError(Exception):
    """The document cannot be posted (the message is for the staff)."""


def may_keep_stock(user, partner_id) -> bool:
    """An active platform admin, or someone of this venue with the right
    «Склад» to change (checked when the document is posted)."""

    from apps.partners.networks import acts_for_partner

    if user is None or not getattr(user, "is_active", False):
        return False
    if user.is_superuser:
        return True
    if not acts_for_partner(user, partner_id):
        return False
    profile = getattr(user, "admin_access_profile", None)
    return profile is not None and profile.has_section_permission(WAREHOUSE_SECTION, "change")


def _whole(stock, quantity: Decimal) -> bool:
    return stock.unit != stock.Unit.PIECE or quantity == quantity.to_integral_value()


def _check_lines(document, lines) -> None:
    from apps.menu.models import StockDocument

    if not lines:
        raise WarehouseError(_("Добавьте в документ хотя бы одну строку."))
    seen = set()
    for line in lines:
        stock = line.stock_item
        if stock.partner_id != document.partner_id:
            raise WarehouseError(_("Товар склада другого заведения."))
        if line.quantity < 0 or (
            line.quantity == 0 and document.kind != StockDocument.Kind.INVENTORY
        ):
            raise WarehouseError(_("«{name}»: количество должно быть больше нуля.",
                                   name=stock.name))
        if not _whole(stock, line.quantity):
            raise WarehouseError(_("«{name}» считается в штуках — без дробей.", name=stock.name))
        if document.kind == StockDocument.Kind.RECEIPT and line.price is None:
            raise WarehouseError(_("«{name}»: укажите цену закупки.", name=stock.name))
        if document.kind == StockDocument.Kind.INVENTORY and stock.id in seen:
            raise WarehouseError(_("«{name}» — в двух строках: оставьте одну.",
                                   name=stock.name))
        seen.add(stock.id)


def _average(stock, quantity: Decimal, price: Decimal) -> Decimal:
    """The cost of a unit after a receipt: over what is left, if anything."""

    if stock.quantity <= 0:
        return price
    total = stock.quantity * stock.cost + quantity * price
    return (total / (stock.quantity + quantity)).quantize(
        Decimal("0.0001"), rounding=ROUND_HALF_UP
    )


QUANTITY_PLACES = Decimal("0.001")


def _recipes(lines) -> dict:
    """{semi-finished stock item id: its card, lines loaded} of a
    production's lines; ``WarehouseError`` for one without a card."""

    from apps.menu.models import TechCard

    cards = {
        card.product_id: card
        for card in TechCard.objects.filter(
            product_id__in={line.stock_item_id for line in lines}
        ).prefetch_related("lines")
    }
    for line in lines:
        if line.stock_item_id not in cards:
            raise WarehouseError(_(
                "«{name}» — не полуфабрикат: у него нет техкарты. Добавьте её в «Техкартах».",
                name=line.stock_item.name,
            ))
    return cards


def _produce(lines, cards, stocks, reason, source, actor) -> None:
    """Each line in turn: what its batch is made of goes, it comes in."""

    from apps.menu.stock import _record

    for line in lines:
        card = cards[line.stock_item_id]
        product = stocks[line.stock_item_id]
        share = line.quantity / card.output
        cost = Decimal(0)
        for part in card.lines.all():
            stock = stocks[part.stock_item_id]
            amount = (part.amount * share).quantize(QUANTITY_PLACES, rounding=ROUND_HALF_UP)
            cost += amount * stock.cost
            if amount:
                _record(stock, (None, None), -amount, reason, source, actor)
        each = cost / line.quantity
        product.cost = _average(product, line.quantity, each).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )
        product.save(update_fields=["cost", "updated_at"])
        _record(product, (None, None), line.quantity, reason, source, actor, unit_cost=each)


def post_document(*, document_id, actor) -> None:
    """Change the stock by a draft document, once; ``WarehouseError`` says
    why it cannot (nothing changes then)."""

    from apps.menu.models import StockDocument, StockMovement
    from apps.menu.stock import _lock_stock, _record

    reasons = {
        StockDocument.Kind.RECEIPT: StockMovement.Reason.RECEIPT,
        StockDocument.Kind.WRITE_OFF: StockMovement.Reason.WRITE_OFF,
        StockDocument.Kind.INVENTORY: StockMovement.Reason.INVENTORY,
        StockDocument.Kind.PRODUCTION: StockMovement.Reason.PRODUCTION,
    }
    with transaction.atomic():
        document = (
            StockDocument.objects.select_for_update(no_key=True).filter(id=document_id).first()
        )
        if document is None:
            raise WarehouseError(_("Документ не найден."))
        if not may_keep_stock(actor, document.partner_id):
            raise WarehouseError(_("Нет права «Склад» в этом заведении."))
        if document.status != StockDocument.Status.DRAFT:
            raise WarehouseError(_("Документ уже проведён."))
        lines = list(document.lines.select_related("stock_item").order_by("created_at", "id"))
        _check_lines(document, lines)
        source = (DOCUMENT_SOURCE, str(document.id))
        reason = reasons[document.kind]
        if document.kind == StockDocument.Kind.PRODUCTION:
            cards = _recipes(lines)
            ids = {line.stock_item_id for line in lines} | {
                part.stock_item_id for card in cards.values() for part in card.lines.all()
            }
            _produce(lines, cards, _lock_stock({stock_id: stock_id for stock_id in ids}),
                     reason, source, actor)
            _posted(document, actor)
            return
        stocks = _lock_stock({line.id: line.stock_item_id for line in lines})

        if document.kind == StockDocument.Kind.WRITE_OFF:
            wanted: dict = {}
            for line in lines:
                wanted[line.stock_item_id] = wanted.get(line.stock_item_id, 0) + line.quantity
            for line in lines:
                stock = stocks[line.id]
                if wanted.get(stock.id, 0) > stock.quantity:
                    raise WarehouseError(_(
                        "«{name}»: списать можно не больше, чем есть ({left}). Сначала "
                        "инвентаризация.", name=stock.name, left=shown(stock.quantity),
                    ))
                wanted.pop(stock.id, None)

        for line in lines:
            stock = stocks[line.id]
            unit_cost = None
            if document.kind == StockDocument.Kind.RECEIPT:
                stock.cost = _average(stock, line.quantity, line.price)
                stock.save(update_fields=["cost", "updated_at"])
                delta, unit_cost = line.quantity, line.price
            elif document.kind == StockDocument.Kind.WRITE_OFF:
                delta = -line.quantity
            else:
                line.expected = stock.quantity
                line.save(update_fields=["expected", "updated_at"])
                delta = line.quantity - stock.quantity
            if delta:
                _record(stock, (None, None), delta, reason, source, actor, unit_cost=unit_cost)
        _posted(document, actor)


def _posted(document, actor) -> None:
    from apps.menu.models import StockDocument

    document.status = StockDocument.Status.POSTED
    document.posted_at = timezone.now()
    document.posted_by = actor
    document.save(update_fields=["status", "posted_at", "posted_by", "updated_at"])


def shown(value) -> str:
    """A quantity as people write it: 5, 2.5, -1."""

    value = Decimal(value)
    if value == value.to_integral_value():
        return str(int(value))
    return format(value.normalize(), "f")
