"""Telegram Mini App for guests (PQ-048, stage 1): menu, cart, checkout.

An adapter like the bot: every action calls the services the bot calls
(``apps/orders/services.py`` for the cart and the table,
``apps/billing/remote_orders.py`` for pickup, delivery and shipping) with the
venue and the Telegram ID from the signed ``initData``
(``webapp/context.py``). Rules, locks and checks stay in those services.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace as dataclass_replace
from decimal import Decimal, InvalidOperation
from functools import wraps

from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.csrf import csrf_exempt

from apps.billing.order_time import day_label, slot_code
from apps.billing.remote_orders import (
    CHANNEL_TITLES,
    ON_RECEIPT,
    PREPAID,
    REMOTE_CHANNELS,
    TIMED_CHANNELS,
    carrier_title,
    carriers_for,
    closed_message,
    get_delivery_terms,
    get_remote_quote,
    get_shipping_terms,
    place_remote_order,
    save_guest_delivery_address,
    save_guest_delivery_location,
    save_guest_phone,
    save_guest_shipping_carrier,
    save_guest_shipping_destination,
)
from apps.billing.services import BillingServiceError
from apps.bonuses.selectors import bonuses_work_at
from apps.bonuses.services import bonus_balance
from apps.integrations.poster import loyalty
from apps.menu.catalog import (
    badges_of,
    catalog_tree,
    closed_category,
    has_old_price,
    local_now,
    portion_label,
    schedule_label,
    showcase_on,
    sold_in_channels,
)
from apps.menu.options import catalog_choices, has_choices, needs_choice, price_from
from apps.menu.repositories import MenuItemRepository
from apps.menu.stock import counted, item_state, row_state, stock_on
from apps.menu.tech_cards import mark_dishes
from apps.menu.translations import line_names_in, translated
from apps.orders.models import Order
from apps.orders.services import (
    OrderFlowError,
    add_menu_item_for_telegram_user,
    change_cart_item_quantity_for_telegram_user,
    checkout_active_cart_for_telegram_user,
    clear_active_cart_for_telegram_user,
    get_active_cart_for_telegram_user,
    ordering_channel_for_telegram_user,
    remove_cart_item_for_telegram_user,
    requested_time_label,
    switch_cart_channel_for_telegram_user,
)
from apps.partners.branding import brand_of
from apps.partners.models import PartnerBotSettings
from apps.tables.services import get_active_table_session
from apps.users.models import GuestProfile
from bot.services.content import BotContent
from core.i18n import N_, _, texts
from webapp.context import GuestRequest, WebAppDenied, find_bot, guest_request, points_of
from webapp.texts import ui_texts

ON_RECEIPT_WHERE = {
    Order.Channel.PICKUP: N_("на месте"),
    Order.Channel.DELIVERY: N_("курьеру"),
    Order.Channel.SHIPPING: N_("наложенным платежом"),
}
MAX_TEXT = 500


def _money(value) -> str:
    return f"{Decimal(value or 0):.2f}"


def _error(status: int, message: str, code: str = "") -> JsonResponse:
    return JsonResponse({"error": message, "code": code}, status=status)


def _denied(exc: WebAppDenied) -> JsonResponse:
    with texts(exc.language, exc.overrides):
        if not exc.points:
            return _error(exc.status, _(exc.message), exc.code)
        # A venue of the network is closed here: the guest may pick another.
        return JsonResponse(
            {
                "error": _(exc.message),
                "code": exc.code,
                "points": [_point_json(point) for point in exc.points],
                "texts": ui_texts(),
            },
            status=exc.status,
        )


def _body(request) -> dict:
    if request.method != "POST" or not request.body:
        return {}
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise WebAppDenied(400, "bad json") from exc
    if not isinstance(data, dict):
        raise WebAppDenied(400, "bad json")
    return data


# Add-ons chosen for one line at most (catalog step 2).
MAX_OPTIONS = 50


def _text(body: dict, key: str) -> str:
    value = body.get(key, "")
    return value.strip()[:MAX_TEXT] if isinstance(value, str) else ""


def guest_api(method: str, *, picks_point: bool = False):
    """An API view: method check, the guest from ``initData``, the guest's
    language, services' refusals as ``{"error": …}`` with status 400."""

    def decorate(view):
        @csrf_exempt  # no cookies: the signed header is the credential
        @wraps(view)
        def wrapper(request, bot_hex: str):
            if request.method != method:
                return _error(405, "method not allowed")
            try:
                body = _body(request)
                picked = None
                if picks_point:
                    try:
                        picked = uuid.UUID(hex=_text(body, "point"))
                    except ValueError as exc:
                        raise WebAppDenied(400, N_("Выберите заведение ещё раз.")) from exc
                guest = guest_request(request, bot_hex, picked_point=picked)
            except WebAppDenied as exc:
                return _denied(exc)
            with texts(guest.language, guest.overrides):
                try:
                    return JsonResponse(view(request, guest, body))
                except WebAppDenied as exc:
                    return _error(exc.status, _(exc.message), exc.code)
                except (OrderFlowError, BillingServiceError) as exc:
                    return _error(400, str(exc), "refused")

        return wrapper

    return decorate


# --- the page ------------------------------------------------------------------


@xframe_options_exempt  # Telegram Web shows Mini Apps in a frame
def guest_page(request, bot_hex: str) -> HttpResponse:
    try:
        bot = find_bot(bot_hex)
    except WebAppDenied as exc:
        raise Http404 from exc
    # The bot's venue colours the page at once (PQ-068); a network's chosen
    # point applies its own from the state.
    response = render(request, "webapp/guest.html",
                      {"bot_hex": bot_hex, "brand": brand_of(bot.partner)})
    response["Content-Security-Policy"] = (
        "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org"
    )
    response["Cache-Control"] = "no-store"
    return response


# --- state, venue, menu ----------------------------------------------------------


def _profile(guest: GuestRequest) -> GuestProfile | None:
    return (
        GuestProfile.objects.select_related("partner")
        .filter(partner=guest.venue(), telegram_account__telegram_id=guest.telegram_id)
        .first()
    )


def _cart_json(guest: GuestRequest) -> dict:
    partner = guest.venue()
    cart = get_active_cart_for_telegram_user(partner_id=partner.id, telegram_id=guest.telegram_id)
    channel = ordering_channel_for_telegram_user(
        partner_id=partner.id, telegram_id=guest.telegram_id
    )
    items = []
    if cart is not None:
        lines = list(cart.items.select_related("menu_item", "variant"))
        names = line_names_in(lines)
        items = [
            {
                # A line per choice (catalog step 2): it changes by its own id.
                "line": cart_item.id.hex,
                "item": cart_item.menu_item.public_id,
                "name": name,
                "quantity": cart_item.quantity,
                "unit_price": _money(cart_item.unit_price),
                "total": _money(cart_item.unit_price * cart_item.quantity),
                "photo": cart_item.menu_item.photo_url,
            }
            for cart_item, name in zip(lines, names, strict=True)
        ]
    return {
        "channel": channel,
        "items": items,
        "count": sum(item["quantity"] for item in items),
        "total": _money(cart.total_amount if cart is not None else 0),
    }


def _ways(guest: GuestRequest, content: BotContent) -> list[dict]:
    partner = guest.venue()
    if not content.supports_cart():
        return []
    ways = []
    if content.supports_table_orders():
        session = get_active_table_session(partner_id=partner.id, telegram_id=guest.telegram_id)
        ways.append({
            "code": Order.Channel.TABLE,
            "title": "🍽 " + (_("Стол {number}", number=session.table.number) if session
                             else _("За столом")),
            "enabled": session is not None,
            "hint": "" if session else _("За столом — отсканируйте QR-код на столе."),
        })
    for code, supported, icon, label in (
        (Order.Channel.PICKUP, content.supports_pickup_orders(), "🥡",
         content.button_pickup_label),
        (Order.Channel.DELIVERY, content.supports_delivery_orders(), "🚚",
         content.button_delivery_label),
        (Order.Channel.SHIPPING, content.supports_shipping_orders(), "📦",
         content.button_shipping_label),
    ):
        if supported:
            ways.append({"code": code, "title": f"{icon} {label}", "enabled": True, "hint": ""})
    return ways


def _point_json(point) -> dict:
    return {"id": point.id.hex, "name": point.name, "address": point.address}


@guest_api("GET")
def state_view(request, guest: GuestRequest, body: dict) -> dict:
    points = points_of(guest)
    data = {
        "texts": ui_texts(),
        "points": [_point_json(point) for point in points] if len(points) > 1 else [],
        "needs_point": guest.partner is None,
        "brand": None,
    }
    if guest.partner is None:
        return data
    partner = guest.partner
    content = BotContent.for_partner(partner)
    profile = _profile(guest)
    data.update(
        venue={"name": partner.name, "address": partner.address},
        brand=brand_of(partner),
        ways=_ways(guest, content),
        cart=_cart_json(guest),
        bonus_balance=(
            _money(bonus_balance(profile))
            # Without a working bonus programme no balance is shown (PQ-001).
            if profile is not None and content.supports_loyalty()
            and bonuses_work_at(partner.id) else None
        ),
        can_order=content.supports_cart(),
    )
    return data


@guest_api("POST", picks_point=True)
def point_view(request, guest: GuestRequest, body: dict) -> dict:
    guest.venue()  # the pick is saved by ``guest_request`` as in the bot
    return {"ok": True}


def _category_json(
    category, items, *, now, showcase: bool, choices, stock: bool = False, sold_in=None
) -> dict:
    closed = closed_category(category, now)
    return {
        "id": category.id.hex,
        # The catalog in the guest's language (catalog step 4).
        "name": translated(category, "name"),
        "description": translated(category, "description"),
        # Shown all day, sold only in its time (owner, 2026-11-07).
        "closed": closed is not None,
        "schedule": schedule_label(closed or category),
        "items": [
            _item_json(
                item, showcase=showcase, choices=choices[item.id], stock=stock,
                sold_in=(sold_in or {}).get(item.id),
            )
            for item in items
        ],
    }


def _choices_json(choices) -> dict:
    return {
        "variants": [
            {"id": variant.id.hex, "name": translated(variant, "name"),
             "price": _money(variant.price)}
            for variant in choices.variants
        ],
        "groups": [
            {
                "id": entry.group.id.hex,
                "name": translated(entry.group, "name"),
                "min": entry.group.min_choices,
                "max": entry.group.max_choices,
                "options": [
                    {"id": modifier.id.hex, "name": translated(modifier, "name"),
                     "price": _money(modifier.price)}
                    for modifier in entry.modifiers
                ],
            }
            for entry in choices.groups
        ],
    }


def _item_json(item, *, showcase: bool, choices, stock: bool = False, sold_in=None) -> dict:
    # Variants and add-ons (module «Варианты и добавки»): «required» — the
    # card opens the item to choose; «optional» — add-ons can be added there.
    if needs_choice(item, choices):
        choice = "required"
    elif has_choices(item, choices):
        choice = "optional"
    else:
        choice = "none"
    data = {
        "id": item.public_id,
        "name": translated(item, "name"),
        "description": translated(item, "description"),
        "price": _money(price_from(item, choices)),
        "price_from": bool(choices.variants),
        "choice": choice,
        "photo": item.photo_url,
        # Where it is sold (``apps/menu/catalog.py:sold_in_channels``, Poster step 7).
        "sold_in": (
            sold_in if sold_in is not None
            else [channel for channel in item.CHANNEL_FIELDS if item.is_sold_in(channel)]
        ),
    }
    if choice != "none":
        data.update(_choices_json(choices))
    if stock and counted(item, on=True):
        # Stock (catalog step 3): «out» or «low», never the number (owner).
        data["stock"] = item_state(item, choices.variants, on=True)
        for variant_json, variant in zip(data.get("variants", []), choices.variants, strict=True):
            variant_json["stock"] = row_state(variant)
    if showcase:
        # The showcase module (owner, 2026-11-07): only while it is on.
        data.update(
            portion=portion_label(item),
            # Not next to «від …»: the old price is of the item, not its variants.
            old_price=(
                _money(item.old_price)
                if has_old_price(item) and not choices.variants else None
            ),
            badges=badges_of(item),
            photos=[url for url in [item.photo_url] if url]
            + [photo.image.url for photo in item.photos.all()],
            attributes=[
                {"name": translated(row, "name"), "value": translated(row, "value")}
                for row in item.attributes.all()
            ],
            sku=item.sku,
        )
    return data


@guest_api("GET")
def menu_view(request, guest: GuestRequest, body: dict) -> dict:
    """Top categories with their own items and subcategories (two levels)."""

    venue = guest.venue()
    showcase = showcase_on(venue)
    items = MenuItemRepository.active_for_partner(venue.id).select_related("category__parent")
    if showcase:
        items = items.prefetch_related("custom_badges", "photos", "attributes")
    items = list(items)
    # Add-ons of the guest's way (Poster step 7); the page asks again after
    # the guest picks another way (``guest.js:chooseWay``).
    channel = ordering_channel_for_telegram_user(partner_id=venue.id, telegram_id=guest.telegram_id)
    choices = catalog_choices(venue, items, channel=channel)
    sold_in = sold_in_channels(items)
    stock = stock_on(venue.id)
    if stock:
        # Dishes short of an ingredient (warehouse step 4, while the venue hides them).
        mark_dishes(venue.id, items, choices)
    now = local_now(venue)
    categories = []
    for branch in catalog_tree(venue.id, items):
        top = _category_json(
            branch["category"], branch["items"], now=now, showcase=showcase, choices=choices,
            stock=stock, sold_in=sold_in,
        )
        top["parent"] = None
        categories.append(top)
        for child in branch["children"]:
            sub = _category_json(
                child["category"], child["items"], now=now, showcase=showcase,
                choices=choices, stock=stock, sold_in=sold_in,
            )
            sub["parent"] = top["id"]
            categories.append(sub)
    return {"categories": categories, "showcase": showcase}


# --- cart ----------------------------------------------------------------------


@guest_api("POST")
def channel_view(request, guest: GuestRequest, body: dict) -> dict:
    _cart, removed = switch_cart_channel_for_telegram_user(
        partner_id=guest.venue().id, telegram_id=guest.telegram_id, channel=_text(body, "channel")
    )
    return {"cart": _cart_json(guest), "removed": removed}


@guest_api("POST")
def cart_view(request, guest: GuestRequest, body: dict) -> dict:
    """``{"action": "add" | "change" | "remove" | "clear", "item": …, "delta": …}``;
    «add» may carry ``"variant"`` and ``"options"`` (ids), «change» and
    «remove» a ``"line"`` of the cart (catalog step 2)."""

    partner_id, telegram_id = guest.venue().id, guest.telegram_id
    action, item, line = _text(body, "action"), _text(body, "item"), _text(body, "line")
    if action == "add":
        variant, options = body.get("variant"), body.get("options", [])
        if variant is not None and not isinstance(variant, str):
            raise WebAppDenied(400, "bad variant")
        if not isinstance(options, list) or len(options) > MAX_OPTIONS or not all(
            isinstance(option, str) for option in options
        ):
            raise WebAppDenied(400, "bad options")
        add_menu_item_for_telegram_user(
            partner_id=partner_id, telegram_id=telegram_id, item_public_id=item,
            variant_id=variant or None, modifier_ids=options,
        )
    elif action == "change":
        delta = body.get("delta")
        if not isinstance(delta, int) or isinstance(delta, bool) or not -20 <= delta <= 20:
            raise WebAppDenied(400, N_("Количество должно изменяться хотя бы на 1."))
        change_cart_item_quantity_for_telegram_user(
            partner_id=partner_id, telegram_id=telegram_id, item_public_id=item, delta=delta,
            line_id=line,
        )
    elif action == "remove":
        remove_cart_item_for_telegram_user(
            partner_id=partner_id, telegram_id=telegram_id, item_public_id=item, line_id=line
        )
    elif action == "clear":
        clear_active_cart_for_telegram_user(partner_id=partner_id, telegram_id=telegram_id)
    else:
        raise WebAppDenied(400, "unknown action")
    return {"cart": _cart_json(guest)}


# --- checkout ------------------------------------------------------------------


def _remote_channel(guest: GuestRequest) -> str:
    channel = ordering_channel_for_telegram_user(
        partner_id=guest.venue().id, telegram_id=guest.telegram_id
    )
    if channel is None:
        raise WebAppDenied(400, N_("Сначала выберите, как получите заказ."))
    return channel


def _yes(value) -> bool:
    return value in (True, "1", "true", 1)


@guest_api("GET")
def checkout_view(request, guest: GuestRequest, body: dict) -> dict:
    partner = guest.venue()
    channel = _remote_channel(guest)
    cart = _cart_json(guest)
    if channel == Order.Channel.TABLE:
        return {"channel": channel, "cart": cart, "total": cart["total"]}
    # The guest's discount at the venue's Poster (PQ-061, owner 2026-12-08):
    # asked here, outside any transaction; the quote reads what was found.
    loyalty.guest_discount(partner_id=partner.id, guest=_profile(guest), channel=channel)
    quote = get_remote_quote(
        partner_id=partner.id,
        telegram_id=guest.telegram_id,
        use_bonuses=_yes(request.GET.get("use_bonuses")),
        channel=channel,
        shipping_cost=request.GET.get("shipping_cost", ""),
    )
    settings = PartnerBotSettings.objects.get(partner=partner)
    profile = _profile(guest)
    data = {
        "channel": channel,
        "title": _(CHANNEL_TITLES[channel])[:1].upper() + _(CHANNEL_TITLES[channel])[1:],
        "cart": cart,
        "total": _money(quote.total),
        "items_total": _money(quote.items_total),
        "delivery_fee": _money(quote.delivery_fee),
        "bonus_available": _money(quote.bonus_available),
        "bonus_to_spend": _money(quote.bonus_to_spend),
        "client_discount": _money(quote.client_discount),
        "client_discount_label": _(
            "Скидка клиента {percent} %", percent=quote.client_discount_percent,
        ) if quote.client_discount else "",
        "client_discount_note": _(
            "Скидку клиента сейчас не удалось проверить — сумма без неё. Если она у вас есть, "
            "при оплате на кассе её сделают."
        ) if quote.client_discount_unchecked and not quote.client_discount else "",
        "to_pay": _money(quote.to_pay),
        "payment_details": quote.payment_details,
        "payment_modes": [
            {
                "code": mode,
                "label": _("💳 Переводом сейчас") if mode == PREPAID
                else _("💵 При получении ({where})", where=_(ON_RECEIPT_WHERE[channel])),
            }
            for mode in quote.payment_modes
        ],
        "phone": profile.phone if profile is not None else "",
        # Only pickup and delivery have a time; a parcel by post does not (PQ-034).
        "time": _time_choice(partner, quote.time) if channel in TIMED_CHANNELS else None,
    }
    closed = (closed_message(partner, channel)
              if channel in TIMED_CHANNELS and not quote.time.asap else "")
    # Closed now: no order at all — or, if the module takes them, only for a
    # time after opening (PQ-063).
    data.update(closed="" if quote.time.days else closed,
                time_note=closed if quote.time.days else "")
    if channel == Order.Channel.DELIVERY:
        terms = get_delivery_terms(partner.id, guest.telegram_id)
        data.update(
            delivery_address=quote.delivery_address,
            # Why there is no price is shown on its own (``delivery_problem``).
            terms=dataclass_replace(terms, problem="").describe(),
            # The map (PQ-063): the venue's point and the rings by zones, the
            # guest's point always (by zones it is required).
            zones=_zones_map(settings, terms) if terms.by_zones else None,
            location=(
                [float(profile.delivery_latitude), float(profile.delivery_longitude)]
                if profile is not None and profile.delivery_latitude is not None else None
            ),
            delivery_problem=quote.delivery_problem,
        )
    if channel == Order.Channel.SHIPPING:
        terms = get_shipping_terms(partner.id)
        data.update(
            terms=terms.describe(),
            carriers=[
                {"code": carrier, "label": carrier_title(carrier)}
                for carrier in carriers_for(settings)
            ],
            shipping_carrier=quote.shipping_carrier,
            shipping_destination=quote.shipping_destination,
            shipping_cost=quote.shipping_cost,
            shipping_cost_options=[
                {
                    "code": cost,
                    "label": _("📮 На почте по тарифу перевозчика")
                    if cost == Order.ShippingCost.CARRIER
                    else _("📦 В заказе: {fixed_label}", fixed_label=terms.fixed_label()),
                }
                for cost in quote.shipping_cost_options
            ],
        )
    return data


def _zones_map(settings, terms) -> dict:
    origin = (
        [float(settings.delivery_origin_latitude), float(settings.delivery_origin_longitude)]
        if settings.delivery_origin_latitude is not None else None
    )
    return {"origin": origin, "rings": [float(zone.radius_km) for zone in terms.zones]}


def _time_choice(partner, options) -> dict:
    """«Как можно скорее» and the times by day (PQ-063), codes as in the bot."""

    return {
        "asap": options.asap,
        "days": [
            {
                "code": f"{day:%y%m%d}",
                "label": day_label(partner, day),
                "times": [
                    {"code": slot_code(partner, moment), "label": f"{moment:%H:%M}"}
                    for moment in moments
                ],
            }
            for day, moments in options.days
        ],
    }


@guest_api("POST")
def details_view(request, guest: GuestRequest, body: dict) -> dict:
    """The guest's phone and where the order goes; saved as in the bot."""

    partner_id, telegram_id = guest.venue().id, guest.telegram_id
    channel = _remote_channel(guest)
    save_guest_phone(partner_id=partner_id, telegram_id=telegram_id, phone=_text(body, "phone"))
    if channel == Order.Channel.DELIVERY:
        save_guest_delivery_address(
            partner_id=partner_id, telegram_id=telegram_id, address=_text(body, "address")
        )
        # A new address drops the old point: the page sends the point again.
        if body.get("latitude") is not None and body.get("longitude") is not None:
            save_guest_delivery_location(
                partner_id=partner_id, telegram_id=telegram_id,
                latitude=body.get("latitude"), longitude=body.get("longitude"),
            )
    if channel == Order.Channel.SHIPPING:
        save_guest_shipping_carrier(
            partner_id=partner_id, telegram_id=telegram_id, carrier=_text(body, "carrier")
        )
        save_guest_shipping_destination(
            partner_id=partner_id, telegram_id=telegram_id, text=_text(body, "destination")
        )
    return {"ok": True}


@guest_api("POST")
def location_view(request, guest: GuestRequest, body: dict) -> dict:
    """The delivery point put on the map (PQ-063): saved at once, so the
    page shows the zone's price."""

    if _remote_channel(guest) != Order.Channel.DELIVERY:
        raise WebAppDenied(400, N_("Точка на карте нужна только для доставки."))
    save_guest_delivery_location(
        partner_id=guest.venue().id, telegram_id=guest.telegram_id,
        latitude=body.get("latitude"), longitude=body.get("longitude"),
    )
    return {"ok": True}


def _amount(body: dict, key: str) -> Decimal:
    try:
        return Decimal(str(body.get(key, "")))
    except InvalidOperation as exc:
        raise WebAppDenied(400, N_("Проверьте сумму ещё раз.")) from exc


def _placed_text(order: Order, to_pay: Decimal) -> str:
    """What the bot says after placing (``bot/handlers/remote_checkout.py``)."""

    title = _(CHANNEL_TITLES[order.channel])
    time_label = requested_time_label(order)
    if order.channel == Order.Channel.DELIVERY:
        time_label = f"{time_label}, {order.delivery_address}"
    if order.channel == Order.Channel.SHIPPING:
        time_label = f"{order.get_shipping_carrier_display()}, {order.shipping_destination}"
    work = _("собирать") if order.channel == Order.Channel.SHIPPING else _("готовить")
    if to_pay > 0 and order.payment_timing == ON_RECEIPT:
        how = (
            _("наложенным платежом на почте")
            if order.channel == Order.Channel.SHIPPING
            else _("при получении")
        )
        return _(
            "Заказ #{public_id} ({title}) оформлен ({time_label}). Оплата {how}: "
            "{to_pay} грн. Пришлём сообщение, когда начнём {work}.",
            public_id=order.public_id, title=title, time_label=time_label, how=how,
            to_pay=to_pay, work=work,
        )
    if to_pay <= 0:
        return _(
            "Заказ #{public_id} ({title}) оформлен и оплачен бонусами ({time_label}). "
            "Заведение скоро возьмёт его в работу.",
            public_id=order.public_id, title=title, time_label=time_label,
        )
    return _(
        "Заказ #{public_id} ({title}) оформлен ({time_label}). Как только "
        "заведение подтвердит оплату, начнём {work} — пришлём сообщение.",
        public_id=order.public_id, title=title, time_label=time_label, work=work,
    )


@guest_api("POST")
def place_view(request, guest: GuestRequest, body: dict) -> dict:
    partner = guest.venue()
    channel = _remote_channel(guest)
    if channel == Order.Channel.TABLE:
        order = checkout_active_cart_for_telegram_user(
            partner_id=partner.id, telegram_id=guest.telegram_id
        )
        return {
            "order": order.public_id,
            "text": _(
                "Заказ #{public_id} принят: {total} грн. Статус — «{status}».",
                public_id=order.public_id, total=order.total_amount,
                status=order.get_status_display(),
            ),
        }
    if channel not in REMOTE_CHANNELS:
        raise WebAppDenied(400, N_("Этот способ заказа пока недоступен."))
    expected_to_pay = _amount(body, "expected_to_pay")
    order = place_remote_order(
        partner_id=partner.id,
        telegram_id=guest.telegram_id,
        slot=_text(body, "slot"),
        use_bonuses=_yes(body.get("use_bonuses")),
        expected_total=_amount(body, "expected_total"),
        expected_to_pay=expected_to_pay,
        channel=channel,
        payment=_text(body, "payment") or PREPAID,
        shipping_cost=_text(body, "shipping_cost"),
    )
    return {"order": order.public_id, "text": _placed_text(order, expected_to_pay)}
