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

A posted document is not changed or deleted (Admin shows it read only): a
mistake is put right by a new document. Every change is a
``StockMovement`` of the document (``source_type`` ``stock_document``).

Locks: the document row, then its stock items in id order
(``apps/menu/stock.py:_lock_stock``) — as everywhere, stock items last.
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


def post_document(*, document_id, actor) -> None:
    """Change the stock by a draft document, once; ``WarehouseError`` says
    why it cannot (nothing changes then)."""

    from apps.menu.models import StockDocument, StockMovement
    from apps.menu.stock import _lock_stock, _record

    reasons = {
        StockDocument.Kind.RECEIPT: StockMovement.Reason.RECEIPT,
        StockDocument.Kind.WRITE_OFF: StockMovement.Reason.WRITE_OFF,
        StockDocument.Kind.INVENTORY: StockMovement.Reason.INVENTORY,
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
        stocks = _lock_stock({line.id: line.stock_item_id for line in lines})
        source = (DOCUMENT_SOURCE, str(document.id))
        reason = reasons[document.kind]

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
            if document.kind == StockDocument.Kind.RECEIPT:
                stock.cost = _average(stock, line.quantity, line.price)
                stock.save(update_fields=["cost", "updated_at"])
                delta = line.quantity
            elif document.kind == StockDocument.Kind.WRITE_OFF:
                delta = -line.quantity
            else:
                line.expected = stock.quantity
                line.save(update_fields=["expected", "updated_at"])
                delta = line.quantity - stock.quantity
            if delta:
                _record(stock, (None, None), delta, reason, source, actor)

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
