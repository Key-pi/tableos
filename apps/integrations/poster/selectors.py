"""What of the menu belongs to Poster now (PQ-058, step 3), and what the
register takes (step 7).

The menu's Admin asks ``poster_fields`` for a row and shows those fields
read only: the venue works with Poster and the row came from it. Disconnected
— everything is Botera's again. The list follows ``menu_sync`` — what it
writes; the stop list («В наличии» of an item, «Показывать» of a category) is
not in it: Botera may hide what Poster sells (``PosterRef.hidden_in_poster``).

Step 7: the menu, the cart and checkout read here what the register takes —
pickup and delivery while Poster works (``register_takes``), and whether
Botera's own items and add-ons are hidden there (``own_menu_hidden``, the
venue's «Меню в боте»); the «Новый заказ» message — whether the order will go
to the register (``goes_to_register``); staff screens and services — whether
the register holds an order (``register_holds``): then accepting,
cancelling, the money and completing are the register's (owner 2026-11-21),
and the transfer of a prepaid order is confirmed there (v2, PQ-061).
Only Poster's own tables (and the order's lines) are read: no request to
Poster, nothing of billing's or orders' services is imported.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from django.db.models import Exists, OuterRef
from django.utils import timezone

from apps.integrations.poster.models import (
    PosterConnection,
    PosterGuestDiscount,
    PosterOrderPush,
    PosterRef,
)

POSTER_FIELDS = {
    "menu.menucategory": ("name", "parent"),
    "menu.menuitem": ("category", "name", "price", "image_url"),
    "menu.menuitemvariant": ("name", "price", "is_available"),
    "menu.modifiergroup": ("name", "min_choices", "max_choices", "is_active", "items",
                           "categories"),
    "menu.modifier": ("name", "price", "is_available"),
    # Halls and tables from Poster (v3.1, ``floor_sync``): the plan is Poster's,
    # the number (the key of the QR code), seats and QR are Botera's.
    "tables.hall": ("name", "sort_order", "width", "height"),
    "tables.table": ("name", "hall", "plan_x", "plan_y", "plan_w", "plan_h", "shape"),
}
KINDS = {
    "menu.menucategory": PosterRef.Kind.CATEGORY,
    "menu.menuitem": PosterRef.Kind.PRODUCT,
    "menu.menuitemvariant": PosterRef.Kind.VARIANT,
    "menu.modifiergroup": PosterRef.Kind.MODIFIER_GROUP,
    "menu.modifier": PosterRef.Kind.MODIFIER,
    "tables.hall": PosterRef.Kind.HALL,
    "tables.table": PosterRef.Kind.TABLE,
}
_CACHE = "_poster_fields"
# What goes to the register in v1 (owner 2026-11-20): pickup and delivery,
# ``orders.py:SERVICE_MODES``.
REGISTER_CHANNELS = frozenset({"pickup", "delivery"})
# Where Botera's own items, sizes and add-ons may be hidden: the register's
# channels by «Меню в боте» (step 7), and a table of the venue's Poster always
# (v3.5, owner 2026-12-09: the money of a table is taken only at the
# register — an own item would keep its order in Botera).
TABLE_CHANNEL = "table"
OWN_MENU_CHANNELS = REGISTER_CHANNELS | {TABLE_CHANNEL}
# The guest's Poster discount (PQ-061, owner 2026-12-08; ``loyalty.py``): a
# phone is the same by its last nine digits («0…» and «+380…»); when Poster
# does not answer, what it said within a day still counts.
MATCH_DIGITS = 9
LAST_KNOWN = timedelta(days=1)


def _working(partner_id):
    return PosterConnection.objects.filter(
        partner_id=partner_id, status=PosterConnection.Status.ACTIVE,
    )


def poster_menu_on(partner_id) -> bool:
    return _working(partner_id).exists()


def register_takes(partner_id, channel) -> bool:
    """Orders of this channel go to the venue's Poster: no bonuses; a
    transfer in advance goes there paid (v2, PQ-061)."""

    return channel in REGISTER_CHANNELS and _working(partner_id).exists()


def own_menu_hidden(partner_id, channel) -> bool:
    """«Только меню Poster»: Botera's own items and add-ons are not sold in
    this channel — the register would not take them. At a table — whenever
    the venue's tables come from its Poster (v3.5), whatever «Меню в боте»
    says for pickup; the venue's own tables too."""

    if channel == TABLE_CHANNEL:
        return poster_tables_on(partner_id)
    return channel in REGISTER_CHANNELS and _working(partner_id).filter(
        menu_mode=PosterConnection.MenuMode.POSTER,
    ).exists()


def poster_tables_on(partner_id) -> bool:
    """The venue's Poster works and its tables come from there (v3.1)."""

    return _working(partner_id).exists() and PosterRef.objects.filter(
        partner_id=partner_id, kind=PosterRef.Kind.TABLE, removed_in_poster=False,
    ).exists()


def table_register_accept(order) -> str | None:
    """How an order at a table comes to the register (v3.3: «ждёт
    „Прийняти“» or «сразу в чек», ``PosterConnection.table_accept``), None when
    it will not go there: Poster off, the table not Poster's, no waiter, a
    line not from Poster — what ``orders.py:build_table_order`` refuses."""

    if order.channel != TABLE_CHANNEL or order.table_id is None:
        return None
    connection = _working(order.partner_id).first()
    if connection is None or table_waiter(connection) is None:
        return None
    if not PosterRef.objects.filter(
        partner_id=order.partner_id, kind=PosterRef.Kind.TABLE, object_id=order.table_id,
        removed_in_poster=False,
    ).exists():
        return None
    lines = list(order.items.all())
    if not lines or not _all_linked(order.partner_id, lines):
        return None
    return connection.table_accept


def linked_ids(partner_id, model, object_ids) -> set:
    """Which of these rows of ``model`` came from Poster (removed there or not,
    as ``orders.py`` sends them)."""

    return set(PosterRef.objects.filter(
        partner_id=partner_id, kind=KINDS[model._meta.label_lower],
        object_id__in=list(object_ids),
    ).values_list("object_id", flat=True))


def no_discount_items(partner_id, item_ids) -> set:
    """Which of these menu items are «без скидки» in the venue's Poster: the
    register gives them no client discount (PQ-061, owner 2026-12-08)."""

    return set(PosterRef.objects.filter(
        partner_id=partner_id, kind=PosterRef.Kind.PRODUCT, object_id__in=list(item_ids),
        no_discount=True,
    ).values_list("object_id", flat=True))


def only_linked(queryset):
    """The rows of the queryset that came from Poster."""

    kind = KINDS[queryset.model._meta.label_lower]
    return queryset.filter(Exists(PosterRef.objects.filter(
        partner_id=OuterRef("partner_id"), kind=kind, object_id=OuterRef("pk"),
    )))


def poster_fields(obj) -> tuple[str, ...]:
    """The fields of this catalog row (or hall, or table) that Poster owns now
    (none for a new row, a row of Botera's own or a venue without Poster)."""

    if obj is None or getattr(obj, "pk", None) is None:
        return ()
    label = obj._meta.label_lower
    if label not in KINDS:
        return ()
    if _CACHE not in obj.__dict__:
        linked = poster_menu_on(obj.partner_id) and PosterRef.objects.filter(
            partner_id=obj.partner_id, kind=KINDS[label], object_id=obj.pk,
        ).exists()
        fields = POSTER_FIELDS[label] if linked else ()
        if linked and label == "menu.menuitem" and _working(obj.partner_id).filter(
            hide_out_of_stock=True,
        ).exists():
            fields = (*fields, "track_stock")  # Poster's stock wins (owner 2026-12-10)
        obj.__dict__[_CACHE] = fields
    return obj.__dict__[_CACHE]


def poster_recipe(item) -> list[dict]:
    """A menu item's tech card in Poster (warehouse step 7), read with the
    menu: what one portion takes; nothing for Botera's own item or a venue
    without Poster."""

    if item is None or getattr(item, "pk", None) is None or not poster_menu_on(item.partner_id):
        return []
    ref = PosterRef.objects.filter(
        partner_id=item.partner_id, kind=PosterRef.Kind.PRODUCT, object_id=item.pk,
    ).only("recipe").first()
    return list(ref.recipe) if ref is not None else []


def table_waiter(connection: PosterConnection) -> tuple[int, str] | None:
    """The waiter Poster gets with a table's order (v3.2): the one chosen in
    Admin, otherwise the one who connected Poster."""

    if connection.table_waiter_id:
        return connection.table_waiter_id, connection.table_waiter_name
    if connection.poster_user_id:
        return connection.poster_user_id, connection.poster_user_name
    return None


def poster_floor(partner_id) -> tuple[set, set]:
    """The ids of the venue's halls and tables that come from its Poster now
    (v3.1): their plan is arranged in Poster, not in Botera."""

    if not poster_menu_on(partner_id):
        return set(), set()
    refs = PosterRef.objects.filter(
        partner_id=partner_id, kind__in=PosterRef.FLOOR_KINDS, removed_in_poster=False,
    ).values_list("kind", "object_id")
    halls, tables = set(), set()
    for kind, object_id in refs:
        (halls if kind == PosterRef.Kind.HALL else tables).add(object_id)
    return halls, tables


def with_poster_mark(queryset):
    """The rows annotated ``from_poster`` — linked to Poster (removed there
    or not): the menu's lists show which rows go to the register."""

    kind = KINDS[queryset.model._meta.label_lower]
    return queryset.annotate(from_poster=Exists(PosterRef.objects.filter(
        partner_id=OuterRef("partner_id"), kind=kind, object_id=OuterRef("pk"),
    )))


def goes_to_register(order) -> bool:
    """The order will be sent to the register: its channel goes there and
    every line, variant and add-on came from Poster (what ``orders.py``
    sends; bonuses are not offered there since step 7)."""

    return lines_go_to_register(order.partner_id, order.channel, order.items.all())


def lines_go_to_register(partner_id, channel, lines) -> bool:
    """``goes_to_register`` for lines not ordered yet — the cart's (anything
    with ``menu_item_id``, ``variant_id`` and ``modifiers``); a delivery fee
    line is not a product."""

    if not register_takes(partner_id, channel):
        return False
    from apps.orders.models import OrderItem

    lines = [line for line in lines
             if getattr(line, "kind", OrderItem.Kind.ITEM) != OrderItem.Kind.DELIVERY_FEE]
    if not lines:
        return False
    return _all_linked(partner_id, lines)


def _all_linked(partner_id, lines) -> bool:
    from apps.menu.models import MenuItem, MenuItemVariant, Modifier

    items = {line.menu_item_id for line in lines}
    variants = {line.variant_id for line in lines if line.variant_id}
    modifiers = {_hex(row.get("id")) for line in lines for row in line.modifiers or []}
    return (
        linked_ids(partner_id, MenuItem, items) == items
        and linked_ids(partner_id, MenuItemVariant, variants) == variants
        and {value.hex for value in linked_ids(partner_id, Modifier, modifiers - {""})}
        == modifiers
    )


def phone_digits(value) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


@dataclass(frozen=True)
class ClientDiscount:
    """What the register will give the guest (PQ-061, owner 2026-12-08)."""

    percent: Decimal
    checked: bool  # False: nothing known for a day — the guest is told
    no_discount: frozenset  # menu items «без скидки» in Poster
    client_id: int | None = None  # the guest's Poster card


def client_discount(*, partner_id, channel, guest, lines, now=None) -> ClientDiscount | None:
    """The guest's Poster discount for an order of these lines, as
    ``loyalty.py`` last found it; None when the order will not go to the
    register (channel, Poster off, Botera's own items) or the guest has no
    phone. Only Poster's tables: ``loyalty.py`` asks Poster before."""

    now = now or timezone.now()
    lines = list(lines)
    phone = phone_digits(getattr(guest, "phone", ""))
    if (guest is None or guest.partner_id != partner_id or len(phone) < MATCH_DIGITS
            or not lines_go_to_register(partner_id, channel, lines)):
        return None
    no_discount = frozenset(no_discount_items(
        partner_id, {line.menu_item_id for line in lines if line.menu_item_id},
    ))
    known = PosterGuestDiscount.objects.filter(
        partner_id=partner_id, guest_id=guest.pk, phone=phone,
        account__in=_working(partner_id).values("account"),
        checked_at__gt=now - LAST_KNOWN,
    ).first()
    if known is None:
        return ClientDiscount(Decimal("0.00"), False, no_discount)
    return ClientDiscount(known.percent, True, no_discount, known.poster_client_id)


def _hex(value) -> str:
    try:
        return uuid.UUID(str(value)).hex
    except (TypeError, ValueError):
        return ""


def register_holds(order) -> bool:
    """The register holds the order now: it went (or goes) to the venue's
    working Poster — accepting, cancelling, the money and completing are done
    there; Botera's staff only say «Готово» and «В пути». A push that failed,
    Poster disconnected, or the register done with it — its check deleted or
    rejected (PQ-061) — the order is Botera's again."""

    if HELD in order.__dict__:  # ``with_register_mark``
        return bool(order.__dict__[HELD])
    if getattr(order, "pk", None) is None:  # not saved (or a stand-in)
        return False
    return _held_pushes().filter(order_id=order.pk, partner_id=order.partner_id).exists()


def sent_to_register(order) -> bool:
    """The register got the order (its push was sent), whether it holds it
    still or not: a prepaid order canceled then was the register's call
    (v2, PQ-061) — the guest is told the venue returns the money."""

    return PosterOrderPush.objects.filter(
        order_id=order.pk, partner_id=order.partner_id, status=PosterOrderPush.Status.SENT,
    ).exists()


def register_holds_any(order_ids) -> bool:
    """``register_holds`` for any of these orders (a bill's orders)."""

    ids = [order_id for order_id in order_ids if order_id]
    return bool(ids) and _held_pushes().filter(order_id__in=ids).exists()


HELD = "poster_held"
# What the register says when it is done with an order (``statuses.py``): the
# check deleted or rejected, the online order rejected.
CHECK_REMOVED, CHECK_REJECTED, ONLINE_REJECTED = 3, 4, 7


def _held_pushes():
    # An order at a table too (v3.4): the register takes its money.
    return PosterOrderPush.objects.exclude(status=PosterOrderPush.Status.FAILED).exclude(
        check_status__in=(CHECK_REMOVED, CHECK_REJECTED),
    ).exclude(poster_status=ONLINE_REJECTED).filter(
        Exists(PosterConnection.objects.filter(
            partner_id=OuterRef("partner_id"), status=PosterConnection.Status.ACTIVE,
        )),
    )


def with_register_mark(queryset):
    """Orders annotated for ``register_holds`` — a whole list in one query
    (Admin's list, the staff's open orders)."""

    return queryset.annotate(**{HELD: Exists(_held_pushes().filter(
        order_id=OuterRef("pk"), partner_id=OuterRef("partner_id"),
    ))})
