"""Poster's stock → «нет в наличии» (owner 2026-12-10; docs/architecture/POSTER.md,
«Склад Poster»).

A setting of the venue, off by default (``PosterConnection.hide_out_of_stock``,
``set_stock_mode``): many venues do not keep stock in Poster and it goes below
zero there. While it is on:

- a product (Poster's type 3) with nothing left on the spot's storages, and a
  size of a product when Poster gives its place on the storage, is not sold;
  back on sale when stock comes back. A tech card has no stock of its own: it
  is hidden in Poster, as before; Botera's own tech cards and storage are a
  later plan;
- what the stock says changes «в наличии» only when the stock changes its
  mind (``PosterRef.out_of_stock``), as Poster's «скрыт» does
  (``hidden_in_poster``): Botera's stop list survives; an item hidden in
  Poster stays hidden when its stock comes back. A product with sizes is not
  sold when no size on sale is left;
- Poster's stock wins: Botera does not count its own stock of Poster's
  items — switching on turns off their «Учитывать остаток», and it is read
  only in Admin while on (``selectors.poster_fields``).

``fetch_leftovers`` reads Poster outside any transaction
(``storage.getStorageLeftovers`` per storage of the spot from
``access.getSpots``, products and product modifiers, zero rows too; without
the spot's list — the totals of the account). A product not in the answer is
not known and is not hidden. The reading comes after the menu (the button,
the night, menu webhooks) and, at most once a minute, after a ``stock``
webhook (``webhooks.py``).

Dishes (warehouse step 7, owner 2026-12-11) — a setting of their own, off by
default (``hide_short_dishes``, ``set_dish_mode``): a dish of Poster is not
sold while the spot's storages have less of an ingredient than one portion
takes (its tech card read with the menu: ``PosterRef.recipe``); a
semi-finished one counts by its own leftover; an ingredient Poster does not
count is not counted. Poster keeps the stock: Botera only reads
(``fetch_ingredient_leftovers``, ingredients and prepacks).

Locks: ``PosterConnection`` → the venue's linked ``MenuItem`` rows by id →
their ``MenuItemVariant`` rows by id (``no_key``) — as the menu sync takes
them, so a reading waits for a sync of the same venue and sees what it wrote.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from apps.integrations.poster.client import PosterClient, PosterError
from apps.integrations.poster.menu_sync import PosterSyncError, _remember_error, _require_working
from apps.integrations.poster.models import PosterConnection, PosterRef
from apps.integrations.poster.services import PosterConnectError, may_manage_poster
from apps.menu.models import MenuItem, MenuItemVariant
from core.i18n import _

logger = logging.getLogger(__name__)

Kind = PosterRef.Kind
# ``storage.getStorageLeftovers``' types: a product, a product modifier (a size);
# an ingredient and a semi-finished one (step 7; the trial account is to
# confirm them, POSTER.md «Склад Poster»).
PRODUCT_TYPE, MODIFIER_TYPE = "1", "5"
INGREDIENT_TYPE, PREPACK_TYPE = "4", "2"
# A tech card's line in grams or millilitres of what is kept in kilograms or
# litres (the trial account is to confirm the units).
SMALL_UNITS = {("g", "kg"), ("ml", "l"), ("г", "кг"), ("мл", "л")}
# Kept, not changed: a writing that is not about goods or dishes.
KEEP = object()
STOCK_TIMEOUT = 30.0


@dataclass
class StockReport:
    hidden: int = 0
    returned: int = 0

    def summary(self) -> str:
        return _(
            "Склад Poster прочитан: скрыто — {hidden}, снова в продаже — {returned}.",
            hidden=self.hidden, returned=self.returned,
        )


# --- reading Poster ----------------------------------------------------------------


def _amount(value) -> Decimal | None:
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() else None


def _spot_storages(client: PosterClient, spot) -> list[str] | None:
    """The storages of the spot; None when Poster does not say (no rights
    «Доступ» for the application, no such spot)."""

    try:
        rows = client.call("access.getSpots")
    except PosterError:
        return None
    for row in rows or []:
        if isinstance(row, dict) and str(row.get("spot_id")) == str(spot):
            storages = [
                str(storage.get("storage_id")) for storage in row.get("storages") or []
                if isinstance(storage, dict) and storage.get("storage_id")
            ]
            return storages or None
    return None


def fetch_leftovers(token: str, spot) -> dict[str, Decimal]:
    """What is left of each product and product modifier, by Poster's
    ``ingredient_id``; network only."""

    return _leftovers(token, spot, (PRODUCT_TYPE, MODIFIER_TYPE))


def fetch_ingredient_leftovers(token: str, spot) -> dict[str, Decimal]:
    """What is left of each ingredient and semi-finished one (step 7)."""

    return _leftovers(token, spot, (INGREDIENT_TYPE, PREPACK_TYPE))


def needed(line: dict) -> Decimal:
    """What one portion takes of a tech card's line, in the unit its
    leftover is counted in."""

    amount = _amount(line.get("netto")) or Decimal(0)
    units = (str(line.get("unit") or "").lower(), str(line.get("stock_unit") or "").lower())
    return amount / 1000 if units in SMALL_UNITS else amount


def _leftovers(token: str, spot, kinds) -> dict[str, Decimal]:
    left: dict[str, Decimal] = defaultdict(Decimal)
    with PosterClient(token, timeout=STOCK_TIMEOUT) as client:
        storages = _spot_storages(client, spot)
        for kind in kinds:
            for storage in storages or [None]:
                params = {"type": kind, "zero_leftovers": "true"}
                field = "ingredient_left"
                if storage is not None:
                    params["storage_id"] = storage
                    field = "storage_ingredient_left"
                for row in client.call("storage.getStorageLeftovers", params=params) or []:
                    if not isinstance(row, dict):
                        continue
                    key = str(row.get("ingredient_id") or "").strip()
                    amount = _amount(row.get(field, row.get("ingredient_left")))
                    if key and amount is not None:
                        left[key] += amount
    return dict(left)


# --- writing «в наличии» -------------------------------------------------------------


class _StockWriter:
    """Under the connection's lock: the stock memory of the references and
    «в наличии» of what they link."""

    def __init__(self, partner_id) -> None:
        refs = list(PosterRef.objects.filter(
            partner_id=partner_id, kind__in=(Kind.PRODUCT, Kind.VARIANT),
            removed_in_poster=False,
        ))
        self.products = {ref.poster_id: ref for ref in refs if ref.kind == Kind.PRODUCT}
        self.sizes = [ref for ref in refs if ref.kind == Kind.VARIANT]
        # Items, then variants, each by id — as the menu sync and orders do.
        self.items = {
            item.pk: item for item in MenuItem.objects.select_for_update(no_key=True)
            .filter(partner_id=partner_id, pk__in=[ref.object_id for ref in self.products.values()])
            .order_by("pk")
        }
        self.variants = {
            variant.pk: variant for variant in MenuItemVariant.objects.select_for_update(
                no_key=True,
            ).filter(partner_id=partner_id, pk__in=[ref.object_id for ref in self.sizes])
            .order_by("pk")
        }
        self.report = StockReport()

    @staticmethod
    def _keep(ref: PosterRef, out: bool) -> None:
        if ref.out_of_stock != out:
            ref.out_of_stock = out
            ref.save(update_fields=["out_of_stock", "updated_at"])

    def _item(self, ref: PosterRef, out: bool) -> None:
        """«В наличии» changes only when the stock changed its mind."""

        before = not ref.hidden_in_poster and not ref.out_of_stock
        after = not ref.hidden_in_poster and not out
        self._keep(ref, out)
        item = self.items.get(ref.object_id)
        if item is None or before == after or item.is_available == after:
            return
        item.is_available = after
        item.save(update_fields=["is_available", "updated_at"])
        if after:
            self.report.returned += 1
        else:
            self.report.hidden += 1

    def write(self, left=KEEP, dishes=KEEP) -> StockReport:
        """``left`` — what Poster has of goods, ``dishes`` — of ingredients
        (step 7); None — that setting is off: what it hid comes back;
        ``KEEP`` — not this time."""

        def out_of(ref) -> bool:
            if left is None or not ref.stock_id:
                return False
            amount = left.get(ref.stock_id)
            # Not in the answer (zero rows included): Poster does not count it.
            return amount is not None and amount <= 0

        def short(ref) -> bool:
            if dishes is None:
                return False
            for line in ref.recipe:
                need = needed(line)
                amount = dishes.get(str(line.get("id")))
                # Not in the answer: Poster does not count it.
                if need > 0 and amount is not None and amount < need:
                    return True
            return False

        sizes_of: dict[str, list] = defaultdict(list)
        for ref in self.sizes:
            sizes_of[ref.poster_id.split(":", 1)[0]].append(ref)
            if left is KEEP:
                continue
            out = out_of(ref)
            self._keep(ref, out)
            variant = self.variants.get(ref.object_id)
            # A size's availability is Poster's: what it shows, minus the stock.
            wanted = not ref.hidden_in_poster and not out
            if variant is not None and variant.is_available != wanted:
                variant.is_available = wanted
                variant.save(update_fields=["is_available", "updated_at"])
        for poster_id, ref in self.products.items():
            sizes = [size for size in sizes_of.get(poster_id, []) if not size.hidden_in_poster]
            if ref.recipe and not ref.stock_id and not sizes:
                if dishes is not KEEP:
                    self._item(ref, short(ref))
            elif left is KEEP:
                continue
            elif sizes:
                self._item(ref, left is not None and all(size.out_of_stock for size in sizes))
            elif ref.stock_id or ref.out_of_stock:
                self._item(ref, out_of(ref))
        return self.report


def _locked(connection_id) -> PosterConnection:
    return PosterConnection.objects.select_for_update().get(pk=connection_id)


def sync_stock(*, connection_id, user=None) -> StockReport:
    """Read Poster's stock and hide or bring back what it says. Nothing
    happens while the venue's setting is off."""

    connection = PosterConnection.objects.filter(pk=connection_id).first()
    if connection is None:
        raise PosterSyncError(_("Подключение к Poster не найдено."))
    if user is not None and not may_manage_poster(user, connection.partner_id):
        raise PosterSyncError(_("Читать склад Poster может владелец заведения."))
    goods, dishes = connection.hide_out_of_stock, connection.hide_short_dishes
    if not goods and not dishes:
        return StockReport()
    _require_working(connection)
    account_number = connection.account_number

    # Network first, outside any transaction.
    try:
        token = connection.get_access_token()
        left = fetch_leftovers(token, connection.spot_id) if goods else KEEP
        short = fetch_ingredient_leftovers(token, connection.spot_id) if dishes else KEEP
    except PosterError as exc:
        message = _(
            "Poster не отдал склад: {reason}. Если пишет про права — добавьте приложению "
            "доступ к складу в кабинете разработчика Poster и подключите Poster заново.",
            reason=exc.message,
        )
        _remember_error(connection.pk, message)
        raise PosterSyncError(message) from None

    with transaction.atomic():
        connection = _locked(connection.pk)
        if connection.account_number != account_number or (
            connection.status != PosterConnection.Status.ACTIVE
        ):
            return StockReport()
        # A setting turned off meanwhile has brought back what it hid.
        report = _StockWriter(connection.partner_id).write(
            left if connection.hide_out_of_stock else KEEP,
            short if connection.hide_short_dishes else KEEP,
        )
        connection.stock_synced_at = timezone.now()
        connection.save(update_fields=["stock_synced_at", "updated_at"])
    logger.debug("Poster stock read for partner %s: %s hidden, %s back",
                 connection.partner_id, report.hidden, report.returned)
    return report


def set_stock_mode(*, connection_id, user, on: bool) -> PosterConnection:
    """«Скрывать то, чего нет на складе Poster» (owner 2026-12-10). On:
    Botera stops counting its own stock of Poster's items and the stock is
    read after the commit. Off: what the stock hid comes back."""

    from apps.integrations.poster.tasks import sync_stock_task

    with transaction.atomic():
        connection = _locked(connection_id)
        if not may_manage_poster(user, connection.partner_id):
            raise PosterConnectError(_("Склад Poster включает и выключает владелец заведения."))
        writer = _StockWriter(connection.partner_id)
        if on:
            for item in writer.items.values():
                if item.track_stock:
                    item.track_stock = False
                    item.save(update_fields=["track_stock", "updated_at"])
        else:
            writer.write(left=None)
            if not connection.hide_short_dishes:
                connection.stock_sync_due_at = None
        connection.hide_out_of_stock = on
        connection.save(update_fields=["hide_out_of_stock", "stock_sync_due_at", "updated_at"])
    if on:
        transaction.on_commit(lambda: sync_stock_task.delay(str(connection.pk)))
    return connection


def set_dish_mode(*, connection_id, user, on: bool) -> PosterConnection:
    """«Скрывать блюда, когда на складе Poster не хватает ингредиента»
    (warehouse step 7, owner 2026-12-11). On: the menu is read again with the
    dishes' tech cards and then the stock. Off: what it hid comes back."""

    from apps.integrations.poster.tasks import sync_menu_task

    with transaction.atomic():
        connection = _locked(connection_id)
        if not may_manage_poster(user, connection.partner_id):
            raise PosterConnectError(_("Склад Poster включает и выключает владелец заведения."))
        if not on:
            _StockWriter(connection.partner_id).write(dishes=None)
            if not connection.hide_out_of_stock:
                connection.stock_sync_due_at = None
        connection.hide_short_dishes = on
        connection.save(update_fields=["hide_short_dishes", "stock_sync_due_at", "updated_at"])
    if on:
        transaction.on_commit(lambda: sync_menu_task.delay(str(connection.pk)))
    return connection
