"""Stock of items and variants (catalog step 3, owner 2026-11-07).

Module ``module_stock_enabled``; an item is counted only with
``track_stock`` («Учитывать остаток»). An item with variants counts each
variant, a line without a variant counts the item. What is left lives in
the row's stock item (``StockItem``, warehouse step 1, PQ-064): a counted
row without one has none left, and the first change creates and links it.

Owner's decisions:

- an order takes its goods **at checkout** (``reserve_for_order`` from
  ``create_order``): two guests cannot buy the last one; a canceled order
  gives them back (``release_order`` from ``transition_order_status``);
- the guest sees «нет в наличии» (not orderable) and «осталось мало» (up to
  ``LOW_STOCK``), never the number (``state_of``);
- a sale at the counter (PQ-054) takes too and may go below zero
  (``reserve_for_order``, an order «На кассе»): the goods are in the buyer's
  hands, the count is what is wrong;
- a refund puts goods back only when the staff tick it
  (``return_for_refund``).

Every change is a ``StockMovement`` with what is left after it. What an
order still holds is what its movements took minus what they gave back, so a
cancel or a refund never gives back more than the order took.

Locks: last in a transaction, the menu rows — items then variants, each in
id order — then their stock items in id order, all ``FOR NO KEY UPDATE``:
new order lines and movements referencing them still pass their foreign-key
check (linking a stock item changes no key: the link is not unique).
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from core.i18n import _

LOW_STOCK = 5
ORDER_SOURCE = "order"


class StockError(Exception):
    """Not enough in stock (the message is for the guest or the staff)."""


def stock_on(partner_id) -> bool:
    from apps.partners.models import PartnerBotSettings

    return PartnerBotSettings.objects.filter(
        partner_id=partner_id, module_stock_enabled=True
    ).exists()


def counted(item, *, on: bool | None = None) -> bool:
    """Its own goods counted, or a dish marked by ``tech_cards.mark_dishes``."""

    if not item.track_stock and not getattr(item, "dish", False):
        return False
    return stock_on(item.partner_id) if on is None else on


def counted_with_dishes(item, choices, *, staff: bool = False) -> bool:
    """``counted`` for one item and its ``ItemChoices`` (the bot's screen of
    an item), its dishes marked first (``tech_cards.mark_dishes``, warehouse
    step 4)."""

    from apps.menu.tech_cards import mark_dishes

    if stock_on(item.partner_id):
        mark_dishes(item.partner_id, [item], {item.id: choices}, staff=staff)
    return counted(item)


def left(row) -> int | Decimal:
    """What is left of an item's or variant's stock item (none — nothing);
    a whole number of pieces as an int. Readers load ``stock_item``. A dish
    (``dish_left``) — how many portions its ingredients make."""

    dish = getattr(row, "dish_left", None)
    if dish is not None:
        return dish
    if row.stock_item_id is None:
        return 0
    value = Decimal(row.stock_item.quantity)
    return int(value) if value == value.to_integral_value() else value.normalize()


def level(item, variant=None, *, on: bool | None = None) -> int | Decimal | None:
    """What is in stock, or None when it is not counted."""

    if not counted(item, on=on):
        return None
    return shown_left(variant if variant is not None else item)


def shown_left(row) -> int | Decimal | None:
    """``left``, or None for a row sold without counting: a dish while the
    venue sells by cards and does not hide them (step 4)."""

    return None if getattr(row, "free", False) else left(row)


def state_of(value: int | None, low=LOW_STOCK) -> str:
    """What the guest is told: "out", "low" (up to ``low``) or nothing."""

    if value is None:
        return ""
    if value <= 0:
        return "out"
    return "low" if value <= low else ""


def low_of(row):
    """Up to what a row's stock is «осталось мало»: its stock item's own
    level (warehouse step 2, owner 2026-12-10)."""

    if getattr(row, "dish_left", None) is not None:
        return 0  # a dish is out or on sale, never «осталось мало»
    return row.stock_item.low_level if row.stock_item_id is not None else LOW_STOCK


def row_state(row) -> str:
    """What the guest is told of an item's or variant's own stock."""

    value = shown_left(row)
    return "" if value is None else state_of(value, low_of(row))


def item_state(item, variants=(), *, on: bool | None = None) -> str:
    """For a card: out when nothing is left (of any variant on sale), low
    when none of them has plenty."""

    if not counted(item, on=on):
        return ""
    if variants:
        states = {row_state(variant) for variant in variants}
        if states == {"out"}:
            return "out"
        return "" if "" in states else "low"
    return row_state(item)


def _name(item, variant) -> str:
    """In the reader's language (catalog step 4)."""

    from apps.menu.translations import translated

    name = translated(item, "name")
    return f"{name}, {translated(variant, 'name')}" if variant is not None else name


def check_room(item, variant, wanted: int) -> None:
    """``wanted`` — how many the cart would hold after the change."""

    from apps.menu.options import ItemChoices
    from apps.menu.tech_cards import mark_dishes

    if stock_on(item.partner_id):
        chosen = ItemChoices(variants=[variant] if variant is not None else [])
        mark_dishes(item.partner_id, [item], {item.id: chosen})
    value = level(item, variant)
    if value is None:
        return
    if value <= 0:
        raise StockError(_("«{name}» нет в наличии.", name=_name(item, variant)))
    if wanted > value:
        raise StockError(_("Больше «{name}» нет в наличии.", name=_name(item, variant)))


def _stock_name(item, variant) -> str:
    return f"{item.name}, {variant.name}"[:255] if variant is not None else item.name[:255]


def _link(row, item, variant):
    """A stock item for a locked menu row that has none yet."""

    from apps.menu.models import StockItem

    row.stock_item = StockItem.objects.create(
        partner_id=row.partner_id, name=_stock_name(item, variant), menu_named=True,
    )
    row.save(update_fields=["stock_item", "updated_at"])


def _lock(keys) -> dict:
    """{(item id, variant id | None): its stock item}, locked; a row without
    one gets it first."""

    return _lock_stock(_lock_rows(keys))


def _lock_rows(keys) -> dict:
    """{key: its stock item id}: the menu rows locked, a row without one
    linked to a new one; the stock items are locked after, all together
    (``_lock_stock``) — an order also takes ingredients (step 4)."""

    from apps.menu.models import MenuItem, MenuItemVariant

    item_ids = sorted({item_id for item_id, variant_id in keys if variant_id is None})
    variant_ids = sorted({variant_id for _item_id, variant_id in keys if variant_id})
    rows = {}
    for item in (
        MenuItem.objects.select_for_update(no_key=True).filter(id__in=item_ids).order_by("id")
    ):
        rows[(item.id, None)] = item
    for variant in (
        MenuItemVariant.objects.select_for_update(no_key=True)
        .filter(id__in=variant_ids)
        .order_by("id")
    ):
        rows[(variant.item_id, variant.id)] = variant
    for (_item_id, variant_id), row in rows.items():
        if row.stock_item_id is None and variant_id is None:
            _link(row, row, None)
        elif row.stock_item_id is None:
            # Rare (the first change): the variant's item is read, not locked.
            _link(row, row.item, row)
    return {key: row.stock_item_id for key, row in rows.items()}


def _lock_stock(stock_ids: dict) -> dict:
    """{key: stock item} for {key: stock item id}, locked in id order."""

    from apps.menu.models import StockItem

    locked = {
        stock.id: stock
        for stock in StockItem.objects.select_for_update(no_key=True)
        .filter(id__in=sorted(set(stock_ids.values()))).order_by("id")
    }
    return {key: locked[stock_id] for key, stock_id in stock_ids.items() if stock_id in locked}


def _record(stock, key, delta, reason: str, source: tuple[str, str], actor=None,
            unit_cost=None):
    """One change of a stock item, with the cost of a unit — the average
    now unless given (a receipt's price, a batch's cost, what an order took)
    — and the average after it (warehouse step 6)."""

    from apps.menu.models import StockMovement

    cost = Decimal(stock.cost) if unit_cost is None else Decimal(unit_cost)
    stock.quantity += Decimal(delta)
    stock.save(update_fields=["quantity", "updated_at"])
    StockMovement.objects.create(
        partner_id=stock.partner_id,
        stock_item=stock,
        item_id=key[0],
        variant_id=key[1],
        delta=delta,
        balance_after=stock.quantity,
        unit_cost=cost.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
        cost_after=stock.cost,
        reason=reason,
        source_type=source[0],
        source_id=source[1],
        actor=actor,
    )


def _sorted(keys):
    return sorted(keys, key=lambda key: (key[1] is not None, str(key[1] or key[0])))


def _menu_rows(stock_id) -> int:
    from apps.menu.models import MenuItem, MenuItemVariant

    return (MenuItem.objects.filter(stock_item_id=stock_id).count()
            + MenuItemVariant.objects.filter(stock_item_id=stock_id).count())


def ensure_stock_items(item) -> None:
    """Every row of a counted item has its stock item; one made for the row
    alone keeps the row's name (Admin turned counting on, added or renamed
    variants; warehouse steps 1–2). A stock item the row chose from the
    warehouse keeps its own. Under the same locks as an order."""

    from apps.menu.models import MenuItemVariant

    variants = list(MenuItemVariant.objects.filter(item=item))
    names = {(item.id, variant.id): _stock_name(item, variant) for variant in variants}
    names[(item.id, None)] = _stock_name(item, None)
    rows = _lock(set(names))
    for key, stock in rows.items():
        if (key in names and stock.menu_named and stock.name != names[key]
                and _menu_rows(stock.id) == 1):
            stock.name = names[key]
            stock.save(update_fields=["name", "updated_at"])


def choose_stock_item(*, item, variant=None, stock_item=None) -> None:
    """The row sells ``stock_item`` from the warehouse, one piece a piece
    (warehouse step 2, owner 2026-12-10): two rows may sell the same goods.
    None — its own again: a new one, if it sold another's. What is left of
    the one it sold before stays there; an order gives back to what it took
    from. Locks as an order: the menu row, then the stock items."""

    from django.db import transaction

    from apps.menu.models import MenuItem, MenuItemVariant, StockItem

    if stock_item is not None and (
        stock_item.partner_id != item.partner_id or stock_item.unit != StockItem.Unit.PIECE
    ):
        raise StockError(_("Позиция продаёт товар склада своего заведения в штуках."))
    with transaction.atomic():
        if variant is None:
            row = MenuItem.objects.select_for_update(no_key=True).get(id=item.id)
        else:
            row = MenuItemVariant.objects.select_for_update(no_key=True).get(id=variant.id)
        current = row.stock_item_id
        _lock_stock({key: stock_id for key, stock_id in (
            ("current", current), ("chosen", stock_item.id if stock_item else None)
        ) if stock_id})
        if stock_item is None:
            own = current is not None and StockItem.objects.filter(
                id=current, menu_named=True
            ).exists() and _menu_rows(current) == 1
            if own:
                return
            row.stock_item = StockItem.objects.create(
                partner_id=item.partner_id, name=_stock_name(item, variant), menu_named=True,
            )
        elif current == stock_item.id:
            return
        else:
            row.stock_item = stock_item
        row.save(update_fields=["stock_item", "updated_at"])


def _wanted(lines, *, cards: bool = False) -> tuple[dict, dict, dict]:
    """What counted lines take (``menu_item`` and ``variant`` loaded):
    {key: quantity} of their own goods, {(key, stock item id): amount} of
    ingredients by tech cards (``cards`` — the venue sells by them; the
    card wins over the row's own goods, an add-on's card adds, step 4) and
    {key: name}."""

    from apps.menu.tech_cards import add_on_card, card_for

    wanted, ingredients, names = {}, {}, {}
    for line in lines:
        if not line.menu_item_id:
            continue
        key = (line.menu_item_id, line.variant_id)
        cards_of_line = []
        if cards:
            card = card_for(line.menu_item, line.variant)
            if card is not None:
                cards_of_line.append(card)
            for row in line.modifiers or ():
                add_on = add_on_card(row.get("id"))
                if add_on is not None:
                    cards_of_line.append(add_on)
        by_card = bool(cards_of_line) and cards_of_line[0].modifier_id is None
        if line.menu_item.track_stock and not by_card:
            wanted[key] = wanted.get(key, 0) + line.quantity
        for card in cards_of_line:
            for part in card.lines.all():
                needed = (key, part.stock_item_id)
                ingredients[needed] = ingredients.get(needed, 0) + part.amount * line.quantity
        if key in wanted or cards_of_line:
            names[key] = _name(line.menu_item, line.variant)
    return wanted, ingredients, names


def _ingredient_name(stock) -> str:
    return stock.name


def reserve_for_order(order) -> None:
    """Take an order's goods at checkout; ``StockError`` when there is not
    enough of something (nothing is taken then). A sale at the counter
    (PQ-054) takes them as the quick sale did: below zero if need be. A
    portion made by a tech card takes its ingredients (step 4): online it is
    refused for want of one only while the venue hides such dishes."""

    from apps.menu.models import StockMovement
    from apps.menu.tech_cards import selling_by_cards

    if not stock_on(order.partner_id):
        return
    cards, hide_short = selling_by_cards(order.partner_id)
    lines = order.items.filter(kind="item").select_related("menu_item", "variant")
    wanted, ingredients, names = _wanted(lines, cards=cards)
    if not wanted and not ingredients:
        return
    stock_ids = _lock_rows(wanted)
    stock_ids.update({needed: needed[1] for needed in ingredients})
    rows = _lock_stock(stock_ids)
    source = (ORDER_SOURCE, str(order.id))
    counter = order.channel == "counter"
    if not counter:
        # Rows selling the same stock item take from it together (step 2),
        # and so do the ingredients of the portions that are checked.
        together: dict = {}
        for key, quantity in wanted.items():
            if key in rows:
                together[rows[key].id] = together.get(rows[key].id, 0) + quantity
        if hide_short:
            for needed, amount in ingredients.items():
                stock_id = rows[needed].id
                together[stock_id] = together.get(stock_id, 0) + amount
        for key in wanted:
            row = rows.get(key)
            if row is None:
                continue
            if row.quantity <= 0:
                raise StockError(
                    _("«{name}» закончился — уберите его из корзины.", name=names[key])
                )
            if row.quantity < together[row.id]:
                raise StockError(
                    _("«{name}» осталось меньше, чем в корзине — уменьшите количество.",
                      name=names[key])
                )
        if hide_short:
            for needed in sorted(ingredients, key=str):
                key, stock = needed[0], rows[needed]
                if stock.quantity < together[stock.id]:
                    raise StockError(_(
                        "«{name}» сейчас не приготовить — не хватает «{ingredient}». "
                        "Уберите его из корзины или уменьшите количество.",
                        name=names[key], ingredient=_ingredient_name(stock),
                    ))
    reason = StockMovement.Reason.QUICK_SALE if counter else StockMovement.Reason.ORDER
    actor = order.assigned_employee.user if counter else None
    for key in _sorted(wanted):
        if key in rows:
            _record(rows[key], key, -wanted[key], reason, source, actor)
    for (key, stock_id), amount in sorted(ingredients.items(), key=str):
        _record(rows[(key, stock_id)], key, -amount, reason, source, actor)


def held_by_order(order_id) -> dict:
    """{(stock item id, item id, variant id): quantity} the order still
    holds — by the stock item its movements took from, so a deleted variant's
    goods go back to its own stock item."""

    from apps.menu.models import StockMovement

    held: dict = {}
    for row in StockMovement.objects.filter(
        source_type=ORDER_SOURCE, source_id=str(order_id)
    ).values_list("stock_item_id", "item_id", "variant_id", "delta"):
        held[row[:3]] = held.get(row[:3], 0) - row[3]
    return {key: quantity for key, quantity in held.items() if quantity > 0}


def _taken_cost(key):
    """What a unit cost when the order took it: (stock item id, item id,
    variant id, order id) — None when unknown."""

    from django.db.models import DecimalField, ExpressionWrapper, F, Sum

    from apps.menu.models import StockMovement

    taken = StockMovement.objects.filter(
        source_type=ORDER_SOURCE, source_id=str(key[3]), stock_item_id=key[0],
        item_id=key[1], variant_id=key[2], delta__lt=0, unit_cost__isnull=False,
    ).aggregate(
        units=Sum("delta"),
        value=Sum(ExpressionWrapper(F("delta") * F("unit_cost"),
                                    output_field=DecimalField(max_digits=28, decimal_places=7))),
    )
    return taken["value"] / taken["units"] if taken["units"] else None


def _put_back(back: dict, reason: str, actor) -> None:
    """Put back {(stock item id, item id, variant id, order id): quantity},
    at the cost the order took it (warehouse step 6)."""

    if not back:
        return
    rows = _lock_stock({key: key[0] for key in back})
    for key in sorted(back, key=lambda key: (str(key[0]), str(key[3]))):
        if key in rows:
            _record(rows[key], key[1:3], back[key], reason, (ORDER_SOURCE, str(key[3])), actor,
                    unit_cost=_taken_cost(key))


def release_order(order, actor=None) -> None:
    """Give back what a canceled order still holds (whatever the module is
    now: it gives back what it took)."""

    from apps.menu.models import StockMovement

    held = {(*key, order.id): amount for key, amount in held_by_order(order.id).items()}
    _put_back(held, StockMovement.Reason.CANCEL, actor)


def _taken_by_order(order_id) -> dict:
    """{(stock item id, item id, variant id): quantity} the order took."""

    from apps.menu.models import StockMovement

    taken: dict = {}
    for row in StockMovement.objects.filter(
        source_type=ORDER_SOURCE, source_id=str(order_id), delta__lt=0
    ).values_list("stock_item_id", "item_id", "variant_id", "delta"):
        taken[row[:3]] = taken.get(row[:3], 0) - row[3]
    return taken


def _returnable(bill_items) -> dict:
    """{(stock item id, item id, variant id, order id): quantity} refunded
    lines can give back: their share of what the order took for their item
    — a portion's ingredients too (step 4) — and no more than it still
    holds."""

    from django.db.models import Sum

    from apps.orders.models import OrderItem

    by_order: dict = {}
    for bill_item in bill_items:
        line = bill_item.order_item
        if line is None or not line.menu_item_id:
            continue
        key = (line.menu_item_id, line.variant_id)
        wanted = by_order.setdefault(line.order_id, {})
        wanted[key] = wanted.get(key, 0) + line.quantity
    back: dict = {}
    for order_id, wanted in by_order.items():
        taken = _taken_by_order(order_id)
        for (stock_id, item_id, variant_id), held in held_by_order(order_id).items():
            key = (item_id, variant_id)
            if key not in wanted:
                continue
            ordered = OrderItem.objects.filter(
                order_id=order_id, kind="item", menu_item_id=item_id, variant_id=variant_id
            ).aggregate(total=Sum("quantity"))["total"] or 0
            share = Decimal(min(wanted[key], ordered)) / ordered if ordered else Decimal(0)
            took = Decimal(taken.get((stock_id, item_id, variant_id), 0))
            amount = min(Decimal(held), (took * share).quantize(Decimal("0.001")))
            if amount > 0:
                back[(stock_id, item_id, variant_id, order_id)] = amount
    return back


def returnable(bill_items) -> bool:
    """Whether «вернуть на склад» would put anything back (the tick is
    offered only then)."""

    return bool(_returnable(bill_items))


def return_for_refund(bill_items, actor=None) -> None:
    """Put refunded lines back in stock (the staff ticked it)."""

    from apps.menu.models import StockMovement

    _put_back(_returnable(bill_items), StockMovement.Reason.REFUND, actor)


def count_stock(*, item, variant, quantity, actor=None) -> None:
    """The owner counted what there is (Admin): the level becomes ``quantity``."""

    from apps.menu.models import StockMovement

    if not item.track_stock:
        raise StockError(_("Сначала включите у позиции «Учитывать остаток»."))
    key = (item.id, variant.id if variant is not None else None)
    row = _lock({key}).get(key)
    if row is None:
        raise StockError(_("Позиция не найдена."))
    delta = Decimal(quantity) - row.quantity
    if delta:
        _record(row, key, delta, StockMovement.Reason.COUNT, ("admin", ""), actor)


# --- for Admin: which counted items need attention (admin step 2, PQ-050) ----

OUT = "out"
LOW = "low"
BELOW_ZERO = "below_zero"


def with_stock_bounds(queryset, *, variants: bool = True):
    """Items with the most and the least left: over their variants on sale,
    else the item's own count (as the guest's card counts it). Without the
    options module there are no variants to choose (``variants=False``)."""

    from django.db.models import DecimalField, Max, Min, Q, Value
    from django.db.models.functions import Coalesce

    # A row without a stock item has none left (``left``).
    none = Value(Decimal(0), output_field=DecimalField(max_digits=14, decimal_places=3))
    own = Coalesce("stock_item__quantity", none)
    if not variants:
        return queryset.annotate(stock_most=own, stock_least=own)
    shown = Q(variants__is_available=True)
    variant_left = Coalesce("variants__stock_item__quantity", none)
    return queryset.annotate(
        stock_most=Coalesce(Max(variant_left, filter=shown), own),
        stock_least=Coalesce(Min(variant_left, filter=shown), own),
    )


def items_in_stock_state(queryset, state: str, *, variants: bool = True):
    """Counted items that are out (nothing of any variant on sale), low (none
    on sale has more than its stock item's «осталось мало», warehouse step 2)
    or below zero (a quick sale took more than was counted)."""

    from django.db.models import Exists, F, OuterRef, Q

    from apps.menu.models import MenuItemVariant

    counted = with_stock_bounds(queryset.filter(track_stock=True), variants=variants)
    if state == OUT:
        return counted.filter(stock_most__lte=0)
    if state == LOW:
        own_low = Q(stock_item__quantity__lte=F("stock_item__low_level"))
        if not variants:
            return counted.filter(own_low, stock_most__gt=0)
        on_sale = MenuItemVariant.objects.filter(item=OuterRef("pk"), is_available=True)
        plenty = on_sale.filter(stock_item__quantity__gt=F("stock_item__low_level"))
        return counted.filter(stock_most__gt=0).filter(
            (Q(Exists(on_sale)) & ~Q(Exists(plenty))) | (~Q(Exists(on_sale)) & own_low)
        )
    if state == BELOW_ZERO:
        return counted.filter(stock_least__lt=0)
    return queryset.none()
