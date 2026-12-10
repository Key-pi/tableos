"""Tech cards (warehouse step 3, PQ-064, module «Техкарты»): what a portion
is made of and what it costs.

Owner's decisions 2026-12-10: tech cards are a module of their own and work
without «Склад» (the recipe and its cost only); one amount of an ingredient
a portion; a variant's own card replaces the item's, an add-on's card is
added; the price of an ingredient is the average of receipts while «Склад»
is on, else the one written on the ingredient (``StockItem.price``).

Selling takes nothing here yet: that is step 4.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")


def tech_cards_on(partner_id) -> bool:
    from apps.partners.models import PartnerBotSettings

    return PartnerBotSettings.objects.filter(
        partner_id=partner_id, module_tech_cards_enabled=True
    ).exists()


def unit_cost(stock_item, *, stock_on: bool) -> Decimal:
    """What one unit of an ingredient costs: receipts' average with «Склад»,
    else the owner's price (none — 0)."""

    if stock_on:
        return Decimal(stock_item.cost)
    return Decimal(stock_item.price) if stock_item.price is not None else Decimal(0)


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


def card_costing(card, *, stock_on: bool) -> Costing:
    """A card's own cost against the price of what it is for."""

    if card.modifier_id:
        price = card.modifier.price
    elif card.variant_id:
        price = card.variant.price
    else:
        price = card.item.price
    return Costing(cost=card_cost(card, stock_on=stock_on), price=Decimal(price))
