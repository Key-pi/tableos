"""Tech cards (warehouse step 3, PQ-064, module «Техкарты»): what a portion
is made of and what it costs.

Owner's decisions 2026-12-10: tech cards are a module of their own and work
without «Склад» (the recipe and its cost only); one amount of an ingredient
a portion; a variant's own card replaces the item's, an add-on's card is
added; the price of an ingredient is the average of receipts while «Склад»
is on, else the one written on the ingredient (``StockItem.price``).

Step 4 (owner 2026-12-10): selling takes the ingredients whenever the
portion has a card — the card wins over the row's own goods —
(``apps/menu/stock.py:reserve_for_order``); with «Блюдо — «нет в наличии»…»
(``tech_cards_hide_short``, off by default) a dish short of an ingredient
is out for guests and online checkout (``mark_dishes``), the till may sell.

Step 5 (owner 2026-12-10): a semi-finished stock item (a sauce, dough, a
tobacco mix) has its own card for a batch with its output and is made in
advance — «Приготовление» (``apps/menu/warehouse.py:post_document``) writes
off what it is made of, below zero if need be, and puts it in stock; a dish
takes it as any ingredient. It may be made of other semi-finished ones, of
any depth, never of itself (``check_ingredient``). Without «Склад» a unit of
it costs what its batch is made of over the output; with «Склад» — the
average of what was made, as receipts do for the rest.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

from core.i18n import _

CENT = Decimal("0.01")
UNIT_PLACES = Decimal("0.0001")


class TechCardError(Exception):
    """A card cannot be so (the message is for the owner)."""


def tech_cards_on(partner_id) -> bool:
    from apps.partners.models import PartnerBotSettings

    return PartnerBotSettings.objects.filter(
        partner_id=partner_id, module_tech_cards_enabled=True
    ).exists()


def recipe_of(stock_item):
    """A semi-finished stock item's card (None — it is not one)."""

    from apps.menu.models import TechCard

    return TechCard.objects.filter(product_id=getattr(stock_item, "pk", stock_item)).first()


def unit_cost(stock_item, *, stock_on: bool, _seen: frozenset = frozenset()) -> Decimal:
    """What one unit of an ingredient costs: receipts' (and productions')
    average with «Склад»; else the owner's price (none — 0), and for a
    semi-finished one what its batch is made of over the output."""

    if stock_on:
        return Decimal(stock_item.cost)
    recipe = recipe_of(stock_item) if stock_item.pk not in _seen else None
    if recipe is not None:
        seen = _seen | {stock_item.pk}
        batch = sum(
            (line.amount * unit_cost(line.stock_item, stock_on=False, _seen=seen)
             for line in recipe.lines.select_related("stock_item")),
            Decimal(0),
        )
        return batch / recipe.output
    return Decimal(stock_item.price) if stock_item.price is not None else Decimal(0)


def _made_of(stock_item_id) -> set:
    """Every stock item a semi-finished one is made of, at any depth."""

    from apps.menu.models import TechCardLine

    found: set = set()
    waiting = [stock_item_id]
    while waiting:
        parts = TechCardLine.objects.filter(card__product_id=waiting.pop()).values_list(
            "stock_item_id", flat=True
        )
        for part in parts:
            if part not in found:
                found.add(part)
                waiting.append(part)
    return found


def check_ingredient(card, stock_item) -> None:
    """A semi-finished one is never made of itself, however deep
    (``TechCardError``); any other card takes any ingredient."""

    if card.product_id is None:
        return
    if stock_item.pk == card.product_id:
        raise TechCardError(_("Полуфабрикат «{name}» не может состоять сам из себя.",
                              name=stock_item.name))
    if card.product_id in _made_of(stock_item.pk):
        raise TechCardError(_(
            "Полуфабрикат «{name}» не может состоять сам из себя: «{part}» уже сделан из "
            "него.", name=card.product.name, part=stock_item.name,
        ))


def card_cost(card, *, stock_on: bool) -> Decimal:
    """The cost of one portion by a card (lines and their ingredients read)."""

    total = sum(
        (line.amount * unit_cost(line.stock_item, stock_on=stock_on)
         for line in card.lines.select_related("stock_item")),
        Decimal(0),
    )
    return total.quantize(CENT, rounding=ROUND_HALF_UP)


def card_for(item, variant=None):
    """The card a portion is made by: the variant's own, else the item's
    (None — no card)."""

    from apps.menu.models import TechCard

    if variant is not None:
        own = TechCard.objects.filter(variant=variant).first()
        if own is not None:
            return own
    return TechCard.objects.filter(item=item, variant__isnull=True).first()


@dataclass(frozen=True)
class Costing:
    """A price against its cost: the markup on the cost and the share of the
    cost in the price, in percent (None when there is nothing to divide by)."""

    cost: Decimal
    price: Decimal

    @property
    def markup(self) -> Decimal | None:
        if not self.cost:
            return None
        return ((self.price - self.cost) / self.cost * 100).quantize(Decimal(1))

    @property
    def cost_share(self) -> Decimal | None:
        if not self.price:
            return None
        return (self.cost / self.price * 100).quantize(Decimal(1))


def costing(item, variant=None, modifiers=(), *, stock_on: bool) -> Costing | None:
    """A portion's cost and price: by the variant's or item's card plus the
    chosen add-ons' cards (None when the item and variant have no card)."""

    from apps.menu.models import TechCard

    card = card_for(item, variant)
    if card is None:
        return None
    cost = card_cost(card, stock_on=stock_on)
    price = Decimal(variant.price if variant is not None else item.price)
    for modifier in modifiers:
        add_on = TechCard.objects.filter(modifier=modifier).first()
        if add_on is not None:
            cost += card_cost(add_on, stock_on=stock_on)
        price += Decimal(modifier.price)
    return Costing(cost=cost, price=price)


@dataclass(frozen=True)
class Batch:
    """A semi-finished one's batch: its cost, output and the cost of a unit."""

    cost: Decimal
    output: Decimal

    @property
    def unit(self) -> Decimal:
        return (self.cost / self.output).quantize(UNIT_PLACES, rounding=ROUND_HALF_UP)


def batch_costing(card, *, stock_on: bool) -> Batch:
    return Batch(cost=card_cost(card, stock_on=stock_on), output=Decimal(card.output))


def card_costing(card, *, stock_on: bool) -> Costing:
    """A card's own cost against the price of what it is for (not for a
    semi-finished one: ``batch_costing``)."""

    if card.modifier_id:
        price = card.modifier.price
    elif card.variant_id:
        price = card.variant.price
    else:
        price = card.item.price
    return Costing(cost=card_cost(card, stock_on=stock_on), price=Decimal(price))


# --- step 4: selling by the cards ---------------------------------------------


def selling_by_cards(partner_id) -> tuple[bool, bool]:
    """(sells by cards, hides a dish short of an ingredient): both need
    «Склад» and «Техкарты» on."""

    from apps.partners.models import PartnerBotSettings

    row = PartnerBotSettings.objects.filter(
        partner_id=partner_id, module_stock_enabled=True, module_tech_cards_enabled=True
    ).values_list("tech_cards_hide_short", flat=True).first()
    return row is not None, bool(row)


def portions(card) -> int | None:
    """How many portions the ingredients left make (None — a card without
    ingredients). Lines and their stock items loaded."""

    counts = [
        max((Decimal(line.stock_item.quantity) / line.amount).to_integral_value(ROUND_DOWN), 0)
        for line in card.lines.all()
    ]
    return int(min(counts)) if counts else None


def add_on_card(modifier_id):
    """An add-on's card; none for a line without an add-on id."""

    from apps.menu.models import TechCard

    if not modifier_id:
        return None
    return TechCard.objects.filter(modifier_id=modifier_id).first()


def mark_dishes(partner_id, items, choices, *, staff: bool = False) -> None:
    """While the venue sells by cards, an item or variant made by one is a
    dish (its item gets ``dish``): it is sold always (``free``) or, while
    the venue hides dishes short of an ingredient — and always for the staff
    (``staff``), who see what is left — it gets ``dish_left``, how many
    portions there are (``apps/menu/stock.py:left`` reads it). A variant of
    a dish without a card of its own or of the item is ``free`` unless the
    item counts its goods. ``choices`` — {item id: ItemChoices}."""

    from django.db.models import Prefetch

    from apps.menu.models import TechCard, TechCardLine

    items = list(items)
    if not items:
        return
    sells, hide_short = selling_by_cards(partner_id)
    if not sells:
        return
    counting = staff or hide_short
    cards = TechCard.objects.filter(item_id__in=[item.id for item in items]).prefetch_related(
        Prefetch("lines", queryset=TechCardLine.objects.select_related("stock_item"))
    )
    of_item, of_variant = {}, {}
    for card in cards:
        if card.variant_id:
            of_variant[card.variant_id] = card
        else:
            of_item[card.item_id] = card

    def mark(row, card) -> None:
        count = portions(card) if counting else None
        if count is None:
            row.free = True
        else:
            row.dish_left = count

    for item in items:
        own = of_item.get(item.id)
        entry = choices.get(item.id)
        variants = entry.variants if entry is not None else ()
        made = [(variant, of_variant.get(variant.id) or own) for variant in variants]
        if own is None and not any(card for _variant, card in made):
            continue
        item.dish = True
        if own is not None:
            mark(item, own)
        elif not item.track_stock:
            item.free = True
        for variant, card in made:
            if card is not None:
                mark(variant, card)
            elif not item.track_stock:
                variant.free = True
