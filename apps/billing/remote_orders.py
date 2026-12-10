"""Remote orders: quote, place, take the payment (transfer or on receipt).

One flow for every channel where the guest is not at a table (ADR-0009):
pickup, delivery and shipping by post. The channel only changes its own
details (pickup: when; delivery: when, where and the delivery fee; shipping:
carrier, destination, postage and the ТТН) — the order, bill and payment are
the same models for every channel.

Shipping (PQ-034, docs/architecture/SHIPPING.md): the owner turns on the
carriers, the postage options (by the carrier's tariff, paid by the recipient
at the post office, or a fixed price in the order) and the payment options
(transfer in advance, cash on delivery); the guest picks among them. There is
no carrier API: staff send the parcel and enter the ТТН, the guest gets it
with a tracking link. Orders are accepted at any time (no opening hours).

Delivery (PQ-032, docs/architecture/DELIVERY.md): the guest gives an address
as text (a Telegram location is optional), the last one is remembered; the
fee is the venue's fixed price, free from a set order sum, with an optional
minimum order; the fee is an ordinary order line «Доставка». By zones
(PQ-063, step 2, ``delivery_price``): the guest's point is required, and the
fee, free-from sum, minimum and the earliest time are those of their zone;
past the last zone there is no delivery.

Owner decisions (2026-10-23, docs/architecture/PICKUP.md):

- payment options are the module's settings (PQ-033): in advance by bank
  transfer to the venue's requisites
  (``PartnerBotSettings.transfer_payment_details``) and/or on receipt (cash
  or card at the venue, to the courier); with both on, the guest chooses; the
  guest may spend bonuses either way;
- time: as soon as possible, or a chosen day and time within the module's
  hours (``Order.requested_for``; PQ-063, ``apps/billing/order_time.py``);
- the guest's phone is required (shared once through Telegram);
- orders are accepted only within the venue's opening hours — while closed,
  for a time after opening if the module allows it (PQ-063).

A venue on Poster (PQ-058, step 7; owner 2026-11-20): pickup and
delivery go to the register, so they are paid without bonuses
(``register_takes``); shipping keeps its options. What the menu sells there —
``apps/menu/catalog.py:not_sold_in``. Paid in advance (v2, owner 2026-11-24,
PQ-061): the order goes to the register with the payment, and the cashier's
«Прийняти» confirms the transfer (``confirm_transfer_by_register``); while
the register holds the order, staff do not confirm or reject it and the
timer does not cancel it.

An order is placed when the guest says they have paid, or, paying on
receipt, when they confirm the order. It gets a personal bill at once;
bonuses, if chosen, are applied to that bill. A transfer is then confirmed
by staff (recorded as a ``transfer`` payment, the order is accepted) or
rejected (order cancelled, bill voided, bonuses returned). An order paid on
receipt is accepted as usual; staff record the cash or card payment when the
guest gets the order, or cancel it if the guest refuses.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from apps.billing.delivery_zones import find_zone, zones_of
from apps.billing.models import Bill, BillAdjustment, BillOrder, Payment, Refund, RefundLine
from apps.billing.order_time import ASAP, TimeOptions, slot_moment, time_options
from apps.billing.services import (
    BillingServiceError,
    _void_locked_bill,
    create_bill_from_orders,
    issue_bill,
    pay_bill_with_bonuses,
    recalculate_bill_totals,
    record_payment,
    refund_bill_lines,
)
from apps.billing.signals import announce_remote_order
from apps.bonuses.services import get_redeemable_bonus_amount
from apps.integrations.poster.selectors import (
    client_discount,
    goes_to_register,
    register_holds,
    register_takes,
)
from apps.menu.catalog import first_not_on_sale, not_sold_in
from apps.menu.translations import line_names_in
from apps.orders.models import Cart, Order, OrderItem
from apps.orders.services import (
    CHANNEL_OFF_MESSAGES,
    REGISTER_HOLDS_MESSAGE,
    cart_line_payload,
    complete_order_from_register,
    create_order,
    notify_staff_about_new_order,
    requested_time_label,
    stale_choice_message,
    transition_order_status,
)
from apps.partners.models import DeliveryZone, Partner, PartnerBotSettings
from apps.partners.networks import acts_for_partner
from apps.partners.opening_hours import describe_opening_hours
from apps.users.models import GuestProfile, User
from core.i18n import N_, _

# Remote channels and the PartnerBotSettings flag that turns each one on.
REMOTE_CHANNELS = {
    Order.Channel.PICKUP: "module_pickup_enabled",
    Order.Channel.DELIVERY: "module_delivery_enabled",
    Order.Channel.SHIPPING: "module_shipping_enabled",
}
CHANNEL_TITLES = {
    Order.Channel.PICKUP: N_("самовывоз"),
    Order.Channel.DELIVERY: N_("доставка"),
    Order.Channel.SHIPPING: N_("отправка почтой"),
}
# Channels with a time slot and opening hours; shipping has neither.
TIMED_CHANNELS = frozenset({Order.Channel.PICKUP, Order.Channel.DELIVERY})

MAX_ADDRESS_LENGTH = 500

PREPAID = Order.PaymentTiming.PREPAID
ON_RECEIPT = Order.PaymentTiming.ON_RECEIPT
# The settings that turn each payment option on, per module (PQ-033).
PAYMENT_OPTION_FIELDS = {
    Order.Channel.PICKUP: {PREPAID: "pickup_pay_transfer", ON_RECEIPT: "pickup_pay_on_receipt"},
    Order.Channel.DELIVERY: {
        PREPAID: "delivery_pay_transfer",
        ON_RECEIPT: "delivery_pay_on_receipt",
    },
    Order.Channel.SHIPPING: {
        PREPAID: "shipping_pay_transfer",
        ON_RECEIPT: "shipping_pay_on_receipt",
    },
}
# How staff take the money on receipt: cash or card at the venue or to the
# courier; by post the carrier passes on the cash on delivery.
ON_RECEIPT_METHODS = {
    Order.Channel.PICKUP: frozenset({Payment.Method.CASH, Payment.Method.TERMINAL}),
    Order.Channel.DELIVERY: frozenset({Payment.Method.CASH, Payment.Method.TERMINAL}),
    Order.Channel.SHIPPING: frozenset({Payment.Method.COD}),
}

# Shipping (PQ-034): the settings that turn each carrier and postage option on.
CARRIER_FIELDS = {
    Order.Carrier.NOVA_POSHTA: "shipping_nova_poshta",
    Order.Carrier.UKRPOSHTA: "shipping_ukrposhta",
    Order.Carrier.MEEST: "shipping_meest",
}
SHIPPING_COST_FIELDS = {
    Order.ShippingCost.CARRIER: "shipping_cost_carrier",
    Order.ShippingCost.FIXED: "shipping_cost_fixed",
}
MAX_DESTINATION_LENGTH = 500
# A ТТН / tracking number: letters and digits (spaces are dropped).
TRACKING_NUMBER_RE = re.compile(r"^[A-Z0-9]{5,40}$")
# Public tracking pages that take the number in the URL. Meest has no such
# link we rely on: the guest gets the number only.
TRACKING_URLS = {
    Order.Carrier.NOVA_POSHTA: "https://novaposhta.ua/tracking/?cargo_number={number}",
    Order.Carrier.UKRPOSHTA: "https://track.ukrposhta.ua/tracking_UA.html?barcode={number}",
}

# Staff roles that may confirm or reject a guest's transfer.
PAYMENT_CHECK_ROLES = frozenset({User.Role.OWNER, User.Role.MANAGER, User.Role.CASHIER})


class RemoteOrderError(BillingServiceError):
    """A checkout step cannot be completed; the message is shown to the user."""


class StaleQuoteError(RemoteOrderError):
    """The cart or the amount changed since the guest saw the summary."""


@dataclass(frozen=True)
class RemoteQuote:
    total: Decimal  # what the order costs, the delivery fee included
    bonus_available: Decimal
    bonus_to_spend: Decimal
    to_pay: Decimal
    payment_details: str
    # «Как можно скорее» and the times by day (PQ-063); none for shipping.
    time: TimeOptions
    items_total: Decimal = Decimal("0.00")
    delivery_fee: Decimal = Decimal("0.00")
    delivery_address: str = ""
    has_delivery_location: bool = False
    payment_modes: tuple[str, ...] = (PREPAID,)
    shipping_carrier: str = ""
    shipping_destination: str = ""
    shipping_cost: str = ""
    shipping_cost_options: tuple[str, ...] = ()
    # The register's client discount (Poster, PQ-061, owner 2026-12-08): in
    # ``total`` already; unchecked — Poster did not answer and nothing is
    # known for a day, the guest is told.
    client_discount: Decimal = Decimal("0.00")
    client_discount_percent: Decimal = Decimal("0.00")
    client_discount_unchecked: bool = False
    # By zones (PQ-063, step 2): the guest's zone, or why there is no price.
    delivery_zone: DeliveryZone | None = None
    delivery_problem: str = ""


def _money(value) -> Decimal:
    return Decimal(value).quantize(Decimal("0.01"))


@dataclass(frozen=True)
class RegisterDiscount:
    """The guest's discount at the venue's register, per line as given."""

    percent: Decimal = Decimal("0.00")
    amount: Decimal = Decimal("0.00")
    lines: tuple[Decimal, ...] = ()
    unchecked: bool = False
    client_id: int | None = None


def _register_discount(partner_id, channel: str, guest: GuestProfile, lines,
                       now: datetime | None = None) -> RegisterDiscount:
    """What the register will take off these lines (cart or order lines,
    without the delivery fee) for this guest: as the register counts it
    (discount check 2026-12-08) — each line to the kopeck, half up; «без
    скидки» items and delivery untouched. A line's discount divides by its
    count: paid in advance the line goes to the register at one price, and
    Poster takes a product once in an order (2026-12-09); the kopecks that
    do not divide stay with the price (on receipt the register may then take
    them off — a «Разница с чеком кассы» of a few kopecks). What the guest's
    card gives — ``selectors.py:client_discount`` (Poster asked before,
    ``loyalty.py``)."""

    lines = list(lines)
    known = client_discount(partner_id=partner_id, channel=channel, guest=guest, lines=lines,
                            now=now)
    if known is None:
        return RegisterDiscount()
    if not known.checked:
        return RegisterDiscount(unchecked=True)
    if known.percent <= 0:
        return RegisterDiscount()
    per_line = tuple(
        Decimal("0.00") if line.menu_item_id in known.no_discount
        else _line_discount(Decimal(line.unit_price), line.quantity, known.percent)
        for line in lines
    )
    return RegisterDiscount(percent=known.percent, amount=_money(sum(per_line, Decimal("0"))),
                            lines=per_line, client_id=known.client_id)


def _line_discount(unit_price: Decimal, quantity: int, percent: Decimal) -> Decimal:
    register = (unit_price * quantity * percent / 100).quantize(Decimal("0.01"),
                                                               rounding=ROUND_HALF_UP)
    kopecks = int(register * 100)
    return Decimal(kopecks - kopecks % quantity) / 100 if quantity > 0 else register


def _check_channel(channel: str) -> None:
    if channel not in REMOTE_CHANNELS:
        raise RemoteOrderError(_("Этот способ заказа пока недоступен."))


def _settings(partner_id, channel: str) -> PartnerBotSettings:
    _check_channel(channel)
    settings = (
        PartnerBotSettings.objects.select_related("partner").filter(partner_id=partner_id).first()
    )
    if settings is None or not (
        getattr(settings, REMOTE_CHANNELS[channel])
        and settings.module_orders_enabled
        and settings.module_menu_enabled
    ):
        raise RemoteOrderError(_(CHANNEL_OFF_MESSAGES[channel]))
    if not payment_modes_for(settings, channel):
        if getattr(settings, PAYMENT_OPTION_FIELDS[channel][PREPAID]):
            raise RemoteOrderError(_("Заведение ещё не указало реквизиты для оплаты переводом."))
        raise RemoteOrderError(_("Заведение ещё не настроило оплату заказов."))
    return settings


def payment_modes_for(settings: PartnerBotSettings, channel: str) -> tuple[str, ...]:
    """Payment options the module offers, transfer first.

    Transfer counts only with the venue's requisites filled in; where the
    register takes the order it goes there paid (Poster v2, PQ-061).
    """

    fields = PAYMENT_OPTION_FIELDS[channel]
    modes = []
    if getattr(settings, fields[PREPAID]) and settings.transfer_payment_details.strip():
        modes.append(PREPAID)
    if getattr(settings, fields[ON_RECEIPT]):
        modes.append(ON_RECEIPT)
    return tuple(modes)


def way_payable(settings: PartnerBotSettings, channel: str) -> bool:
    """Whether a remote way the venue turned on has a payment left for the
    guest, so it may be offered (rehearsal 2026-11-24): the transfer alone
    needs the requisites. Without a query."""

    if not getattr(settings, REMOTE_CHANNELS[channel]):
        return True
    if getattr(settings, PAYMENT_OPTION_FIELDS[channel][ON_RECEIPT]):
        return True
    return bool(payment_modes_for(settings, channel))


def _guest(partner_id, telegram_id: int, *, lock: bool = False) -> GuestProfile:
    queryset = GuestProfile.objects.select_related("telegram_account")
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    guest = queryset.filter(
        partner_id=partner_id,
        telegram_account__telegram_id=telegram_id,
    ).first()
    if guest is None:
        raise RemoteOrderError(_("Сначала нажмите /start, чтобы бот вас узнал."))
    return guest


def _active_cart(partner_id, guest: GuestProfile, channel: str, *, lock: bool = False) -> Cart:
    queryset = Cart.objects.prefetch_related(
        "items__menu_item__partner", "items__menu_item__category__parent", "items__variant"
    )
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    cart = (
        queryset.filter(partner_id=partner_id, guest=guest, status=Cart.Status.ACTIVE)
        .order_by("-updated_at")
        .first()
    )
    if cart is None or not cart.items.all():
        raise RemoteOrderError(_("Корзина пуста. Добавьте позиции из меню."))
    if cart.channel != channel:
        raise RemoteOrderError(
            _(
                "Корзина собрана для другого способа заказа. Нажмите «{channel}».",
                channel=_(CHANNEL_TITLES[channel]),
            )
        )
    lines = list(cart.items.all())
    off = not_sold_in((item.menu_item for item in lines), channel)
    not_sold = [
        name  # in the guest's language (catalog step 4)
        for item, name in zip(lines, line_names_in(lines), strict=True)
        if not item.menu_item.is_available or item.menu_item_id in off
    ]
    if not_sold:
        raise RemoteOrderError(_(
            "Недоступно ({channel}): {not_sold}.",
            channel=_(CHANNEL_TITLES[channel]),
            not_sold=', '.join(not_sold),
        ))
    # A category's schedule: a cart from the morning is not ordered at noon.
    closed = first_not_on_sale(item.menu_item for item in cart.items.all())
    if closed:
        raise RemoteOrderError(closed)
    # A variant or an add-on taken off sale since (catalog step 2).
    stale = stale_choice_message(cart.items.all(), channel=channel)
    if stale:
        raise RemoteOrderError(stale)
    return cart


@dataclass(frozen=True)
class DeliveryPrice:
    """What delivery costs this guest: the module's price, or their zone's."""

    fee: Decimal
    free_from: Decimal | None
    min_order: Decimal
    zone: DeliveryZone | None = None
    distance_km: float | None = None
    # Why there is no price: the guest's point is missing, it is past the
    # last zone, or zones are not set up. No order then.
    problem: str = ""


def delivery_price(settings: PartnerBotSettings, guest: GuestProfile | None) -> DeliveryPrice:
    if not settings.delivery_zones_enabled:
        return DeliveryPrice(
            fee=_money(settings.delivery_fee or 0),
            free_from=(_money(settings.delivery_free_from)
                       if settings.delivery_free_from is not None else None),
            min_order=_money(settings.delivery_min_order or 0),
        )
    none = {"fee": Decimal("0.00"), "free_from": None, "min_order": Decimal("0.00")}
    if guest is None or guest.delivery_latitude is None or guest.delivery_longitude is None:
        return DeliveryPrice(**none, problem=_(
            "Отметьте точку доставки на карте — цена доставки зависит от зоны.",
        ))
    match = find_zone(settings, guest.delivery_latitude, guest.delivery_longitude)
    if match.zone is None:
        zones = zones_of(settings)
        if match.distance_km is None or not zones:
            problem = _("Доставка по зонам ещё не настроена — выберите другой способ.")
        else:
            problem = _(
                "Сюда не доставляем: точка дальше {radius} км от заведения.",
                radius=zones[-1].radius_km,
            )
        return DeliveryPrice(**none, distance_km=match.distance_km, problem=problem)
    zone = match.zone
    return DeliveryPrice(
        fee=_money(zone.fee or 0),
        free_from=_money(zone.free_from) if zone.free_from is not None else None,
        min_order=_money(zone.min_order or 0),
        zone=zone,
        distance_km=match.distance_km,
    )


def delivery_fee_for(
    settings: PartnerBotSettings, items_total: Decimal, price: DeliveryPrice | None = None
) -> Decimal:
    """The delivery fee for an order of ``items_total``: the module's, or
    the zone's in ``price``."""

    price = price or delivery_price(settings, None)
    if price.free_from is not None and _money(items_total) >= price.free_from:
        return Decimal("0.00")
    return price.fee


def shipping_fee_for(settings: PartnerBotSettings, items_total: Decimal, cost: str) -> Decimal:
    """Postage in the order: none when the recipient pays the carrier."""

    if cost != Order.ShippingCost.FIXED:
        return Decimal("0.00")
    free_from = settings.shipping_free_from
    if free_from is not None and _money(items_total) >= _money(free_from):
        return Decimal("0.00")
    return _money(settings.shipping_fee or 0)


def _channel_fee(
    settings: PartnerBotSettings,
    channel: str,
    items_total: Decimal,
    shipping_cost: str = "",
    price: DeliveryPrice | None = None,
) -> Decimal:
    if channel == Order.Channel.DELIVERY:
        price = price or delivery_price(settings, None)
        minimum, word = price.min_order, _("доставку")
    elif channel == Order.Channel.SHIPPING:
        minimum, word = _money(settings.shipping_min_order or 0), _("отправку")
    else:
        return Decimal("0.00")
    if _money(items_total) < minimum:
        raise RemoteOrderError(
            _(
                "Минимальная сумма заказа на {word} — {minimum} грн. Сейчас в корзине "
                "{items_total} грн.",
                word=word,
                minimum=minimum,
                items_total=_money(items_total),
            )
        )
    if channel == Order.Channel.SHIPPING:
        return shipping_fee_for(settings, items_total, shipping_cost)
    return delivery_fee_for(settings, items_total, price)


def carriers_for(settings: PartnerBotSettings) -> tuple[str, ...]:
    return tuple(carrier for carrier, field in CARRIER_FIELDS.items() if getattr(settings, field))


def shipping_cost_options_for(settings: PartnerBotSettings) -> tuple[str, ...]:
    return tuple(
        cost for cost, field in SHIPPING_COST_FIELDS.items() if getattr(settings, field)
    )


def carrier_title(carrier: str) -> str:
    return str(Order.Carrier(carrier).label) if carrier in Order.Carrier.values else ""


@dataclass(frozen=True)
class ShippingTerms:
    carriers: tuple[str, ...]
    cost_options: tuple[str, ...]
    fee: Decimal
    free_from: Decimal | None
    min_order: Decimal

    def fixed_label(self) -> str:
        """«70 грн, бесплатно от 1000 грн» — the fixed postage option."""

        if self.fee <= 0:
            return _("бесплатно")
        if self.free_from is not None:
            return _(
                "{fee} грн, бесплатно от {free_from} грн",
                fee=self.fee,
                free_from=self.free_from,
            )
        return _("{fee} грн", fee=self.fee)

    def describe(self) -> str:
        """«Отправляем: Нова Пошта, Укрпошта. Пересылка: …»"""

        carriers = ", ".join(carrier_title(carrier) for carrier in self.carriers)
        options = []
        if Order.ShippingCost.CARRIER in self.cost_options:
            options.append(_("по тарифу перевозчика, оплата на почте"))
        if Order.ShippingCost.FIXED in self.cost_options:
            options.append(_("в заказе — {fixed}", fixed=self.fixed_label()))
        text = _(
            "Отправляем: {carriers}. Пересылка: {options}.",
            carriers=carriers,
            options=_(' или ').join(options),
        )
        if self.min_order > 0:
            text += _(" Минимальный заказ {min_order} грн.", min_order=self.min_order)
        return text


def get_shipping_terms(partner_id) -> ShippingTerms:
    settings = _settings(partner_id, Order.Channel.SHIPPING)
    return ShippingTerms(
        carriers=carriers_for(settings),
        cost_options=shipping_cost_options_for(settings),
        fee=_money(settings.shipping_fee or 0),
        free_from=(
            _money(settings.shipping_free_from)
            if settings.shipping_free_from is not None
            else None
        ),
        min_order=_money(settings.shipping_min_order or 0),
    )


def tracking_link(carrier: str, number: str) -> str:
    template = TRACKING_URLS.get(carrier)
    return template.format(number=number) if template else ""


@dataclass(frozen=True)
class DeliveryTerms:
    fee: Decimal
    free_from: Decimal | None
    min_order: Decimal
    # By zones (PQ-063): all the rings, and the guest's own if their point is in one.
    by_zones: bool = False
    zones: tuple[DeliveryZone, ...] = ()
    zone: DeliveryZone | None = None
    problem: str = ""

    def describe(self) -> str:
        """«Доставка 60 грн, бесплатно от 1000 грн. Минимальный заказ 150 грн.»"""

        if self.by_zones and self.zone is None:
            return self._describe_zones()
        text = self._describe_price()
        if self.zone is not None:
            text = _(
                "Ваша зона — до {radius} км. {price} Доставка — около {minutes} минут.",
                radius=self.zone.radius_km, price=text, minutes=self.zone.delivery_minutes,
            )
        return text

    def _describe_zones(self) -> str:
        if not self.zones:
            return _("Доставка по зонам ещё не настроена — выберите другой способ.")
        lines = [_("Доставка по зонам от заведения:")]
        for zone in self.zones:
            line = _("до {radius} км — {fee} грн", radius=zone.radius_km, fee=_money(zone.fee))
            if zone.free_from is not None:
                line += _(", бесплатно от {free_from} грн", free_from=_money(zone.free_from))
            if zone.min_order:
                line += _(", минимальный заказ {min_order} грн",
                          min_order=_money(zone.min_order))
            lines.append(line + _(", около {minutes} минут", minutes=zone.delivery_minutes))
        lines.append(self.problem or _("Цена — по точке доставки, которую вы отметите."))
        return "\n".join(lines)

    def _describe_price(self) -> str:
        if self.fee <= 0:
            text = _("Доставка бесплатная.")
        elif self.free_from is not None:
            text = _(
                "Доставка {fee} грн, бесплатно от {free_from} грн.",
                fee=self.fee,
                free_from=self.free_from,
            )
        else:
            text = _("Доставка {fee} грн.", fee=self.fee)
        if self.min_order > 0:
            text += _(" Минимальный заказ {min_order} грн.", min_order=self.min_order)
        return text


def get_delivery_terms(partner_id, telegram_id: int | None = None) -> DeliveryTerms:
    """The module's price, or by zones — the guest's zone if their point is
    in one, otherwise every ring."""

    settings = _settings(partner_id, Order.Channel.DELIVERY)
    if not settings.delivery_zones_enabled:
        price = delivery_price(settings, None)
        return DeliveryTerms(fee=price.fee, free_from=price.free_from, min_order=price.min_order)
    guest = None
    if telegram_id is not None:
        guest = GuestProfile.objects.filter(
            partner_id=partner_id, telegram_account__telegram_id=telegram_id
        ).first()
    price = delivery_price(settings, guest)
    problem = price.problem if guest is not None and guest.delivery_latitude is not None else ""
    return DeliveryTerms(
        fee=price.fee, free_from=price.free_from, min_order=price.min_order,
        by_zones=True, zones=tuple(zones_of(settings)), zone=price.zone, problem=problem,
    )


CLOSED_MESSAGES = {
    # The way that is closed now, not the whole venue: other ways may be open.
    Order.Channel.PICKUP: (
        N_("Самовывоз сейчас закрыт. Часы самовывоза: {hours}."),
        N_("Самовывоз сейчас закрыт."),
    ),
    Order.Channel.DELIVERY: (
        N_("Доставка сейчас не работает. Часы доставки: {hours}."),
        N_("Доставка сейчас не работает."),
    ),
}


def closed_message(partner: Partner, channel: str = "") -> str:
    hours = describe_opening_hours(partner, scope=channel)
    with_hours, without_hours = CLOSED_MESSAGES.get(
        channel,
        (
            N_("Сейчас заказы не принимаем. Часы работы: {hours}."),
            N_("Сейчас заказы не принимаем."),
        ),
    )
    if hours:
        return _(with_hours, hours=hours)
    return _(without_hours)


def available_slots(
    partner: Partner, now: datetime | None = None, *, channel: str = "", lead: int | None = None
) -> tuple[str, ...]:
    """The times the guest may pick now (``order_time.py``): ``now`` while
    open, then the codes of the chosen times; none — no orders now."""

    return time_options(partner, channel, now, lead=lead).codes(partner)


def _zone_lead(settings: PartnerBotSettings, channel: str, guest: GuestProfile | None):
    """By zones the zone's delivery time is the first one to pick (PQ-063)."""

    if channel != Order.Channel.DELIVERY or not settings.delivery_zones_enabled:
        return None
    zone = delivery_price(settings, guest).zone
    return zone.delivery_minutes if zone is not None else None


def _guest_lead(partner: Partner, telegram_id: int, channel: str) -> int | None:
    settings = PartnerBotSettings.objects.filter(partner=partner).first()
    if settings is None:
        return None
    guest = GuestProfile.objects.filter(
        partner=partner, telegram_account__telegram_id=telegram_id
    ).first()
    return _zone_lead(settings, channel, guest)


def guest_time_options(
    partner: Partner, telegram_id: int, channel: str, now: datetime | None = None
) -> TimeOptions:
    """What this guest may pick: by zones, not sooner than their zone's time."""

    return time_options(partner, channel, now, lead=_guest_lead(partner, telegram_id, channel))


def check_guest_time_slot(
    partner: Partner, telegram_id: int, channel: str, slot: str, now: datetime | None = None
) -> None:
    check_time_slot(partner, channel, slot, now, lead=_guest_lead(partner, telegram_id, channel))


def check_time_slot(
    partner: Partner, channel: str, slot: str, now: datetime | None = None, *,
    lead: int | None = None,
) -> None:
    """The guest may still pick this time (``now`` or a time's code); the
    bot asks right after the pick, the order — again when placed."""

    if slot != ASAP and slot_moment(partner, slot) is None:
        raise RemoteOrderError(_("Выберите время ещё раз."))
    slots = available_slots(partner, now, channel=channel, lead=lead)
    if slot not in slots:
        if not slots or slot == ASAP:
            raise RemoteOrderError(closed_message(partner, channel))
        raise RemoteOrderError(_("Это время уже недоступно — выберите другое."))


def get_remote_quote(
    *,
    partner_id,
    telegram_id: int,
    use_bonuses: bool,
    channel: str = Order.Channel.PICKUP,
    shipping_cost: str = "",
) -> RemoteQuote:
    settings = _settings(partner_id, channel)
    guest = _guest(partner_id, telegram_id)
    cart = _active_cart(partner_id, guest, channel)
    items_total = _money(cart.total_amount)
    is_shipping = channel == Order.Channel.SHIPPING
    cost_options = shipping_cost_options_for(settings) if is_shipping else ()
    if is_shipping and shipping_cost not in cost_options:
        shipping_cost = cost_options[0] if cost_options else ""
    price = delivery_price(settings, guest) if channel == Order.Channel.DELIVERY else None
    if price is not None and price.problem:
        # Shown to the guest instead of a fee; the order is refused.
        fee = Decimal("0.00")
    else:
        fee = _channel_fee(settings, channel, items_total, shipping_cost, price)
    discount = _register_discount(partner_id, channel, guest, cart.items.all(), timezone.now())
    total = _money(items_total + fee - discount.amount)
    bonus_available = (
        Decimal("0.00") if register_takes(partner_id, channel)
        else get_redeemable_bonus_amount(partner_id=partner_id, guest=guest, purchase_total=total)
    )
    bonus_to_spend = bonus_available if use_bonuses else Decimal("0.00")
    return RemoteQuote(
        total=total,
        bonus_available=bonus_available,
        bonus_to_spend=bonus_to_spend,
        to_pay=_money(total - bonus_to_spend),
        payment_details=settings.transfer_payment_details.strip(),
        time=(time_options(settings.partner, channel,
                           lead=_zone_lead(settings, channel, guest))
              if channel in TIMED_CHANNELS else TimeOptions(asap=False)),
        items_total=items_total,
        delivery_fee=fee,
        delivery_address=guest.delivery_address if channel == Order.Channel.DELIVERY else "",
        has_delivery_location=(
            channel == Order.Channel.DELIVERY and guest.delivery_latitude is not None
        ),
        payment_modes=payment_modes_for(settings, channel),
        shipping_carrier=guest.shipping_carrier if is_shipping else "",
        shipping_destination=guest.shipping_destination if is_shipping else "",
        shipping_cost=shipping_cost,
        shipping_cost_options=cost_options,
        client_discount=discount.amount,
        client_discount_percent=discount.percent,
        client_discount_unchecked=discount.unchecked,
        delivery_zone=price.zone if price is not None else None,
        delivery_problem=price.problem if price is not None else "",
    )


@transaction.atomic
def save_guest_phone(*, partner_id, telegram_id: int, phone: str) -> GuestProfile:
    phone = (phone or "").strip()
    if not phone:
        raise RemoteOrderError(_("Номер телефона пустой."))
    guest = _guest(partner_id, telegram_id, lock=True)
    guest.phone = phone[:32]
    guest.save(update_fields=["phone", "updated_at"])
    return guest


@transaction.atomic
def save_guest_delivery_address(*, partner_id, telegram_id: int, address: str) -> GuestProfile:
    """Remember the guest's delivery address; a new text drops an old map point."""

    address = " ".join((address or "").split())
    if not address:
        raise RemoteOrderError(_("Напишите адрес: улица, дом, квартира."))
    if len(address) > MAX_ADDRESS_LENGTH:
        raise RemoteOrderError(_("Адрес слишком длинный — сократите, пожалуйста."))
    guest = _guest(partner_id, telegram_id, lock=True)
    if guest.delivery_address != address:
        guest.delivery_latitude = None
        guest.delivery_longitude = None
    guest.delivery_address = address
    guest.save(
        update_fields=[
            "delivery_address",
            "delivery_latitude",
            "delivery_longitude",
            "updated_at",
        ]
    )
    return guest


@transaction.atomic
def save_guest_delivery_location(
    *, partner_id, telegram_id: int, latitude, longitude
) -> GuestProfile:
    """Attach a Telegram location to the guest's delivery address."""

    try:
        lat = Decimal(str(latitude)).quantize(Decimal("0.000001"))
        lon = Decimal(str(longitude)).quantize(Decimal("0.000001"))
    except ArithmeticError as exc:
        raise RemoteOrderError(_("Не удалось прочитать геолокацию.")) from exc
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise RemoteOrderError(_("Не удалось прочитать геолокацию."))
    guest = _guest(partner_id, telegram_id, lock=True)
    guest.delivery_latitude = lat
    guest.delivery_longitude = lon
    guest.save(update_fields=["delivery_latitude", "delivery_longitude", "updated_at"])
    return guest


@transaction.atomic
def save_guest_shipping_carrier(*, partner_id, telegram_id: int, carrier: str) -> GuestProfile:
    settings = _settings(partner_id, Order.Channel.SHIPPING)
    if carrier not in carriers_for(settings):
        raise RemoteOrderError(_("Эта служба доставки сейчас недоступна — выберите другую."))
    guest = _guest(partner_id, telegram_id, lock=True)
    guest.shipping_carrier = carrier
    guest.save(update_fields=["shipping_carrier", "updated_at"])
    return guest


@transaction.atomic
def save_guest_shipping_destination(*, partner_id, telegram_id: int, text: str) -> GuestProfile:
    """Remember who receives the parcel and where: name, city, branch."""

    text = " ".join((text or "").split())
    if not text:
        raise RemoteOrderError(_("Напишите получателя, город и номер отделения или почтомата."))
    if len(text) > MAX_DESTINATION_LENGTH:
        raise RemoteOrderError(_("Слишком длинно — сократите, пожалуйста."))
    guest = _guest(partner_id, telegram_id, lock=True)
    guest.shipping_destination = text
    guest.save(update_fields=["shipping_destination", "updated_at"])
    return guest


def map_link(latitude, longitude) -> str:
    return f"https://maps.google.com/?q={latitude},{longitude}"


@transaction.atomic
def place_remote_order(
    *,
    partner_id,
    telegram_id: int,
    slot: str,
    use_bonuses: bool,
    expected_total: Decimal | str,
    expected_to_pay: Decimal | str,
    channel: str = Order.Channel.PICKUP,
    payment: str = PREPAID,
    shipping_cost: str = "",
    now: datetime | None = None,
) -> Order:
    """Turn the guest's cart into a remote order.

    Paying by transfer, the guest calls this once they say they paid; paying
    on receipt, once they confirm the order.

    ``expected_total`` / ``expected_to_pay`` are the amounts the guest saw;
    if the cart or the bonus amount changed since, nothing is created and the
    guest is asked to check the new amount.
    """

    now = now or timezone.now()
    settings = _settings(partner_id, channel)
    partner = settings.partner
    if payment not in payment_modes_for(settings, channel):
        raise RemoteOrderError(_("Этот способ оплаты сейчас недоступен — выберите другой."))
    if use_bonuses and register_takes(partner_id, channel):
        raise RemoteOrderError(_(
            "Бонусы в этом заказе не списываются — оформите его без бонусов.",
        ))
    is_delivery = channel == Order.Channel.DELIVERY
    is_shipping = channel == Order.Channel.SHIPPING
    if is_shipping and shipping_cost not in shipping_cost_options_for(settings):
        raise RemoteOrderError(_(
            "Этот вариант оплаты пересылки сейчас недоступен — выберите другой.",
        ))
    guest = _guest(partner_id, telegram_id, lock=True)
    # By zones the guest's point decides the price and the first time (PQ-063).
    price = delivery_price(settings, guest) if is_delivery else None
    if price is not None and price.problem:
        raise RemoteOrderError(price.problem)
    if channel in TIMED_CHANNELS:
        check_time_slot(partner, channel, slot, now, lead=_zone_lead(settings, channel, guest))
    if not guest.phone:
        raise RemoteOrderError(_("Поделитесь номером телефона, чтобы оформить заказ."))
    # AA-037 (PQ-036): the guest lock serialises this count with other
    # placements of the same guest.
    limit = settings.remote_unpaid_orders_limit
    if limit and open_unpaid_remote_orders(guest).count() >= limit:
        raise RemoteOrderError(
            _(
                "У вас уже есть неоплаченные заказы ({limit}). Оплатите или получите их, чтобы "
                "оформить новый.",
                limit=limit,
            )
        )
    if is_delivery and not guest.delivery_address:
        raise RemoteOrderError(_("Укажите адрес доставки."))
    if is_shipping:
        if not guest.shipping_destination:
            raise RemoteOrderError(_("Куда отправить? Укажите получателя и отделение."))
        if guest.shipping_carrier not in carriers_for(settings):
            raise RemoteOrderError(_("Эта служба доставки сейчас недоступна — выберите другую."))
    cart = _active_cart(partner_id, guest, channel, lock=True)
    cart_items = list(cart.items.all())
    items_total = _money(
        sum((item.unit_price * item.quantity for item in cart_items), Decimal("0"))
    )
    fee = _channel_fee(settings, channel, items_total, shipping_cost, price)
    discount = _register_discount(partner_id, channel, guest, cart_items, now)
    total = _money(items_total + fee - discount.amount)
    if total != _money(expected_total):
        raise StaleQuoteError(_("Корзина изменилась — проверьте новую сумму."))

    requested_for = slot_moment(partner, slot) if channel in TIMED_CHANNELS else None
    order = create_order(
        partner_id=partner_id,
        guest=guest,
        items=[cart_line_payload(item) for item in cart_items],
        comment=cart.comment,
        channel=channel,
        requested_for=requested_for,
        notify_staff=False,
        payment_timing=payment,
        **(
            {
                "delivery_address": guest.delivery_address,
                "delivery_latitude": guest.delivery_latitude,
                "delivery_longitude": guest.delivery_longitude,
                "delivery_fee": fee,
            }
            if is_delivery
            else {}
        ),
        **(
            {
                "shipping_carrier": guest.shipping_carrier,
                "shipping_destination": guest.shipping_destination,
                "shipping_cost": shipping_cost,
                "delivery_fee": fee,
            }
            if is_shipping
            else {}
        ),
    )
    cart.status = Cart.Status.CHECKED_OUT
    cart.checked_out_at = now
    cart.save(update_fields=["status", "checked_out_at", "updated_at"])
    if discount.amount > 0:
        discount = _keep_client_discount_lines(order, guest, discount, now)

    bill = create_bill_from_orders(
        partner_id=partner_id,
        order_ids=[str(order.id)],
        kind=Bill.Kind.PERSONAL,
        label=f"{_(CHANNEL_TITLES[channel]).capitalize()} #{order.public_id}",
    )
    bill = issue_bill(bill)
    if discount.amount > 0:
        bill = _keep_client_discount(bill=bill, order=order, discount=discount)
    if use_bonuses:
        try:
            result = pay_bill_with_bonuses(bill=bill)
        except BillingServiceError as exc:
            raise RemoteOrderError(_(
                "Бонусы сейчас списать нельзя — проверьте сумму ещё раз.",
            )) from exc
        bill = result.bill
    bill.refresh_from_db()
    if bill.bonus_spent_amount:
        Order.objects.filter(id=order.id).update(bonus_spent=bill.bonus_spent_amount)
    to_pay = _money(bill.total_amount - bill.paid_amount)
    if bill.status == Bill.Status.PAID:
        to_pay = Decimal("0.00")
    if to_pay != _money(expected_to_pay):
        raise StaleQuoteError(_("Сумма к оплате изменилась — проверьте её ещё раз."))

    phone = guest.phone
    address = guest.delivery_address
    point = (
        map_link(guest.delivery_latitude, guest.delivery_longitude)
        if guest.delivery_latitude is not None
        else ""
    )
    carrier = guest.shipping_carrier
    destination = guest.shipping_destination
    # The venue's Poster will take it (step 7, owner 2026-11-21): staff are
    # told to accept it at the register, where the money is taken too.
    in_register = goes_to_register(order)

    def staff_note() -> str:
        # Built per employee, in their language (PQ-040).
        lines = [_("Телефон: {phone}.", phone=phone)]
        if is_delivery:
            lines.append(_("Адрес: {delivery_address}.", delivery_address=address))
            if point:
                lines.append(_("На карте: {map_link}", map_link=point))
            if price.zone is not None:
                lines.append(_(
                    "Зона: до {radius} км ({distance} км от заведения).",
                    radius=price.zone.radius_km, distance=f"{price.distance_km:.1f}",
                ))
        if is_shipping:
            lines.append(
                _(
                    "{carrier}: {shipping_destination}.",
                    carrier=carrier_title(carrier),
                    shipping_destination=destination,
                )
            )
            cost = _shipping_cost_label(shipping_cost, fee)
            lines.append(_("Пересылка: {shipping_cost}.", shipping_cost=cost))
        if to_pay > 0 and payment == ON_RECEIPT and is_shipping:
            lines.append(
                _(
                    "Наложенный платёж: {to_pay} грн. Отметьте оплату в карточке заказа, когда "
                    "служба перечислит деньги.",
                    to_pay=to_pay,
                )
            )
        elif to_pay > 0 and payment == ON_RECEIPT and in_register:
            lines.append(
                _("Оплата при получении: {to_pay} грн — её примут на кассе Poster.", to_pay=to_pay)
            )
        elif to_pay > 0 and payment == ON_RECEIPT:
            lines.append(
                _(
                    "Оплата при получении: {to_pay} грн (наличные или карта). Отметьте оплату в "
                    "карточке заказа, когда гость заплатит.",
                    to_pay=to_pay,
                )
            )
        elif to_pay > 0 and in_register:
            # The cashier's «Прийняти» confirms it (PQ-061, v2).
            lines.append(
                _(
                    "Гость сообщил о переводе {to_pay} грн. Проверьте поступление, прежде чем "
                    "принять заказ на кассе: принятый заказ — подтверждённый перевод.",
                    to_pay=to_pay,
                )
            )
        elif to_pay > 0:
            lines.append(
                _(
                    "Гость сообщил о переводе {to_pay} грн. Проверьте поступление и подтвердите "
                    "оплату в карточке заказа.",
                    to_pay=to_pay,
                )
            )
        else:
            lines.append(_("Оплачен бонусами полностью."))
        if discount.amount > 0:
            lines.append(_("Скидка клиента Poster {percent} %: −{discount} грн.",
                           percent=discount.percent, discount=discount.amount))
        if in_register:
            lines.append(_("Заказ уходит в Poster — принимайте его на кассе."))
        return "\n".join(lines)

    notify_staff_about_new_order(order, note=staff_note)
    # After the commit: whoever listens (the Poster register, PQ-058) gets the
    # order; a listener's failure never fails the order (apps/billing/signals.py).
    order_id = order.id
    transaction.on_commit(lambda: announce_remote_order(order_id))
    return Order.objects.select_related("partner").get(id=order.id)


def _keep_client_discount_lines(order: Order, guest: GuestProfile, cart_discount: RegisterDiscount,
                                now: datetime) -> RegisterDiscount:
    """The discount counted again on the order's own lines and kept on each;
    the order's sum is less by it. It is the cart's, line for line."""

    lines = [line for line in order.items.all() if line.kind == OrderItem.Kind.ITEM]
    discount = _register_discount(order.partner_id, order.channel, guest, lines, now)
    if discount.amount != cart_discount.amount:
        raise StaleQuoteError(_("Корзина изменилась — проверьте новую сумму."))
    for line, amount in zip(lines, discount.lines, strict=True):
        if amount:
            line.discount_amount = amount
            line.save(update_fields=["discount_amount", "updated_at"])
    order.discount_amount = discount.amount
    order.total_amount = _money(order.subtotal_amount - discount.amount)
    order.save(update_fields=["discount_amount", "total_amount", "updated_at"])
    return discount


def _keep_client_discount(*, bill: Bill, order: Order, discount: RegisterDiscount) -> Bill:
    """The register's client discount on the new bill: the bill's discount
    and an append-only record of it, without a person."""

    total_before = _money(bill.total_amount)
    bill.discount_amount = _money(bill.discount_amount + discount.amount)
    recalculate_bill_totals(bill)
    BillAdjustment.objects.create(
        partner_id=bill.partner_id,
        bill=bill,
        kind=BillAdjustment.Kind.CLIENT_DISCOUNT,
        actor=None,
        reason_code=BillAdjustment.ReasonCode.OTHER,
        reason_text=_("Скидка клиента Poster {percent} % по телефону гостя.",
                      percent=discount.percent)[:255],
        total_before=total_before,
        total_after=bill.total_amount,
        payload={
            "percent": str(discount.percent),
            "discount": str(discount.amount),
            "poster_client_id": discount.client_id,
            "order": str(order.public_id),
        },
    )
    return bill


def _shipping_cost_label(cost: str, fee: Decimal) -> str:
    if cost == Order.ShippingCost.CARRIER:
        return _("по тарифу перевозчика, платит получатель на почте")
    return _("в заказе, {fee} грн", fee=fee) if fee > 0 else _("в заказе, бесплатно")


def shipping_cost_label(order: Order) -> str:
    fee = sum(
        (
            item.unit_price * item.quantity
            for item in order.items.all()
            if item.kind == item.Kind.DELIVERY_FEE
        ),
        Decimal("0.00"),
    )
    return _shipping_cost_label(order.shipping_cost, _money(fee))


def _order_bill(order: Order) -> Bill:
    bill_ids = BillOrder.objects.filter(
        partner_id=order.partner_id,
        order_id=order.id,
    ).values_list("bill_id", flat=True)
    bill = (
        Bill.objects.select_for_update()
        .filter(id__in=list(bill_ids))
        .exclude(status=Bill.Status.CANCELED)
        .first()
    )
    if bill is None:
        raise RemoteOrderError(_("У заказа нет действующего счёта."))
    return bill


def _check_actor(actor, partner_id) -> None:
    if (
        actor is None
        or not actor.is_active
        or not acts_for_partner(actor, partner_id)
        or actor.role not in PAYMENT_CHECK_ROLES
    ):
        raise RemoteOrderError(_("Подтверждать оплату может владелец, менеджер или кассир."))


def _lock_remote_order(order: Order, payment: str = PREPAID) -> Order:
    order = (
        Order.objects.select_for_update(of=("self",))
        .select_related("partner")
        .get(id=order.id, partner_id=order.partner_id)
    )
    if order.payment_timing != payment:
        if payment == PREPAID:
            raise RemoteOrderError(_("У этого заказа нет оплаты переводом."))
        raise RemoteOrderError(_("Этот заказ оплачивается переводом заранее, а не при получении."))
    return order


def awaits_transfer_check(order: Order) -> bool:
    return (
        order.payment_timing == PREPAID
        and order.paid_at is None
        and order.status == Order.Status.NEW
    )


def awaits_payment_on_receipt(order: Order) -> bool:
    """An order paid on receipt whose money staff have not recorded yet."""

    return (
        order.payment_timing == ON_RECEIPT
        and order.paid_at is None
        and order.status != Order.Status.CANCELED
    )


# From here on the guest has (or is getting) a delivery: the courier takes the
# money (PQ-044). «Доставлено» may be pressed before the money is recorded
# (owner 2026-11-10): it is still taken then.
DELIVERY_PAID_FROM = (Order.Status.DELIVERING, Order.Status.COMPLETED)
# Paid away from the venue: a delivery to the courier (PQ-044), a parcel
# sent cash on delivery at the post office (owner 2026-11-10) — the money is
# recorded from «В пути» / «Отправлено» on.
PAID_AWAY_CHANNELS = (Order.Channel.DELIVERY, Order.Channel.SHIPPING)


def receipt_payment_due(order: Order) -> bool:
    """Money on receipt may be recorded now."""

    if not awaits_payment_on_receipt(order):
        return False
    return order.channel not in PAID_AWAY_CHANNELS or order.status in DELIVERY_PAID_FROM


def receipt_refusal_possible(order: Order) -> bool:
    """«Гость не забрал»: not once the order is completed — the guest has it."""

    return receipt_payment_due(order) and order.status != Order.Status.COMPLETED


@transaction.atomic
def confirm_transfer(*, order: Order, actor) -> Order:
    """The transfer arrived: record it and take the order into work."""

    _check_actor(actor, order.partner_id)
    bill = _order_bill(order)
    order = _lock_remote_order(order)
    if register_holds(order):
        # The cashier's «Прийняти» confirms it (confirm_transfer_by_register).
        raise RemoteOrderError(_(REGISTER_HOLDS_MESSAGE))
    if not awaits_transfer_check(order):
        raise RemoteOrderError(_("Оплата по этому заказу уже обработана."))
    if bill.status != Bill.Status.PAID:
        remaining = _money(bill.total_amount - bill.paid_amount)
        record_payment(
            bill=bill,
            amount=remaining,
            method=Payment.Method.TRANSFER,
            created_by=actor,
            comment=_("Перевод за заказ #{public_id} подтверждён.", public_id=order.public_id),
        )
    order.refresh_from_db()
    return transition_order_status(
        order=order,
        to_status=Order.Status.ACCEPTED,
        actor_user=actor,
        note=_("Оплата переводом подтверждена."),
    )


@transaction.atomic
def reject_transfer(*, order: Order, actor, comment: str = "") -> Order:
    """The transfer did not arrive: cancel the order and return bonuses."""

    _check_actor(actor, order.partner_id)
    bill = _order_bill(order)
    order = _lock_remote_order(order)
    if register_holds(order):
        raise RemoteOrderError(_(REGISTER_HOLDS_MESSAGE))
    if not awaits_transfer_check(order):
        raise RemoteOrderError(_("Оплата по этому заказу уже обработана."))
    if bill.status == Bill.Status.PAID or bill.paid_amount > 0:
        raise RemoteOrderError(_("По заказу уже есть оплата — отменить его так нельзя."))
    _void_locked_bill(
        bill=bill,
        actor=actor,
        reason_code=BillAdjustment.ReasonCode.PAYMENT_NOT_RECEIVED,
        reason_text=comment,
    )
    return transition_order_status(
        order=order,
        to_status=Order.Status.CANCELED,
        actor_user=actor,
        note=_("Оплата переводом не поступила."),
    )


@transaction.atomic
def record_payment_on_receipt(*, order: Order, actor, method: str) -> Order:
    """The guest paid on receipt: record the rest of the bill in cash or by card.

    Lock order as for any payment: Bill → Order (AGENTS.md); the bill lock
    makes a repeated press see the bill already paid.
    """

    _check_actor(actor, order.partner_id)
    if method not in ON_RECEIPT_METHODS.get(order.channel, ()):
        if order.channel == Order.Channel.SHIPPING:
            raise RemoteOrderError(_("Отправка оплачивается наложенным платежом."))
        raise RemoteOrderError(_("При получении принимаем наличные или карту — выберите способ."))
    bill = _order_bill(order)
    order = _lock_remote_order(order, ON_RECEIPT)
    if register_holds(order):
        # The register takes the money (statuses.py: record_register_payment).
        raise RemoteOrderError(_(REGISTER_HOLDS_MESSAGE))
    if bill.status == Bill.Status.PAID or order.paid_at is not None:
        raise RemoteOrderError(_("Заказ уже оплачен."))
    if order.channel == Order.Channel.DELIVERY and order.status not in DELIVERY_PAID_FROM:
        # The courier takes the money (PQ-044): recorded from «В пути» on.
        raise RemoteOrderError(_("Оплату доставки отмечают, когда заказ в пути."))
    if order.channel == Order.Channel.SHIPPING and order.status not in DELIVERY_PAID_FROM:
        # The post office takes it once the parcel is sent (owner 2026-11-10).
        raise RemoteOrderError(_("Наложенный платёж отмечают, когда посылка отправлена."))
    record_payment(
        bill=bill,
        amount=_money(bill.total_amount - bill.paid_amount),
        method=method,
        created_by=actor,
        comment=_("Оплата при получении за заказ #{public_id}.", public_id=order.public_id),
    )
    return Order.objects.select_related("partner").get(id=order.id)


@transaction.atomic
def cancel_unpaid_remote_order(*, order: Order, actor, comment: str = "") -> Order:
    """The guest did not take an order paid on receipt: cancel it, return bonuses."""

    _check_actor(actor, order.partner_id)
    bill = _order_bill(order)
    order = _lock_remote_order(order, ON_RECEIPT)
    if register_holds(order):
        raise RemoteOrderError(_(REGISTER_HOLDS_MESSAGE))
    if order.status in {Order.Status.COMPLETED, Order.Status.CANCELED}:
        raise RemoteOrderError(_("Заказ уже закрыт."))
    if bill.status == Bill.Status.PAID or bill.payments.exclude(
        method=Payment.Method.BONUSES
    ).filter(status=Payment.Status.PAID).exists():
        raise RemoteOrderError(_("По заказу уже есть оплата — отменить его так нельзя."))
    # A delivery not with the courier yet is simply cancelled (PQ-044).
    with_courier = (
        order.channel != Order.Channel.DELIVERY or order.status == Order.Status.DELIVERING
    )
    reason = BillAdjustment.ReasonCode
    _void_locked_bill(
        bill=bill,
        actor=actor,
        reason_code=reason.GUEST_REFUSED if with_courier else reason.OTHER,
        reason_text=comment,
    )
    return transition_order_status(
        order=order,
        to_status=Order.Status.CANCELED,
        actor_user=actor,
        note=(
            _("Гость не забрал заказ.")
            if with_courier
            else _("Заказ отменён до передачи курьеру.")
        ),
    )


# The methods a venue's register reports for money it took (PQ-059).
REGISTER_METHODS = frozenset({Payment.Method.CASH, Payment.Method.TERMINAL, Payment.Method.MIXED})


def _order_status(order: Order) -> str:
    return Order.objects.filter(pk=order.pk).values_list("status", flat=True).first() or ""


@transaction.atomic
def record_register_payment(*, order: Order, method: str, provider_code: str, reference: str,
                            note: str, register_paid: Decimal | None = None) -> bool:
    """The venue's register took the money for a remote order paid on
    receipt (Poster's closed check, PQ-059).

    The register counts the money of its orders (owner 2026-11-24, PQ-061):
    ``register_paid`` — the money it took — below the rest of the bill
    (its discount, promotion or bonuses; a line taken off) pays the bill,
    the gap becomes the bill's discount with a «Разница с чеком кассы»
    record. Without it, or above the rest (something the cashier added is
    not this order), the rest of the bill is paid. By the register's method,
    without an employee, with the register's name and check number, and
    without cashback (v1). The order is «Завершён» from any non-final
    status, as by the guest's «Получил(а)». False when the bill is paid
    already (a repeat). Locks as any payment: Bill → Order.
    """

    if method not in REGISTER_METHODS:
        raise RemoteOrderError(_("Неизвестный способ оплаты кассы."))
    if _order_status(order) == Order.Status.CANCELED:
        raise RemoteOrderError(_("Заказ уже отменён в Botera."))
    bill = _order_bill(order)
    order = _lock_remote_order(order, ON_RECEIPT)
    if order.status == Order.Status.CANCELED:
        raise RemoteOrderError(_("Заказ уже отменён в Botera."))
    if bill.status == Bill.Status.PAID or order.paid_at is not None:
        return False
    complete_order_from_register(order=order, note=note)
    amount = _money(bill.total_amount - bill.paid_amount)
    if register_paid is not None and Decimal("0.00") < register_paid < amount:
        _keep_register_difference(
            bill=bill, rest=amount, register_paid=_money(register_paid),
            provider_code=provider_code, reference=reference, note=note,
        )
        amount = _money(register_paid)
    record_payment(
        bill=bill,
        amount=amount,
        method=method,
        created_by=None,
        comment=note[:255],
        provider_code=provider_code,
        external_payment_id=reference,
        award_cashback=False,
    )
    return True


@transaction.atomic
def confirm_transfer_by_register(*, order: Order, provider_code: str, reference: str,
                                 note: str, complete: bool = False) -> bool:
    """The venue's register took an order paid in advance (Poster v2, owner
    2026-11-24, PQ-061): the cashier accepts it after checking the transfer
    came, so «Прийняти» confirms it. The transfer is recorded as by staff's
    confirmation (``confirm_transfer``), without an employee, with the
    register's name and check number and without cashback; «Новый» becomes
    «Принят». ``complete`` — the check closed: the order is «Завершён» too,
    as by ``record_register_payment``. True when anything changed (False on
    a repeat). ``RemoteOrderError`` for an order canceled in Botera. Locks
    as any payment: Bill → Order.
    """

    if _order_status(order) == Order.Status.CANCELED:
        raise RemoteOrderError(_("Заказ уже отменён в Botera."))
    bill = _order_bill(order)
    order = _lock_remote_order(order)
    if order.status == Order.Status.CANCELED:
        raise RemoteOrderError(_("Заказ уже отменён в Botera."))
    status_before, recorded = order.status, False
    if bill.status != Bill.Status.PAID and order.paid_at is None:
        record_payment(
            bill=bill,
            amount=_money(bill.total_amount - bill.paid_amount),
            method=Payment.Method.TRANSFER,
            created_by=None,
            comment=note[:255],
            provider_code=provider_code,
            external_payment_id=reference,
            award_cashback=False,
        )
        order.refresh_from_db()
        recorded = True
    if complete:
        # From any non-final status: no «Принят» first when the accept's
        # webhook was lost.
        order = complete_order_from_register(order=order, note=note[:255])
    elif order.status == Order.Status.NEW:
        order = transition_order_status(
            order=order, to_status=Order.Status.ACCEPTED, actor_user=None, note=note[:255],
        )
    return recorded or order.status != status_before


def _keep_register_difference(*, bill: Bill, rest: Decimal, register_paid: Decimal,
                              provider_code: str, reference: str, note: str) -> BillAdjustment:
    """The gap between the bill and the register's money: the bill's
    discount and an append-only record of it. The caller holds the bill."""

    difference = _money(rest - register_paid)
    total_before = _money(bill.total_amount)
    bill.discount_amount = _money(bill.discount_amount + difference)
    recalculate_bill_totals(bill)
    return BillAdjustment.objects.create(
        partner_id=bill.partner_id,
        bill=bill,
        kind=BillAdjustment.Kind.REGISTER_DIFFERENCE,
        actor=None,
        reason_code=BillAdjustment.ReasonCode.OTHER,
        reason_text=note[:255],
        total_before=total_before,
        total_after=bill.total_amount,
        payload={
            "provider_code": provider_code,
            "reference": reference,
            "register_paid": str(register_paid),
            "difference": str(difference),
        },
    )


@transaction.atomic
def cancel_remote_order_by_register(*, order: Order, note: str) -> bool:
    """The venue's register rejected the order: canceled as an unpaid order
    — the bill voided, bonuses back — without an employee. Paid in advance
    (v2), before the transfer is recorded: as «Перевод не поступил»; the
    guest hears the venue returns the money if they sent it. False when the
    order is closed already; ``RemoteOrderError`` when money was taken:
    then staff decide."""

    if _order_status(order) in {Order.Status.COMPLETED, Order.Status.CANCELED}:
        return False
    bill = _order_bill(order)
    order = _lock_remote_order(order, order.payment_timing)
    if order.status in {Order.Status.COMPLETED, Order.Status.CANCELED}:
        return False
    if bill.status == Bill.Status.PAID or bill.payments.exclude(
        method=Payment.Method.BONUSES
    ).filter(status=Payment.Status.PAID).exists():
        raise RemoteOrderError(_("По заказу уже есть оплата — отменить его автоматически нельзя."))
    _void_locked_bill(
        bill=bill, actor=None, reason_code=BillAdjustment.ReasonCode.OTHER, reason_text=note,
    )
    transition_order_status(
        order=order, to_status=Order.Status.CANCELED, actor_user=None, note=note[:255],
    )
    return True


@transaction.atomic
def undo_remote_order_by_register(*, order: Order, provider_code: str, reference: str,
                                  note: str) -> str:
    """The venue's register undid the order: its check deleted — a return or
    a cancel at the register (PQ-061, owner 2026-11-24). Botera repeats it
    without an employee: the money the register took (payments of
    ``provider_code``) comes back as a «На кассе» refund of what is not
    refunded yet (``refund_bill_lines``, the order keeps its status, as any
    refund of a completed order); an unpaid order is canceled as by a
    rejection (``cancel_remote_order_by_register``). "refunded",
    "canceled", or "" when there is nothing left to undo.
    ``RemoteOrderError`` when the money was taken in Botera or is a
    transfer (v2), not the register's, or the guest already received an
    unpaid order: staff decide.
    Locks: Bill, then as a refund (Bill → BillItem → GuestProfile → Order)
    or a cancel (Bill → Order).
    """

    if _order_status(order) == Order.Status.CANCELED:
        return ""
    bill = _order_bill(order)
    if bill.status != Bill.Status.PAID:
        if _order_status(order) == Order.Status.COMPLETED:
            raise RemoteOrderError(_(
                "По заказу уже есть оплата — отменить его автоматически нельзя."))
        return "canceled" if cancel_remote_order_by_register(order=order, note=note) else ""
    money = bill.payments.filter(status=Payment.Status.PAID).exclude(method=Payment.Method.BONUSES)
    # The register's own money only: a transfer it confirmed (v2) came to the
    # venue's account, and staff return it.
    if money.exclude(provider_code=provider_code, method__in=REGISTER_METHODS).exists():
        raise RemoteOrderError(_("По заказу уже есть оплата — отменить его автоматически нельзя."))
    refunded = set(RefundLine.objects.filter(bill_item__bill=bill).values_list(
        "bill_item_id", flat=True))
    left = [item.id for item in bill.items.filter(is_active=True) if item.id not in refunded]
    if not left:
        return ""
    refund_bill_lines(
        bill=bill, bill_item_ids=left, actor=None, reason_code=Refund.ReasonCode.OTHER,
        method=Refund.Method.REGISTER, reason_text=note, by_register=True,
    )
    return "refunded"


def open_unpaid_remote_orders(guest: GuestProfile):
    """The guest's remote orders not yet paid, neither finished nor canceled."""

    return Order.objects.filter(
        partner_id=guest.partner_id,
        guest=guest,
        channel__in=Order.REMOTE_CHANNELS,
        paid_at__isnull=True,
    ).exclude(status__in=[Order.Status.COMPLETED, Order.Status.CANCELED])


@transaction.atomic
def expire_unconfirmed_transfer(*, order_id, now: datetime | None = None) -> bool:
    """Cancel one order whose transfer nobody confirmed in time (PQ-036).

    Same locks and effects as ``reject_transfer`` (Bill → Order; the bill is
    voided with ``payment_not_received``, bonuses come back), with no staff
    actor. Rechecked under the locks, so a transfer confirmed meanwhile wins.
    An order the register holds is left to it (Poster v2, PQ-061).
    """

    now = now or timezone.now()
    order = Order.objects.select_related("partner").filter(id=order_id).first()
    if order is None or order.partner.status != Partner.Status.ACTIVE:
        return False
    settings = PartnerBotSettings.objects.filter(partner_id=order.partner_id).first()
    minutes = settings.transfer_wait_minutes if settings is not None else 0
    if not minutes or order.payment_timing != PREPAID:
        return False
    if register_holds(order):
        return False  # the register decides (Poster v2, PQ-061)
    try:
        bill = _order_bill(order)
    except RemoteOrderError:
        return False
    order = _lock_remote_order(order)
    if not awaits_transfer_check(order) or order.created_at > now - timedelta(minutes=minutes):
        return False
    if bill.status == Bill.Status.PAID or bill.paid_amount > 0:
        return False
    _void_locked_bill(
        bill=bill,
        actor=None,
        reason_code=BillAdjustment.ReasonCode.PAYMENT_NOT_RECEIVED,
        reason_text=_("Автоотмена: перевод не подтверждён за {minutes} мин.", minutes=minutes),
    )
    transition_order_status(
        order=order,
        to_status=Order.Status.CANCELED,
        actor_user=None,
        note=_(
            "Оплата переводом не подтверждена за {minutes} мин — отменён автоматически.",
            minutes=minutes,
        ),
    )
    return True


def cancel_expired_transfer_orders(*, now: datetime | None = None) -> int:
    """Beat job: cancel every remote order whose transfer wait has passed.

    Each order is its own transaction; suspended partners are left alone (the
    decision is taken at run time, AGENTS.md).
    """

    now = now or timezone.now()
    canceled = 0
    waits = PartnerBotSettings.objects.filter(
        partner__status=Partner.Status.ACTIVE, transfer_wait_minutes__gt=0
    ).values_list("partner_id", "transfer_wait_minutes")
    for partner_id, minutes in waits:
        order_ids = Order.objects.filter(
            partner_id=partner_id,
            channel__in=Order.REMOTE_CHANNELS,
            payment_timing=PREPAID,
            paid_at__isnull=True,
            status=Order.Status.NEW,
            created_at__lte=now - timedelta(minutes=minutes),
        ).values_list("id", flat=True)
        for order_id in list(order_ids):
            if expire_unconfirmed_transfer(order_id=order_id, now=now):
                canceled += 1
    return canceled


def normalize_tracking_number(raw: str) -> str:
    number = "".join((raw or "").split()).upper()
    if not TRACKING_NUMBER_RE.match(number):
        raise RemoteOrderError(
            _("Не похоже на ТТН: нужны только цифры и латинские буквы, от 5 знаков.")
        )
    return number


@transaction.atomic
def mark_order_shipped(*, order: Order, actor, tracking_number: str) -> Order:
    """The parcel is sent: keep its ТТН and mark the order «Отправлен».

    Any active staff member of the partner may do it, as with other status
    steps. The guest gets the ТТН and a tracking link (notifications).
    """

    number = normalize_tracking_number(tracking_number)
    if (
        actor is None
        or not actor.is_active
        or not acts_for_partner(actor, order.partner_id)
    ):
        raise RemoteOrderError(_("Отмечать отправку может только сотрудник этого заведения."))
    order = (
        Order.objects.select_for_update(of=("self",))
        .select_related("partner")
        .get(id=order.id, partner_id=order.partner_id)
    )
    if order.channel != Order.Channel.SHIPPING:
        raise RemoteOrderError(_("ТТН бывает только у отправки почтой."))
    if order.status != Order.Status.READY:
        if order.status == Order.Status.DELIVERING:
            raise RemoteOrderError(_("Заказ уже отправлен."))
        raise RemoteOrderError(_("Сначала отметьте, что заказ собран."))
    order.tracking_number = number
    order.save(update_fields=["tracking_number", "updated_at"])
    return transition_order_status(
        order=order,
        to_status=Order.Status.DELIVERING,
        actor_user=actor,
        note=_("Отправлен, ТТН {number}.", number=number),
    )


__all__ = [
    "CHANNEL_TITLES",
    "REMOTE_CHANNELS",
    "RemoteOrderError",
    "RemoteQuote",
    "StaleQuoteError",
    "available_slots",
    "check_guest_time_slot",
    "check_time_slot",
    "delivery_price",
    "closed_message",
    "confirm_transfer",
    "DeliveryPrice",
    "DeliveryTerms",
    "delivery_fee_for",
    "get_delivery_terms",
    "guest_time_options",
    "map_link",
    "get_remote_quote",
    "awaits_payment_on_receipt",
    "awaits_transfer_check",
    "cancel_expired_transfer_orders",
    "cancel_unpaid_remote_order",
    "expire_unconfirmed_transfer",
    "open_unpaid_remote_orders",
    "carrier_title",
    "carriers_for",
    "get_shipping_terms",
    "mark_order_shipped",
    "normalize_tracking_number",
    "save_guest_shipping_carrier",
    "save_guest_shipping_destination",
    "shipping_cost_label",
    "shipping_cost_options_for",
    "shipping_fee_for",
    "ShippingTerms",
    "tracking_link",
    "payment_modes_for",
    "record_payment_on_receipt",
    "requested_time_label",
    "place_remote_order",
    "reject_transfer",
    "save_guest_delivery_address",
    "save_guest_delivery_location",
    "save_guest_phone",
]
