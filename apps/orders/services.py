from collections.abc import Callable
from decimal import Decimal
from uuid import UUID

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.billing.models import BillItem
from apps.employees.models import EmployeeProfile
from apps.employees.timesheet import only_on_shift
from apps.integrations.poster.selectors import register_holds, table_register_accept
from apps.menu.catalog import first_not_on_sale, not_sold_in
from apps.menu.models import MenuItem, MenuItemVariant
from apps.menu.options import ChoiceError, catalog_choices, needs_choice, resolve_choice
from apps.menu.stock import StockError, check_room, release_order, reserve_for_order
from apps.menu.translations import line_name_in, line_names_in
from apps.notifications.models import StaffNotification
from apps.notifications.services import deliver_staff_notification, send_guest_order_status_update
from apps.orders.models import Cart, CartItem, Order, OrderItem, OrderStatusHistory
from apps.orders.signals import announce_table_order
from apps.partners.languages import speaking_to_employee
from apps.partners.models import PartnerBotSettings
from apps.tables.models import TableSession
from apps.tables.services import get_active_table_session
from apps.users.models import GuestProfile, User
from core.i18n import N_, _


class OrderFlowError(Exception):
    """Raised when an order cannot be created under current business rules."""


ORDER_STATUS_TRANSITIONS: dict[str, set[str]] = {
    # Keep transitions explicit so staff flows stay predictable and auditable.
    Order.Status.NEW: {Order.Status.ACCEPTED, Order.Status.CANCELED},
    Order.Status.ACCEPTED: {Order.Status.PREPARING, Order.Status.READY, Order.Status.CANCELED},
    Order.Status.PREPARING: {Order.Status.READY, Order.Status.CANCELED},
    Order.Status.READY: {Order.Status.DELIVERING, Order.Status.COMPLETED, Order.Status.CANCELED},
    Order.Status.DELIVERING: {Order.Status.COMPLETED, Order.Status.CANCELED},
    Order.Status.COMPLETED: set(),
    Order.Status.CANCELED: set(),
}


# PQ-029: a guest may confirm receipt from any non-final status, including
# `new`, because staff may not update orders in time during rush hours. This is
# the only guest-initiated transition; staff transitions use the table above.
GUEST_RECEIPT_CONFIRMABLE_STATUSES: frozenset[str] = frozenset(
    {
        Order.Status.NEW,
        Order.Status.ACCEPTED,
        Order.Status.PREPARING,
        Order.Status.READY,
        Order.Status.DELIVERING,
    }
)


def can_guest_confirm_receipt(order: Order) -> bool:
    """Return whether the guest may mark this order as received."""

    return order.status in GUEST_RECEIPT_CONFIRMABLE_STATUSES


def get_available_next_statuses(current_status: str) -> list[str]:
    """Return allowed next statuses in a stable order for UI consumers."""

    ordered_statuses = [
        Order.Status.ACCEPTED,
        Order.Status.PREPARING,
        Order.Status.READY,
        Order.Status.DELIVERING,
        Order.Status.COMPLETED,
        Order.Status.CANCELED,
    ]
    allowed = ORDER_STATUS_TRANSITIONS[current_status]
    return [status for status in ordered_statuses if status in allowed]


# An order the venue's register holds (Poster, PQ-058 step 7, owner
# 2026-11-21): staff only tell the guest it is ready or on the way — the
# register accepts, cancels, takes the money and completes it (statuses.py,
# without an employee).
REGISTER_STAFF_STATUSES = frozenset(
    {Order.Status.PREPARING, Order.Status.READY, Order.Status.DELIVERING}
)
REGISTER_HOLDS_MESSAGE = N_(
    "Этот заказ ведёт касса Poster: принимают, отменяют, оплачивают и закрывают его там."
)


def staff_statuses_for(order: Order) -> list[str]:
    """``get_available_staff_actions`` of this order, without what the
    register does when it holds the order."""

    statuses = get_available_staff_actions(order.status, channel=order.channel)
    if register_holds(order):
        return [status for status in statuses if status in REGISTER_STAFF_STATUSES]
    return statuses


def get_available_staff_actions(current_status: str, channel: str | None = None) -> list[str]:
    """Return compact operational actions for staff-facing bot screens.

    Delivery (PQ-032) adds a step: a ready order goes «в пути» first, then
    «доставлено».
    """

    if current_status == Order.Status.NEW:
        return [Order.Status.ACCEPTED, Order.Status.CANCELED]
    if current_status in {Order.Status.ACCEPTED, Order.Status.PREPARING}:
        return [Order.Status.READY, Order.Status.CANCELED]
    if (
        channel in {Order.Channel.DELIVERY, Order.Channel.SHIPPING}
        and current_status == Order.Status.READY
    ):
        # Shipping (PQ-034): «Отправлен» asks for the ТТН first (staff bot).
        return [Order.Status.DELIVERING, Order.Status.CANCELED]
    if current_status in {Order.Status.READY, Order.Status.DELIVERING}:
        return [Order.Status.COMPLETED, Order.Status.CANCELED]
    return []


def is_order_paid(order: Order) -> bool:
    """Return whether the order already has a recorded settlement."""

    return order.paid_at is not None


def is_order_received(order: Order) -> bool:
    """Return whether the guest already confirmed receiving the order."""

    return order.received_at is not None or order.status == Order.Status.COMPLETED


def is_order_final(order: Order) -> bool:
    """Return whether the order is both received and paid."""

    return (
        order.status != Order.Status.CANCELED
        and is_order_paid(order)
        and is_order_received(order)
    )


def parse_order_input(raw_value: str) -> list[tuple[str, int]]:
    entries: list[tuple[str, int]] = []
    chunks = [chunk.strip() for chunk in raw_value.split(",") if chunk.strip()]
    if not chunks:
        raise OrderFlowError(
            _("Укажите позиции в формате `code x qty`, например: `a1b2c3d4x2,e5f6a7b8x1`.")
        )

    for chunk in chunks:
        normalized = chunk.replace(" ", "")
        parts = normalized.split("x", 1)
        item_code = parts[0].strip()
        if not item_code:
            raise OrderFlowError(_("Не удалось распознать позицию `{chunk}`.", chunk=chunk))

        quantity = 1
        if len(parts) == 2 and parts[1]:
            try:
                quantity = int(parts[1])
            except ValueError as exc:
                raise OrderFlowError(_(
                    "Некорректное количество в `{chunk}`.",
                    chunk=chunk,
                )) from exc

        if quantity <= 0:
            raise OrderFlowError(_("Количество должно быть больше нуля."))

        entries.append((item_code, quantity))

    return entries


def create_order_from_session(
    *,
    partner_id,
    table_session: TableSession,
    items: list[dict],
    comment: str = "",
) -> Order:
    return create_order(
        partner_id=partner_id,
        guest=table_session.guest,
        table=table_session.table,
        table_session=table_session,
        items=items,
        comment=comment,
    )


def _validate_order_tenant_context(
    *,
    partner_id,
    guest,
    table,
    table_session: TableSession | None,
    items: list[dict],
) -> None:
    partner_scope_id = str(partner_id)
    if str(guest.partner_id) != partner_scope_id:
        raise OrderFlowError(_("Гость заказа относится к другому заведению."))

    if table_session is not None:
        if str(table_session.partner_id) != partner_scope_id:
            raise OrderFlowError(_("Сессия заказа относится к другому заведению."))
        if table_session.guest_id != guest.id:
            raise OrderFlowError(_("Гость заказа не совпадает с гостем активной сессии."))
        if table is not None and table_session.table_id != table.id:
            raise OrderFlowError(_("Стол заказа не совпадает со столом активной сессии."))

    if table is not None and str(table.partner_id) != partner_scope_id:
        raise OrderFlowError(_("Стол заказа относится к другому заведению."))

    menu_item_ids = {item_payload["menu_item_id"] for item_payload in items}
    if MenuItem.objects.filter(partner_id=partner_id, id__in=menu_item_ids).count() != len(
        menu_item_ids
    ):
        raise OrderFlowError(_("Позиция заказа относится к другому заведению."))
    # A variant is of its own item (catalog step 2).
    wanted = {
        str(item_payload["variant_id"]): str(item_payload["menu_item_id"])
        for item_payload in items
        if item_payload.get("variant_id")
    }
    if wanted:
        found = {
            str(variant_id): str(item_id)
            for variant_id, item_id in MenuItemVariant.objects.filter(
                id__in=list(wanted)
            ).values_list("id", "item_id")
        }
        if found != wanted:
            raise OrderFlowError(_("Вариант не относится к этой позиции."))


@transaction.atomic
def create_order(
    *,
    partner_id,
    guest,
    items: list[dict],
    table=None,
    table_session: TableSession | None = None,
    comment: str = "",
    channel: str = Order.Channel.TABLE,
    requested_for=None,
    notify_staff: bool = True,
    delivery_address: str = "",
    delivery_latitude=None,
    delivery_longitude=None,
    delivery_fee: Decimal | str | None = None,
    payment_timing: str = "",
    shipping_carrier: str = "",
    shipping_destination: str = "",
    shipping_cost: str = "",
    served_by: EmployeeProfile | None = None,
) -> Order:
    """``served_by`` — the seller of a sale at the counter (PQ-054): such an
    order is handed over at once, so it is created completed and theirs."""

    if not items:
        raise OrderFlowError(_("Нельзя создать заказ без позиций."))
    is_counter = channel == Order.Channel.COUNTER
    if is_counter != (served_by is not None):
        raise OrderFlowError(_("Продажу на кассе проводит продавец."))
    if payment_timing and payment_timing not in Order.PaymentTiming.values:
        raise OrderFlowError(_("Неизвестный способ оплаты заказа."))
    if bool(payment_timing) != (channel in Order.REMOTE_CHANNELS):
        raise OrderFlowError(_("Когда платить, выбирают только в заказах навынос."))
    if channel not in Order.Channel.values:
        raise OrderFlowError(_("Неизвестный способ получения заказа."))
    if channel != Order.Channel.TABLE and (table is not None or table_session is not None):
        raise OrderFlowError(_("Заказ навынос не привязывается к столу."))
    if channel == Order.Channel.TABLE and requested_for is not None:
        raise OrderFlowError(_("Время получения указывается только для заказов навынос."))
    is_delivery = channel == Order.Channel.DELIVERY
    is_shipping = channel == Order.Channel.SHIPPING
    if is_delivery and not delivery_address.strip():
        raise OrderFlowError(_("Для доставки нужен адрес."))
    if not is_delivery and (delivery_address or delivery_latitude is not None):
        raise OrderFlowError(_("Адрес доставки бывает только у доставки."))
    if delivery_fee is not None and not (is_delivery or is_shipping):
        raise OrderFlowError(_("Стоимость доставки бывает только у доставки и отправки."))
    if is_shipping and not (
        shipping_carrier in Order.Carrier.values
        and shipping_destination.strip()
        and shipping_cost in Order.ShippingCost.values
    ):
        raise OrderFlowError(_("Для отправки нужны служба, получатель и вариант пересылки."))
    if not is_shipping and (shipping_carrier or shipping_destination or shipping_cost):
        raise OrderFlowError(_("Служба и получатель бывают только у отправки."))
    if table_session is not None:
        if table is None:
            table = table_session.table
    _validate_order_tenant_context(
        partner_id=partner_id,
        guest=guest,
        table=table,
        table_session=table_session,
        items=items,
    )

    order = Order.objects.create(
        partner_id=partner_id,
        guest=guest,
        table=table,
        table_session=table_session,
        comment=comment,
        channel=channel,
        requested_for=requested_for,
        delivery_address=delivery_address.strip(),
        delivery_latitude=delivery_latitude,
        delivery_longitude=delivery_longitude,
        payment_timing=payment_timing,
        shipping_carrier=shipping_carrier,
        shipping_destination=shipping_destination.strip(),
        shipping_cost=shipping_cost,
        **(
            {
                "status": Order.Status.COMPLETED,
                "assigned_employee": served_by,
                "accepted_at": timezone.now(),
                "received_at": timezone.now(),
            }
            if is_counter
            else {}
        ),
    )

    subtotal = Decimal("0.00")
    for item_payload in items:
        quantity = item_payload["quantity"]
        unit_price = Decimal(item_payload["unit_price"]).quantize(Decimal("0.01"))
        subtotal += unit_price * quantity
        OrderItem.objects.create(
            partner_id=partner_id,
            order=order,
            menu_item_id=item_payload["menu_item_id"],
            item_name=item_payload["item_name"],
            unit_price=unit_price,
            quantity=quantity,
            comment=item_payload.get("comment", ""),
            variant_id=item_payload.get("variant_id"),
            modifiers=item_payload.get("modifiers") or [],
        )
    fee = Decimal(delivery_fee or 0).quantize(Decimal("0.01"))
    if fee < 0:
        raise OrderFlowError(_("Стоимость доставки не может быть отрицательной."))
    if fee > 0:
        # The fee is an ordinary order line (PQ-032; postage by post, PQ-034),
        # so bills, bonuses and reports treat it like any other line.
        subtotal += fee
        OrderItem.objects.create(
            partner_id=partner_id,
            order=order,
            kind=OrderItem.Kind.DELIVERY_FEE,
            menu_item=None,
            item_name=_("Пересылка") if is_shipping else _("Доставка"),
            unit_price=fee,
            quantity=1,
        )

    # Stock (catalog step 3): the order takes its goods now; not enough of
    # something stops the whole checkout (a sale at the counter may go below
    # zero: the goods are in the seller's hands).
    try:
        reserve_for_order(order)
    except StockError as exc:
        raise OrderFlowError(str(exc)) from exc

    order.subtotal_amount = subtotal
    order.total_amount = subtotal
    order.save(update_fields=["subtotal_amount", "total_amount", "updated_at"])

    OrderStatusHistory.objects.create(
        partner_id=partner_id,
        order=order,
        from_status="",
        to_status=order.status,
        note="Order created",
    )
    if notify_staff:
        _create_staff_notifications_for_order_created(
            order, note=_table_register_note(order) if channel == Order.Channel.TABLE else None,
        )
    if channel == Order.Channel.TABLE:
        # The register of the venue may take it (Poster, v3.3) — after the commit.
        order_id = order.pk
        transaction.on_commit(lambda: announce_table_order(order_id))
    return order


def _table_register_note(order: Order) -> Callable[[], str] | None:
    """The line of «Новый заказ» for an order at a table that goes to the
    venue's Poster (v3.5): where to accept it, that the money is the
    register's."""

    from apps.integrations.poster.models import PosterConnection

    accept = table_register_accept(order)
    if accept is None:
        return None
    if accept == PosterConnection.TableAccept.AUTO:
        return lambda: _("Заказ сразу в чеке стола на кассе Poster: счёт и оплата — на кассе.")
    return lambda: _(
        "Заказ уходит на кассу Poster — примите его там («Прийняти»): счёт и оплата — на кассе."
    )


def notify_staff_about_new_order(order: Order, *, note: Callable[[], str] | None = None) -> None:
    """Notify staff about a created order; callers that build the order in
    several steps (pickup) call this once the order is complete.

    ``note`` builds the extra lines; it is called once per employee in their
    language (PQ-040), so it must translate its texts itself.
    """

    _create_staff_notifications_for_order_created(order, note=note)


@transaction.atomic
def transition_order_status(
    *,
    order: Order,
    to_status: str,
    actor_user: User | None = None,
    note: str = "",
    restock: bool = True,
) -> Order:
    """``restock=False`` — a canceled order does not give its goods back
    (a refund decides that itself, apps/billing/services.py:refund_bill_lines)."""

    try:
        order = Order.objects.select_for_update().get(
            id=order.id,
            partner_id=order.partner_id,
        )
    except Order.DoesNotExist as exc:
        raise OrderFlowError(_("Заказ не найден в этом заведении.")) from exc

    allowed_statuses = ORDER_STATUS_TRANSITIONS[order.status]
    if to_status not in allowed_statuses:
        raise OrderFlowError(_(
            "Нельзя перевести заказ из `{status}` в `{to_status}`.",
            status=order.status,
            to_status=to_status,
        ))
    if (
        actor_user is not None
        and to_status not in REGISTER_STAFF_STATUSES
        and register_holds(order)
    ):
        # The register's own changes come without an employee (statuses.py).
        raise OrderFlowError(_(REGISTER_HOLDS_MESSAGE))
    if (
        order.payment_timing == Order.PaymentTiming.PREPAID
        and to_status == Order.Status.ACCEPTED
        and order.paid_at is None
    ):
        # An order paid in advance by transfer (pickup, delivery) goes into
        # work only after the transfer is confirmed
        # (apps/billing/remote_orders.py:confirm_transfer). One paid on
        # receipt is accepted as usual (PQ-033).
        raise OrderFlowError(_("Сначала подтвердите оплату переводом."))
    if (
        order.channel == Order.Channel.SHIPPING
        and to_status == Order.Status.DELIVERING
        and not order.tracking_number
    ):
        # Shipped means the parcel has a ТТН the guest can track
        # (apps/billing/remote_orders.py:mark_order_shipped).
        raise OrderFlowError(_("Сначала введите ТТН отправления."))
    if to_status == Order.Status.CANCELED and BillItem.objects.filter(
        partner_id=order.partner_id,
        order_id=order.id,
        is_active=True,
        # Refunded lines (PQ-037) no longer hold the order.
        refund_line__isnull=True,
    ).exists():
        # Checked after the order lock, so a concurrently created bill is seen.
        raise OrderFlowError(
            _(
                "Заказ уже в счёте. Отменить его можно через карточку счёта (нужно право "
                "изменять счета).",
            )
        )

    from_status = order.status
    responsible_employee = _resolve_actor_employee(order=order, actor_user=actor_user)
    order.status = to_status
    if to_status == Order.Status.ACCEPTED and responsible_employee is not None:
        order.assigned_employee = responsible_employee
        if order.accepted_at is None:
            order.accepted_at = timezone.now()
    update_fields = ["status", "updated_at"]
    if to_status == Order.Status.COMPLETED and order.received_at is None:
        order.received_at = timezone.now()
        update_fields.append("received_at")
    if responsible_employee is not None and to_status == Order.Status.ACCEPTED:
        update_fields.append("assigned_employee")
        if order.accepted_at is not None:
            update_fields.append("accepted_at")
    order.save(update_fields=update_fields)
    if to_status == Order.Status.CANCELED and restock:
        release_order(order, actor_user)  # the goods go back (catalog step 3)

    OrderStatusHistory.objects.create(
        partner_id=order.partner_id,
        order=order,
        from_status=from_status,
        to_status=to_status,
        changed_by=actor_user,
        note=note,
    )
    _create_staff_notifications_for_status_change(
        order=order,
        from_status=from_status,
        to_status=to_status,
        actor_user=actor_user,
    )
    send_guest_order_status_update(
        order=order,
        from_status=from_status,
        to_status=to_status,
    )
    return order


@transaction.atomic
def confirm_order_received_by_guest(
    *,
    partner_id: UUID | str,
    telegram_id: int,
    order_public_id: str,
) -> Order:
    table_session = get_active_table_session(partner_id=partner_id, telegram_id=telegram_id)
    if table_session is not None:
        lookup = {"guest": table_session.guest, "table_session": table_session}
    else:
        # A parcel sent by post (PQ-034) is confirmed by its guest from the
        # «отправлен» message, with no table.
        lookup = {
            "guest__telegram_account__telegram_id": telegram_id,
            "channel": Order.Channel.SHIPPING,
        }

    try:
        order = Order.objects.select_for_update(of=("self",)).get(
            partner_id=partner_id,
            public_id=order_public_id,
            **lookup,
        )
    except Order.DoesNotExist as exc:
        if table_session is None:
            raise OrderFlowError(_(
                "Подтвердить получение можно только с активным столом.",
            )) from exc
        raise OrderFlowError(_("Заказ не найден для этого гостя и стола.")) from exc

    if not can_guest_confirm_receipt(order):
        raise OrderFlowError(_("Этот заказ уже завершён или отменён."))
    return _complete_as_received(order, note="Guest action: confirmed as received.")


def _complete_as_received(order: Order, *, note: str) -> Order:
    """«Завершён» from any non-final status, without an employee (PQ-029);
    ``order`` is locked by the caller."""

    from_status = order.status
    order.status = Order.Status.COMPLETED
    if order.received_at is None:
        order.received_at = timezone.now()
        update_fields = ["status", "received_at", "updated_at"]
    else:
        update_fields = ["status", "updated_at"]
    order.save(update_fields=update_fields)

    OrderStatusHistory.objects.create(
        partner_id=order.partner_id,
        order=order,
        from_status=from_status,
        to_status=order.status,
        note=note,
    )
    _create_staff_notifications_for_status_change(
        order=order,
        from_status=from_status,
        to_status=order.status,
    )
    send_guest_order_status_update(
        order=order,
        from_status=from_status,
        to_status=order.status,
    )
    return order


@transaction.atomic
def complete_order_from_register(*, order: Order, note: str) -> Order:
    """The venue's register closed the order (Poster, PQ-059): «Завершён»
    from any non-final status, as the guest's «Получил(а)» (PQ-029), without
    an employee. A completed or canceled order stays as it is."""

    order = Order.objects.select_for_update(of=("self",)).get(
        id=order.id, partner_id=order.partner_id,
    )
    if not can_guest_confirm_receipt(order):
        return order
    return _complete_as_received(order, note=note)


def _resolve_actor_employee(*, order: Order, actor_user: User | None) -> EmployeeProfile | None:
    if actor_user is None or not actor_user.is_active:
        return None
    try:
        employee = actor_user.employee_profile
    except EmployeeProfile.DoesNotExist:
        return None
    if (
        employee.partner_id != order.partner_id
        or employee.partner_id != actor_user.partner_id
        or not employee.is_active
    ):
        return None
    return employee


# Channels where the guest is not at a table, in the order a cart without a
# table falls back to them, and the setting that turns each one on.
REMOTE_CART_CHANNELS = {
    Order.Channel.PICKUP: "module_pickup_enabled",
    Order.Channel.DELIVERY: "module_delivery_enabled",
    Order.Channel.SHIPPING: "module_shipping_enabled",
}


def _ordering_settings(partner_id) -> PartnerBotSettings | None:
    return PartnerBotSettings.objects.filter(
        partner_id=partner_id,
        module_menu_enabled=True,
        module_orders_enabled=True,
        module_cart_enabled=True,
    ).first()


def _remote_channels_of(settings: PartnerBotSettings | None) -> list[str]:
    if settings is None:
        return []
    return [channel for channel, flag in REMOTE_CART_CHANNELS.items() if getattr(settings, flag)]


def _enabled_remote_channels(partner_id) -> list[str]:
    return _remote_channels_of(_ordering_settings(partner_id))


def _only_way_of_ordering(partner_id) -> str | None:
    """The way of ordering when there is nothing to choose: tables are off and
    exactly one remote channel is on. With tables on, a guest without a table
    may still be about to scan the QR code, so it stays a choice."""

    settings = _ordering_settings(partner_id)
    channels = _remote_channels_of(settings)
    if settings is None or settings.module_tables_enabled or len(channels) != 1:
        return None
    return channels[0]


def _default_remote_channel(partner_id) -> str:
    channels = _enabled_remote_channels(partner_id)
    return channels[0] if channels else Order.Channel.PICKUP


def _resolve_cart_guest(*, partner_id, telegram_id: int):
    """The guest whose cart is used, and their active table session if any.

    At a table the cart belongs to the table session. Without a session a
    cart is allowed only when the venue offers pickup or delivery.
    """

    table_session = get_active_table_session(partner_id=partner_id, telegram_id=telegram_id)
    if table_session is not None:
        return table_session.guest, table_session
    if not _enabled_remote_channels(partner_id):
        raise OrderFlowError(
            _("Заказать можно за столом: отсканируйте QR-код на столе.")
        )
    guest = (
        GuestProfile.objects.select_related("telegram_account")
        .filter(partner_id=partner_id, telegram_account__telegram_id=telegram_id)
        .first()
    )
    if guest is None:
        raise OrderFlowError(_("Сначала нажмите /start, чтобы бот вас узнал."))
    return guest, None


CHANNEL_NAMES = {
    Order.Channel.TABLE: N_("к столу"),
    Order.Channel.PICKUP: N_("на самовывоз"),
    Order.Channel.DELIVERY: N_("на доставку"),
    Order.Channel.SHIPPING: N_("на отправку почтой"),
}
CHANNEL_OFF_MESSAGES = {
    Order.Channel.PICKUP: N_("Самовывоз сейчас отключён."),
    Order.Channel.DELIVERY: N_("Доставка сейчас отключена."),
    Order.Channel.SHIPPING: N_("Отправка почтой сейчас отключена."),
}


def _align_cart_with_session(cart: Cart, table_session: TableSession | None) -> Cart | None:
    """Keep the cart consistent with where the guest is now.

    The cart's channel is the flow the guest chose (``switch_cart_channel``).

    - table channel at a table: a cart of another session is abandoned if it
      has items, otherwise moved to the current session;
    - pickup and delivery: never tied to a session, even while the guest
      sits at a table (they ordered to take away);
    - table channel without a session (the guest left): the cart keeps its
      items and waits for the guest to choose a way again
      (``ordering_channel_for_telegram_user`` is ``None``); when there is only
      one way of ordering left, the cart takes it.
    """

    if cart.channel in REMOTE_CART_CHANNELS:
        if cart.table_session_id is not None:
            cart.table_session = None
            cart.save(update_fields=["table_session", "updated_at"])
        return cart
    if table_session is not None:
        if cart.table_session_id == table_session.id:
            return cart
        if cart.table_session_id is not None and cart.items.exists():
            cart.status = Cart.Status.ABANDONED
            cart.save(update_fields=["status", "updated_at"])
            return None
        cart.table_session = table_session
        cart.save(update_fields=["table_session", "updated_at"])
        return cart
    channel = _only_way_of_ordering(cart.partner_id) or Order.Channel.TABLE
    if cart.table_session_id is not None or cart.channel != channel:
        cart.table_session = None
        cart.channel = channel
        cart.save(update_fields=["table_session", "channel", "updated_at"])
    return cart


def _new_cart_channel(table_session: TableSession | None, partner_id) -> str:
    if table_session is not None:
        return Order.Channel.TABLE
    return _default_remote_channel(partner_id)


@transaction.atomic
def get_or_create_active_cart_for_telegram_user(
    *,
    partner_id: UUID | str,
    telegram_id: int,
) -> Cart:
    guest, table_session = _resolve_cart_guest(partner_id=partner_id, telegram_id=telegram_id)

    def locked_active_cart():
        return (
            Cart.objects.select_for_update()
            .filter(partner_id=partner_id, guest=guest, status=Cart.Status.ACTIVE)
            .order_by("-updated_at")
            .first()
        )

    cart = locked_active_cart()
    if cart is not None:
        cart = _align_cart_with_session(cart, table_session)
        if cart is not None:
            return cart

    try:
        with transaction.atomic():
            return Cart.objects.create(
                partner_id=partner_id,
                guest=guest,
                table_session=table_session,
                channel=_new_cart_channel(table_session, partner_id),
            )
    except IntegrityError:
        cart = locked_active_cart()
        if cart is None:
            raise
        aligned = _align_cart_with_session(cart, table_session)
        if aligned is not None:
            return aligned
        return Cart.objects.create(
            partner_id=partner_id,
            guest=guest,
            table_session=table_session,
            channel=_new_cart_channel(table_session, partner_id),
        )


def _remove_items_not_sold_in(cart: Cart) -> list[str]:
    removed = []
    lines = list(cart.items.select_related("menu_item", "variant"))
    off = not_sold_in((line.menu_item for line in lines), cart.channel)
    for item, name in zip(lines, line_names_in(lines), strict=True):
        menu_item = item.menu_item
        if menu_item.is_available and menu_item.id not in off:
            continue
        removed.append(name)  # the guest reads it (catalog step 4)
        item.delete()
    if removed:
        _refresh_cart_totals(cart)
    return removed


@transaction.atomic
def switch_cart_channel_for_telegram_user(
    *,
    partner_id: UUID | str,
    telegram_id: int,
    channel: str,
) -> tuple[Cart, list[str]]:
    """The guest picks a flow (table, pickup or delivery). Returns the cart
    and the names of items removed because they are not sold in that channel."""

    if channel in REMOTE_CART_CHANNELS and channel not in _enabled_remote_channels(partner_id):
        raise OrderFlowError(_(CHANNEL_OFF_MESSAGES[channel]))
    table_session = get_active_table_session(partner_id=partner_id, telegram_id=telegram_id)
    if channel == Order.Channel.TABLE and table_session is None:
        raise OrderFlowError(_("Сначала отсканируйте QR-код стола."))
    if channel not in CHANNEL_NAMES:
        raise OrderFlowError(_("Этот способ заказа пока недоступен."))
    cart = get_or_create_active_cart_for_telegram_user(
        partner_id=partner_id,
        telegram_id=telegram_id,
    )
    if cart.channel != channel:
        cart.channel = channel
        cart.table_session = table_session if channel == Order.Channel.TABLE else None
        cart.save(update_fields=["channel", "table_session", "updated_at"])
        cart = _align_cart_with_session(cart, table_session) or cart
    removed = _remove_items_not_sold_in(cart)
    return (
        Cart.objects.select_related("table_session__table")
        .prefetch_related("items", "items__menu_item", "items__variant")
        .get(id=cart.id),
        removed,
    )


@transaction.atomic
def add_items_to_cart_for_telegram_user(
    *,
    partner_id: UUID | str,
    telegram_id: int,
    raw_items: str,
) -> Cart:
    cart = get_or_create_active_cart_for_telegram_user(
        partner_id=partner_id,
        telegram_id=telegram_id,
    )
    parsed_entries = parse_order_input(raw_items)
    items_payload = _build_items_payload(partner_id=partner_id, parsed_entries=parsed_entries)
    wanted = list(MenuItem.objects.filter(
        id__in=[payload["menu_item_id"] for payload in items_payload]
    ))
    off = not_sold_in(wanted, cart.channel)
    not_sold = [item.name for item in wanted if item.id in off]
    if not_sold:
        raise OrderFlowError(
            _(
                "Недоступно для заказа {channel_names}: {not_sold}.",
                channel_names=_(CHANNEL_NAMES[cart.channel]),
                not_sold=', '.join(not_sold),
            )
        )
    # By codes there is nowhere to choose a variant or a required add-on.
    menu_items = {payload["menu_item"].id: payload["menu_item"] for payload in items_payload}
    choices = catalog_choices(partner_id, menu_items.values(), channel=cart.channel)
    for menu_item in menu_items.values():
        if needs_choice(menu_item, choices[menu_item.id]):
            raise OrderFlowError(
                _("«{name}»: выберите вариант и добавки в меню.", name=menu_item.name)
            )

    for item_payload in items_payload:
        menu_item = item_payload["menu_item"]
        try:
            check_room(menu_item, None, _in_cart(cart, menu_item, None) + item_payload["quantity"])
        except StockError as exc:
            raise OrderFlowError(str(exc)) from exc
        _add_choice(cart, resolve_choice(menu_item, choices=choices[menu_item.id]),
                    item_payload["quantity"])

    _refresh_cart_totals(cart)
    return Cart.objects.select_related("table_session__table").prefetch_related(
        "items",
        "items__menu_item",
        "items__variant",
    ).get(id=cart.id)


def get_active_cart_for_telegram_user(
    *,
    partner_id: UUID | str,
    telegram_id: int,
) -> Cart | None:
    try:
        guest, table_session = _resolve_cart_guest(
            partner_id=partner_id,
            telegram_id=telegram_id,
        )
    except OrderFlowError:
        return None

    cart = (
        Cart.objects.filter(
            partner_id=partner_id,
            guest=guest,
            status=Cart.Status.ACTIVE,
        )
        .order_by("-updated_at")
        .first()
    )
    if cart is None:
        return None
    if _align_cart_with_session(cart, table_session) is None:
        return None
    return (
        Cart.objects.select_related("table_session__table")
        .prefetch_related("items", "items__menu_item", "items__variant")
        .get(id=cart.id)
    )


CHOOSE_WAY_FIRST = N_("Сначала выберите, как получите заказ.")


def ordering_channel_for_telegram_user(*, partner_id: UUID | str, telegram_id: int) -> str | None:
    """The way of ordering the guest chose (ADR-0009), or ``None`` while they
    have not chosen: then the menu is only for looking.

    The table QR code chooses the table; a button chooses pickup, delivery or
    shipping (``switch_cart_channel_for_telegram_user``). Nothing is chosen
    for the guest, unless there is only one way of ordering at all.
    """

    cart = get_active_cart_for_telegram_user(partner_id=partner_id, telegram_id=telegram_id)
    if cart is not None and (
        cart.channel in REMOTE_CART_CHANNELS or cart.table_session_id is not None
    ):
        return cart.channel
    if get_active_table_session(partner_id=partner_id, telegram_id=telegram_id) is not None:
        return Order.Channel.TABLE
    return _only_way_of_ordering(partner_id)


def _in_cart(cart: Cart, menu_item, variant) -> int:
    """How many of this item (and variant) the cart holds, whatever the add-ons."""

    return sum(
        CartItem.objects.filter(cart=cart, menu_item=menu_item, variant=variant)
        .values_list("quantity", flat=True)
    )


def _add_choice(cart: Cart, choice, quantity: int) -> CartItem:
    """One more of this choice: the same item with the same variant and
    add-ons adds up, another choice is another line (catalog step 2)."""

    line, created = CartItem.objects.get_or_create(
        partner_id=cart.partner_id,
        cart=cart,
        menu_item_id=choice.item.id,
        choice_key=choice.key,
        defaults={
            "item_name": choice.name,
            "unit_price": choice.unit_price,
            "quantity": quantity,
            "variant_id": choice.variant_id,
            "modifiers": choice.snapshot(),
        },
    )
    if not created:
        line.quantity += quantity
        line.unit_price = choice.unit_price
        line.item_name = choice.name
        line.modifiers = choice.snapshot()
        line.save(update_fields=["quantity", "unit_price", "item_name", "modifiers", "updated_at"])
    return line


@transaction.atomic
def add_menu_item_for_telegram_user(
    *,
    partner_id: UUID | str,
    telegram_id: int,
    item_public_id: str,
    variant_id=None,
    modifier_ids=(),
) -> Cart:
    """The guest adds one menu item by its button, in the way they chose,
    with the variant and add-ons they picked (``apps/menu/options.py``)."""

    if ordering_channel_for_telegram_user(partner_id=partner_id, telegram_id=telegram_id) is None:
        raise OrderFlowError(_(CHOOSE_WAY_FIRST))
    cart = get_or_create_active_cart_for_telegram_user(
        partner_id=partner_id,
        telegram_id=telegram_id,
    )
    menu_item = _build_items_payload(
        partner_id=partner_id, parsed_entries=[(item_public_id, 1)]
    )[0]["menu_item"]
    if not_sold_in([menu_item], cart.channel):
        raise OrderFlowError(
            _(
                "Недоступно для заказа {channel_names}: {not_sold}.",
                channel_names=_(CHANNEL_NAMES[cart.channel]),
                not_sold=menu_item.name,
            )
        )
    try:
        choice = resolve_choice(menu_item, variant_id, modifier_ids, channel=cart.channel)
        check_room(menu_item, choice.variant, _in_cart(cart, menu_item, choice.variant) + 1)
    except (ChoiceError, StockError) as exc:
        raise OrderFlowError(str(exc)) from exc
    _add_choice(cart, choice, 1)
    _refresh_cart_totals(cart)
    return Cart.objects.select_related("table_session__table").prefetch_related(
        "items",
        "items__menu_item",
        "items__variant",
    ).get(id=cart.id)


def _cart_line(cart: Cart, *, item_public_id: str = "", line_id: str = "") -> CartItem:
    """A line of this guest's cart: by its own id (a line with a choice), or
    the first line of the item by its code (plain items, old buttons)."""

    lines = cart.items.select_related("menu_item")
    line = None
    if line_id:
        try:
            line = lines.filter(id=UUID(hex=str(line_id))).first()
        except ValueError:
            line = None
    elif item_public_id:
        line = lines.filter(menu_item__public_id=item_public_id).order_by("created_at").first()
    if line is None:
        raise OrderFlowError(_("Эта позиция не найдена в активной корзине."))
    return line


@transaction.atomic
def change_cart_item_quantity_for_telegram_user(
    *,
    partner_id: UUID | str,
    telegram_id: int,
    item_public_id: str = "",
    delta: int,
    line_id: str = "",
) -> Cart:
    if delta == 0:
        raise OrderFlowError(_("Количество должно изменяться хотя бы на 1."))

    cart = get_or_create_active_cart_for_telegram_user(
        partner_id=partner_id,
        telegram_id=telegram_id,
    )
    cart_item = _cart_line(cart, item_public_id=item_public_id, line_id=line_id)

    new_quantity = cart_item.quantity + delta
    if delta > 0:
        try:
            check_room(
                cart_item.menu_item, cart_item.variant,
                _in_cart(cart, cart_item.menu_item, cart_item.variant) + delta,
            )
        except StockError as exc:
            raise OrderFlowError(str(exc)) from exc
    if new_quantity <= 0:
        cart_item.delete()
    else:
        cart_item.quantity = new_quantity
        cart_item.save(update_fields=["quantity", "updated_at"])

    _refresh_cart_totals(cart)
    return Cart.objects.select_related("table_session__table").prefetch_related(
        "items",
        "items__menu_item",
        "items__variant",
    ).get(id=cart.id)


@transaction.atomic
def remove_cart_item_for_telegram_user(
    *,
    partner_id: UUID | str,
    telegram_id: int,
    item_public_id: str = "",
    line_id: str = "",
) -> Cart:
    """Takes a line out by its id, or every line of the item by its code."""

    cart = get_or_create_active_cart_for_telegram_user(
        partner_id=partner_id,
        telegram_id=telegram_id,
    )
    lines = cart.items.filter(partner_id=partner_id)
    if line_id:
        try:
            lines = lines.filter(id=UUID(hex=str(line_id)))
        except ValueError:
            lines = lines.none()
    else:
        lines = lines.filter(menu_item__public_id=item_public_id)
    deleted_count, _details = lines.delete()
    if deleted_count == 0:
        raise OrderFlowError(_("Эта позиция уже отсутствует в корзине."))

    _refresh_cart_totals(cart)
    return Cart.objects.select_related("table_session__table").prefetch_related(
        "items",
        "items__menu_item",
        "items__variant",
    ).get(id=cart.id)


@transaction.atomic
def clear_active_cart_for_telegram_user(
    *,
    partner_id: UUID | str,
    telegram_id: int,
) -> None:
    cart = get_active_cart_for_telegram_user(partner_id=partner_id, telegram_id=telegram_id)
    if cart is None:
        raise OrderFlowError(_("Активная корзина пуста."))
    cart.items.all().delete()
    _refresh_cart_totals(cart)


@transaction.atomic
def checkout_active_cart_for_telegram_user(
    *,
    partner_id: UUID | str,
    telegram_id: int,
    comment: str = "",
) -> Order:
    cart = get_or_create_active_cart_for_telegram_user(
        partner_id=partner_id,
        telegram_id=telegram_id,
    )
    cart_items = list(
        cart.items.select_related(
            "menu_item__partner", "menu_item__category__parent", "variant"
        )
    )
    if not cart_items:
        raise OrderFlowError(_("Корзина пуста. Добавьте позиции перед оформлением."))
    if cart.channel != Order.Channel.TABLE or cart.table_session_id is None:
        raise OrderFlowError(
            _("Корзина собрана не для стола. Оформите самовывоз или отсканируйте QR-код стола.")
        )
    # The cart row is locked now; a session closed meanwhile (staff, or the
    # idle expiry that locks the cart first, PQ-008) takes no more orders.
    if not TableSession.objects.filter(
        id=cart.table_session_id, status=TableSession.Status.ACTIVE
    ).exists():
        raise OrderFlowError(
            _("Сессия за столом закрыта. Отсканируйте QR-код стола ещё раз.")
        )
    # The item's marks; Botera's own items at a table of the venue's Poster (v3.5).
    off = not_sold_in((item.menu_item for item in cart_items), Order.Channel.TABLE)
    not_sold = [
        name for item, name in zip(cart_items, line_names_in(cart_items), strict=True)
        if item.menu_item_id in off
    ]
    if not_sold:
        raise OrderFlowError(_(
            "Недоступно для заказа к столу: {not_sold}.",
            not_sold=', '.join(not_sold),
        ))
    closed = first_not_on_sale(item.menu_item for item in cart_items)
    if closed:
        raise OrderFlowError(closed)
    stale = stale_choice_message(cart_items, channel=Order.Channel.TABLE)
    if stale:
        raise OrderFlowError(stale)

    order = create_order(
        partner_id=partner_id,
        guest=cart.guest,
        table=cart.table_session.table if cart.table_session_id else None,
        table_session=cart.table_session,
        items=[cart_line_payload(item) for item in cart_items],
        comment=comment or cart.comment,
    )

    cart.status = Cart.Status.CHECKED_OUT
    cart.checked_out_at = timezone.now()
    cart.save(update_fields=["status", "checked_out_at", "updated_at"])
    return order


def cart_line_payload(line: CartItem) -> dict:
    """What an order line is made of: the cart line as the guest chose it."""

    return {
        "menu_item_id": line.menu_item_id,
        "item_name": line.item_name,
        "unit_price": line.unit_price,
        "quantity": line.quantity,
        "comment": line.comment,
        "variant_id": line.variant_id,
        "modifiers": line.modifiers or [],
    }


def stale_choice_message(cart_items, *, channel: str | None = None) -> str | None:
    """A line whose choice cannot be ordered any more — the owner took a
    variant or an add-on off sale, made a choice required or switched the
    module off; in ``channel``, Botera's own add-ons where the register takes
    the order (PQ-058, step 7) — or None. Checked again at checkout, like the
    schedule."""

    cart_items = list(cart_items)
    if not cart_items:
        return None
    menu_items = {line.menu_item_id: line.menu_item for line in cart_items}
    choices = catalog_choices(cart_items[0].partner_id, menu_items.values(), channel=channel)
    for line in cart_items:
        try:
            choice = resolve_choice(
                line.menu_item,
                line.variant_id,
                [row.get("id") for row in line.modifiers or []],
                choices=choices[line.menu_item_id],
            )
        except ChoiceError:
            choice = None
        if choice is None or choice.key != line.choice_key:
            return _(
                "«{name}» больше нельзя заказать так — уберите её из корзины и выберите заново.",
                name=line_name_in(line),
            )
    return None


def _build_items_payload(
    *,
    partner_id: UUID | str,
    parsed_entries: list[tuple[str, int]],
) -> list[dict]:
    menu_item_codes = [item_code for item_code, _unused in parsed_entries]
    lookup_codes = {
        variant
        for item_code in menu_item_codes
        for variant in (item_code, item_code.lower(), item_code.upper())
    }
    available_items = {
        item.public_id.lower(): item
        for item in MenuItem.objects.filter(
            partner_id=partner_id,
            public_id__in=lookup_codes,
            is_available=True,
            category__is_active=True,
        ).select_related("partner", "category__parent")
    }
    missing_codes = [
        item_code for item_code in menu_item_codes if item_code.lower() not in available_items
    ]
    if missing_codes:
        raise OrderFlowError(
            _(
                "Некоторые позиции недоступны или не принадлежат этому заведению: "
                "{missing_codes}.",
                missing_codes=', '.join(missing_codes),
            )
        )

    # A category's schedule: shown all day, sold only in its time.
    closed = first_not_on_sale(available_items.values())
    if closed:
        raise OrderFlowError(closed)

    items_payload = []
    for item_code, quantity in parsed_entries:
        menu_item = available_items[item_code.lower()]
        items_payload.append(
            {
                "menu_item_id": menu_item.id,
                "menu_item": menu_item,
                "item_name": menu_item.name,
                "unit_price": menu_item.price,
                "quantity": quantity,
            }
        )
    return items_payload


def _refresh_cart_totals(cart: Cart) -> Cart:
    subtotal = Decimal("0.00")
    for item in cart.items.all():
        subtotal += item.unit_price * item.quantity
    cart.subtotal_amount = subtotal
    cart.total_amount = subtotal
    cart.save(update_fields=["subtotal_amount", "total_amount", "updated_at"])
    return cart


def _status_label(status: str) -> str:
    try:
        return str(Order.Status(status).label)
    except ValueError:
        return status


def _order_location_label(order: Order) -> str:
    if order.channel == Order.Channel.PICKUP:
        return _("самовывоз, {requested_time}", requested_time=requested_time_label(order))
    if order.channel == Order.Channel.DELIVERY:
        return _(
            "доставка, {requested_time}, {delivery_address}",
            requested_time=requested_time_label(order),
            delivery_address=order.delivery_address,
        )
    if order.channel == Order.Channel.SHIPPING:
        return (
            _(
                "отправка, {shipping_carrier}, {shipping_destination}",
                shipping_carrier=order.get_shipping_carrier_display(),
                shipping_destination=order.shipping_destination,
            )
        )
    if order.table_id is not None:
        return _("стол #{number}", number=order.table.number)
    return _("заказ без привязки к столу")


def requested_time_label(order: Order) -> str:
    """«как можно скорее», «к 14:30» today, «к 10:00, чт 22.10» another day
    (PQ-063): read later too, so never «завтра»."""

    if order.requested_for is None:
        return _("как можно скорее")
    from apps.billing.order_time import moment_label

    return moment_label(order.partner, order.requested_for)


def _staff_notification_recipients(order: Order):
    # Staff notifications must stay partner-scoped even if one Telegram account
    # is reused by the same person across different venues.
    recipients = EmployeeProfile.objects.filter(
        partner_id=order.partner_id,
        is_active=True,
        bot_notifications_enabled=True,
        telegram_account__isnull=False,
        user__is_active=True,
        user__partner_id=order.partner_id,
    )
    # Each employee chooses the ordering modules they hear about.
    channel_field = EmployeeProfile.CHANNEL_NOTIFY_FIELDS.get(order.channel)
    if channel_field:
        recipients = recipients.filter(**{channel_field: True})
    return recipients


def _table_of(order: Order):
    """The table an order is of — only an order at a table (PQ-067)."""

    return order.table_id if order.channel == Order.Channel.TABLE else None


def _create_staff_notifications_for_order_created(
    order: Order, *, note: Callable[[], str] | None = None
) -> None:
    notifications = []
    recipients = only_on_shift(  # PQ-066, step 3; PQ-067
        _staff_notification_recipients(order).filter(notify_on_order_created=True),
        order.partner_id, table_id=_table_of(order),
    )
    for employee in recipients.select_related("user", "telegram_account"):
        # Each employee reads the notification in their own language (PQ-040).
        with speaking_to_employee(employee):
            extra = note() if note is not None else ""
            notifications.append(
                StaffNotification(
                    partner_id=order.partner_id,
                    employee=employee,
                    order=order,
                    category=StaffNotification.Category.ORDER_CREATED,
                    title=_("Новый заказ #{public_id}", public_id=order.public_id),
                    message=(
                        _(
                            "Поступил новый заказ: {order_location}, сумма {total_amount} грн.",
                            order_location=_order_location_label(order),
                            total_amount=order.total_amount,
                        )
                        + (f"\n{extra}" if extra else "")
                    ),
                )
            )
    for notification in notifications:
        notification.save()
        deliver_staff_notification(notification)


def _create_staff_notifications_for_status_change(
    *,
    order: Order,
    from_status: str,
    to_status: str,
    actor_user=None,
) -> None:
    recipients = _staff_notification_recipients(order).filter(notify_on_order_status_changed=True)
    # Who is on shift is counted with the employee who pressed (PQ-066).
    recipients = only_on_shift(recipients, order.partner_id, table_id=_table_of(order))
    if actor_user is not None:
        # The employee who pressed the button already sees the new status.
        recipients = recipients.exclude(user_id=actor_user.pk)
    notifications = []
    for employee in recipients.select_related("user", "telegram_account"):
        with speaking_to_employee(employee):
            from_label = _status_label(from_status) if from_status else "-"
            to_label = _status_label(to_status)
            notifications.append(
                StaffNotification(
                    partner_id=order.partner_id,
                    employee=employee,
                    order=order,
                    category=StaffNotification.Category.ORDER_STATUS_CHANGED,
                    title=_(
                        "Заказ #{public_id}: {to_status}",
                        public_id=order.public_id,
                        to_status=to_label,
                    ),
                    message=(
                        _(
                            "Статус заказа ({order_location}) изменён с {from_status} на "
                            "{to_status}.",
                            order_location=_order_location_label(order),
                            from_status=from_label,
                            to_status=to_label,
                        )
                    ),
                )
            )
    for notification in notifications:
        notification.save()
        deliver_staff_notification(notification)


# --- an order to a table from the staff tablet (PQ-052, step 2) -----------------

# Who orders for a guest without the bot: the floor, not the hookah master.
TABLE_ORDER_ROLES = frozenset({"owner", "manager", "cashier", "waiter"})
TABLE_ORDER_MAX_LINES = 50


def table_orders_on(partner_id) -> bool:
    return PartnerBotSettings.objects.filter(
        partner_id=partner_id, module_tables_enabled=True, module_orders_enabled=True,
        module_floor_plan_enabled=True, module_table_orders_enabled=True,
    ).exists()


def may_take_table_orders(employee) -> bool:
    return bool(
        employee is not None and employee.is_active and employee.user.is_active
        and employee.user.role in TABLE_ORDER_ROLES
    )


def resolve_staff_order_lines(
    *, partner_id, items: list[dict], channel: str = Order.Channel.TABLE
) -> list[dict]:
    """The chosen items as order lines, by the rules of a guest's table order:
    sold at the table, on sale now, the variant and add-ons valid
    (``resolve_choice``). ``items`` — ``{"menu_item_id", "quantity",
    "variant_id", "modifier_ids"}``. At the counter (PQ-054) the seller has
    the goods in hand: any available item, as the quick sale sold."""

    if not items:
        raise OrderFlowError(_("Нельзя создать заказ без позиций."))
    if len(items) > TABLE_ORDER_MAX_LINES:
        raise OrderFlowError(_("Слишком много строк в одном заказе."))
    ids = {str(item["menu_item_id"]) for item in items}
    menu_items = {
        str(item.id): item
        for item in MenuItem.objects.filter(
            partner_id=partner_id, id__in=ids, is_available=True, category__is_active=True,
        ).select_related("partner", "category__parent")
    }
    if len(menu_items) != len(ids):
        raise OrderFlowError(_("Часть позиций сейчас недоступна — обновите меню."))
    if channel == Order.Channel.TABLE:
        # As a guest's: Botera's own items too at a table of the venue's Poster (v3.5).
        off = not_sold_in(menu_items.values(), Order.Channel.TABLE)
        not_sold = [item.name for item in menu_items.values() if item.id in off]
        if not_sold:
            raise OrderFlowError(_("Недоступно для заказа к столу: {not_sold}.",
                                   not_sold=", ".join(sorted(not_sold))))
        closed = first_not_on_sale(menu_items.values())
        if closed:
            raise OrderFlowError(closed)
    choices = catalog_choices(partner_id, menu_items.values(),
                              channel=channel if channel == Order.Channel.TABLE else None)
    lines = []
    for item in items:
        menu_item = menu_items[str(item["menu_item_id"])]
        quantity = item.get("quantity")
        if not isinstance(quantity, int) or isinstance(quantity, bool) or not 0 < quantity <= 99:
            raise OrderFlowError(_("Количество — от 1 до 99."))
        try:
            choice = resolve_choice(menu_item, item.get("variant_id"),
                                    item.get("modifier_ids") or (), choices=choices[menu_item.id])
        except ChoiceError as exc:
            raise OrderFlowError(str(exc)) from exc
        lines.append({
            "menu_item_id": menu_item.id, "item_name": choice.name,
            "unit_price": choice.unit_price, "quantity": quantity,
            "variant_id": choice.variant_id, "modifiers": choice.snapshot(),
            "key": choice.key,
        })
    return lines


def guest_for_staff_order(partner_id, customer_code: str) -> GuestProfile | None:
    """The guest named by code (bonuses go to them), or None — the visit's
    anonymous guest."""

    from apps.users.services import find_guest_by_customer_code

    code = (customer_code or "").strip()
    if not code:
        return None
    try:
        return find_guest_by_customer_code(partner_id, code)
    except GuestProfile.DoesNotExist as exc:
        raise OrderFlowError(_("Гость с кодом {code} не найден.", code=code.upper())) from exc


def create_staff_table_order(
    *,
    partner_id,
    actor: EmployeeProfile,
    table_id,
    visit_id=None,
    customer_code: str = "",
    items: list[dict],
    comment: str = "",
    request_key: str = "",
    session_id=None,
    new_guest: bool = False,
) -> Order:
    """A waiter, a bartender, a manager or the owner orders for a guest at a
    table (PQ-052, step 2). The order is an ordinary table order: accepted at
    once (the person entered it themselves), so it goes to the kitchen and
    bar screens; the table's bill grows. A retry with the same
    ``request_key`` returns the order already made.

    Whose order (PQ-009, step 2): ``session_id`` — a guest of the company
    (``visit_id``) still at the table; ``customer_code`` — a guest with the
    bot, who sits down here; ``new_guest`` — one more person without the
    bot; none — the company's first guest without the bot."""

    from apps.tables.models import TableSession
    from apps.tables.services import TableSessionError, open_staff_table_session

    if request_key:
        existing = Order.objects.filter(partner_id=partner_id, request_key=request_key).first()
        if existing is not None:
            return existing
    actor = (
        EmployeeProfile.objects.select_related("user")
        .filter(id=getattr(actor, "id", None), partner_id=partner_id).first()
    )
    if not may_take_table_orders(actor):
        raise OrderFlowError(_(
            "Заказ на стол делают официант, кассир, менеджер или владелец этого заведения."
        ))
    if not table_orders_on(partner_id):
        raise OrderFlowError(_("Заказ на стол с планшета в этом заведении выключен."))
    lines = resolve_staff_order_lines(partner_id=partner_id, items=items)
    if session_id is not None:
        if (customer_code or "").strip():
            raise OrderFlowError(_("Выберите гостя за столом или введите код — что-то одно."))
        chosen = TableSession.objects.select_related("guest").filter(
            partner_id=partner_id, id=session_id, visit_id=visit_id,
            status=TableSession.Status.ACTIVE,
        ).first() if visit_id is not None else None
        if chosen is None:
            raise OrderFlowError(_("Этого гостя уже нет за столом — обновите экран."))
        guest = chosen.guest
    else:
        guest = guest_for_staff_order(partner_id, customer_code)
    try:
        with transaction.atomic():
            try:
                session = open_staff_table_session(
                    partner_id=partner_id, table_id=table_id, visit_id=visit_id, guest=guest,
                    new_guest=new_guest and guest is None,
                )
            except TableSessionError as exc:
                raise OrderFlowError(str(exc)) from exc
            order = create_order(
                partner_id=partner_id, guest=session.guest, table_session=session,
                items=lines, comment=(comment or "").strip()[:500], notify_staff=False,
            )
            if request_key:
                order.request_key = request_key
                order.save(update_fields=["request_key", "updated_at"])
            order = transition_order_status(
                order=order, to_status=Order.Status.ACCEPTED, actor_user=actor.user,
                note="Staff order from the tablet",
            )
    except IntegrityError:
        existing = (
            Order.objects.filter(partner_id=partner_id, request_key=request_key).first()
            if request_key else None
        )
        if existing is None:
            raise
        return existing
    return order
