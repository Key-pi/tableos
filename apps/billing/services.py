from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.billing.models import (
    Bill,
    BillAdjustment,
    BillingRequest,
    BillItem,
    BillOrder,
    Payment,
    Refund,
    RefundLine,
)
from apps.bonuses.models import BonusTransaction
from apps.bonuses.selectors import purchase_event_for
from apps.bonuses.services import (
    BonusServiceError,
    apply_bonus_programs,
    assert_bonus_balance_reconciled,
    bonus_balance,
    get_redeemable_bonus_amount,
    sync_bonus_balance_from_ledger,
)
from apps.employees.models import EmployeeProfile
from apps.integrations.poster.selectors import register_holds, register_holds_any
from apps.menu.stock import return_for_refund, returnable
from apps.orders.models import Order, OrderItem
from apps.orders.services import REGISTER_HOLDS_MESSAGE, transition_order_status
from apps.partners.networks import acts_for_partner, owns_partner
from apps.users.models import GuestProfile, User
from core.i18n import N_, _


class BillingServiceError(Exception):
    """Raised when a bill or payment operation violates billing rules."""


# The register took the money of an order it holds, so it gives it back and
# issues the return receipt (Poster, PQ-058 step 7, owner 2026-11-21).
REGISTER_REFUND_MESSAGE = N_(
    "Возврат по заказу из Poster начинают на кассе Poster: отмените или верните там чек."
)


def _refunded_here(order: Order) -> bool:
    # A transfer paid in advance the register only confirmed (Poster v2, owner
    # 2026-11-24, PQ-061): staff return it once the guest has the order; an
    # order the register undid (its check deleted) is Botera's again.
    return (order.payment_timing == Order.PaymentTiming.PREPAID
            and order.status == Order.Status.COMPLETED)


def register_refunds(order: Order) -> bool:
    """The register gives this order's money back itself: it holds the
    order and took the money — or, paid in advance, has not handed it over
    yet: then the refund starts with a cancel there."""

    return not _refunded_here(order) and register_holds(order)


def register_refunds_any(order_ids) -> bool:
    """``register_refunds`` for any of these orders (a bill's orders)."""

    ids = [order_id for order_id in order_ids if order_id]
    return bool(ids) and register_holds_any(
        Order.objects.filter(id__in=ids).exclude(
            payment_timing=Order.PaymentTiming.PREPAID, status=Order.Status.COMPLETED,
        ).values_list("id", flat=True)
    )


@dataclass(frozen=True, slots=True)
class BonusPaymentResult:
    """Result of applying the guest's allowed bonus balance to a bill."""

    bill: Bill
    bonus_spent_amount: Decimal
    remaining_amount: Decimal
    payment: Payment | None = None


def get_bill_remaining_amount(bill: Bill) -> Decimal:
    """Return the unpaid remainder computed from items and payments.

    Read-only: it never saves the bill (AA-028), so it is safe in list views.
    """

    refreshed_bill = Bill.objects.prefetch_related("items", "payments").get(id=bill.id)
    _subtotal, total_amount, paid_amount = _compute_bill_totals(refreshed_bill)
    return (total_amount - paid_amount).quantize(Decimal("0.01"))


def remaining_amount_of_loaded_bill(bill: Bill) -> Decimal:
    """The unpaid remainder from the bill's already loaded lines and payments.

    For lists that prefetch ``items`` and ``payments`` (Admin, AA-046): no
    query per row. Same formula as ``_compute_bill_totals``; anything that
    pays or changes a bill uses ``get_bill_remaining_amount`` instead.
    """

    subtotal = sum(
        (item.line_total for item in bill.items.all() if item.is_active),
        Decimal("0.00"),
    )
    paid_amount = sum(
        (
            payment.amount
            for payment in bill.payments.all()
            if payment.status == Payment.Status.PAID and payment.method != Payment.Method.BONUSES
        ),
        Decimal("0.00"),
    )
    total_amount = max(
        Decimal("0.00"),
        subtotal - bill.discount_amount - bill.bonus_spent_amount,
    ).quantize(Decimal("0.01"))
    return (total_amount - paid_amount.quantize(Decimal("0.01"))).quantize(Decimal("0.01"))


def get_bill_context_label(bill: Bill) -> str:
    if bill.table_id is not None:
        return _("стол #{number}", number=bill.table.number)
    if bill.primary_guest_id is not None:
        return _("гость {customer_code}", customer_code=bill.primary_guest.customer_code)
    return _("заказ без привязки к столу")


@transaction.atomic
def attach_orders_to_bill(
    *,
    bill: Bill,
    order_ids: list[str],
) -> Bill:
    try:
        bill = Bill.objects.select_for_update().get(
            id=bill.id,
            partner_id=bill.partner_id,
        )
    except Bill.DoesNotExist as exc:
        raise BillingServiceError(_("Счёт не найден в этом заведении.")) from exc
    if bill.status in {Bill.Status.CANCELED, Bill.Status.PAID}:
        raise BillingServiceError(_("Нельзя добавлять заказы в закрытый счёт."))
    if not order_ids:
        return bill
    if bill.source == Bill.Source.POS or register_holds_any(order_ids):
        # The register's orders and bills (Poster, the table v3.4) are not Botera's to bill.
        raise BillingServiceError(_(REGISTER_HOLDS_MESSAGE))

    requested_order_ids = {str(order_id) for order_id in order_ids}
    existing_order_ids = set(bill.bill_orders.values_list("order_id", flat=True))
    requested_orders = list(
        Order.objects.select_related("table", "guest", "table_session")
        .prefetch_related("items")
        .filter(
            partner_id=bill.partner_id,
            id__in=requested_order_ids,
        )
    )
    if len(requested_orders) != len(requested_order_ids):
        raise BillingServiceError(_("Не все выбранные заказы найдены в этом заведении."))

    if bill.table_id is not None:
        invalid_context = [order for order in requested_orders if order.table_id != bill.table_id]
        if invalid_context:
            raise BillingServiceError(_("В этот счёт можно добавлять только заказы того же стола."))
        if any(_order_visit_id(order) != bill.visit_id for order in requested_orders):
            raise BillingServiceError(_(
                "В этот счёт можно добавлять только заказы того же визита.",
            ))
    else:
        if any(order.table_id is not None for order in requested_orders):
            raise BillingServiceError(
                _("В счёт без привязки к столу можно добавлять только такие же заказы.")
            )
        if bill.primary_guest_id is not None:
            invalid_guest_orders = [
                order for order in requested_orders if order.guest_id != bill.primary_guest_id
            ]
            if invalid_guest_orders:
                raise BillingServiceError(
                    _("В персональный счёт без стола можно добавлять только заказы этого гостя.")
                )
        elif len({order.guest_id for order in requested_orders}) != 1:
            raise BillingServiceError(
                _("Заказы без стола можно объединять только в рамках одного гостя.")
            )

    orders = [order for order in requested_orders if order.id not in existing_order_ids]
    if not orders:
        return bill

    order_items = list(
        OrderItem.objects.select_for_update()
        .filter(order_id__in=[order.id for order in orders])
        .order_by("id")
    )

    if any(order.status == Order.Status.CANCELED for order in orders):
        raise BillingServiceError(_("Отменённые заказы нельзя включать в счёт."))

    target_order_item_ids = [order_item.id for order_item in order_items]
    allocated_order_item_ids = set(
        BillItem.objects.filter(
            partner_id=bill.partner_id,
            is_active=True,
            order_item_id__in=target_order_item_ids,
            bill__status__in=[
                Bill.Status.DRAFT,
                Bill.Status.ISSUED,
                Bill.Status.PARTIALLY_PAID,
                Bill.Status.PAID,
            ],
        )
        .exclude(bill_id=bill.id)
        .values_list("order_item_id", flat=True)
    )
    if allocated_order_item_ids:
        raise BillingServiceError(_("Часть позиций уже включена в другой счёт."))

    BillOrder.objects.bulk_create(
        [
            BillOrder(
                partner_id=bill.partner_id,
                bill=bill,
                order=order,
            )
            for order in orders
        ]
    )
    BillItem.objects.bulk_create(
        [
            BillItem(
                partner_id=bill.partner_id,
                bill=bill,
                order=order,
                order_item=order_item,
                item_name=order_item.item_name,
                unit_price=order_item.unit_price,
                quantity=order_item.quantity,
                line_total=(order_item.unit_price * order_item.quantity).quantize(
                    Decimal("0.01")
                ),
                comment=order_item.comment,
            )
            for order in orders
            for order_item in order_items
            if order_item.order_id == order.id
        ]
    )
    bill = Bill.objects.prefetch_related("items", "payments", "bill_orders").get(id=bill.id)
    return recalculate_bill_totals(bill)


def _compute_bill_totals(bill: Bill) -> tuple[Decimal, Decimal, Decimal]:
    """Return (subtotal, total, money paid) from the bill's items and payments."""

    subtotal = sum(
        (item.line_total for item in bill.items.all() if item.is_active),
        Decimal("0.00"),
    )
    paid_amount = sum(
        (
            payment.amount
            for payment in bill.payments.filter(status=Payment.Status.PAID)
            if payment.method != Payment.Method.BONUSES
        ),
        Decimal("0.00"),
    )
    total_amount = max(
        Decimal("0.00"),
        subtotal - bill.discount_amount - bill.bonus_spent_amount,
    ).quantize(Decimal("0.01"))
    return subtotal, total_amount, paid_amount.quantize(Decimal("0.01"))


def _order_visit_id(order: Order):
    return order.table_session.visit_id if order.table_session_id else None


def recalculate_bill_totals(bill: Bill) -> Bill:
    subtotal, total_amount, paid_amount = _compute_bill_totals(bill)
    bill.subtotal_amount = subtotal
    bill.total_amount = total_amount
    bill.paid_amount = paid_amount
    bill.save(
        update_fields=[
            "discount_amount",
            "bonus_spent_amount",
            "subtotal_amount",
            "total_amount",
            "paid_amount",
            "updated_at",
        ]
    )
    return bill


@transaction.atomic
def create_bill_from_orders(
    *,
    partner_id,
    order_ids: list[str],
    label: str = "",
    kind: str = Bill.Kind.SHARED,
    created_source: str = Bill.Source.INTERNAL,
) -> Bill:
    if not order_ids:
        raise BillingServiceError(_("Нужно выбрать хотя бы один заказ для создания счёта."))
    if created_source != Bill.Source.POS and register_holds_any(order_ids):
        # An order the register holds (Poster, the table v3.4) is billed by
        # the register only: its own bill when the check closes.
        raise BillingServiceError(_(REGISTER_HOLDS_MESSAGE))

    requested_order_ids = {str(order_id) for order_id in order_ids}
    # PostgreSQL rejects FOR UPDATE on the nullable side of an outer join
    # (`table` is nullable), so lock only the order rows themselves.
    orders = list(
        Order.objects.select_for_update(of=("self",))
        .select_related("table", "guest", "table_session")
        .prefetch_related("items")
        .filter(
            partner_id=partner_id,
            id__in=requested_order_ids,
        )
    )
    if len(orders) != len(requested_order_ids):
        raise BillingServiceError(_("Не все выбранные заказы найдены в этом заведении."))

    if any(order.status == Order.Status.CANCELED for order in orders):
        raise BillingServiceError(_("Отменённые заказы нельзя включать в новый счёт."))

    table_ids = {order.table_id for order in orders}
    if len(table_ids) != 1:
        raise BillingServiceError(
            _("В один счёт можно объединять только заказы одного стола или одного гостя без стола.")
        )
    if next(iter(table_ids)) is None and len({order.guest_id for order in orders}) != 1:
        raise BillingServiceError(
            _("Заказы без стола можно объединять только в рамках одного гостя.")
        )
    visit_ids = {_order_visit_id(order) for order in orders}
    if len(visit_ids) != 1:
        # ADR-0007: orders of one table visit never enter another visit's bill.
        raise BillingServiceError(_("В один счёт можно объединять только заказы одного визита."))
    (bill_visit_id,) = visit_ids

    order_items = list(
        OrderItem.objects.select_for_update()
        .filter(order_id__in=[order.id for order in orders])
        .order_by("id")
    )

    allocated_order_item_ids = set(
        BillItem.objects.filter(
            partner_id=partner_id,
            is_active=True,
            order_item_id__in=[order_item.id for order_item in order_items],
            bill__status__in=[
                Bill.Status.DRAFT,
                Bill.Status.ISSUED,
                Bill.Status.PARTIALLY_PAID,
                Bill.Status.PAID,
            ],
        ).values_list("order_item_id", flat=True)
    )
    if allocated_order_item_ids:
        raise BillingServiceError(
            _("Один или несколько order items уже включены в другой счёт.")
        )

    primary_guest = orders[0].guest if len({order.guest_id for order in orders}) == 1 else None
    bill = Bill.objects.create(
        partner_id=partner_id,
        table=orders[0].table if orders[0].table_id is not None else None,
        visit_id=bill_visit_id,
        primary_guest=primary_guest,
        kind=kind,
        source=created_source,
        label=label,
    )

    bill_orders = [
        BillOrder(
            partner_id=partner_id,
            bill=bill,
            order=order,
        )
        for order in orders
    ]
    BillOrder.objects.bulk_create(bill_orders)

    bill_items: list[BillItem] = []
    for order in orders:
        for order_item in order_items:
            if order_item.order_id != order.id:
                continue
            bill_items.append(
                BillItem(
                    partner_id=partner_id,
                    bill=bill,
                    order=order,
                    order_item=order_item,
                    item_name=order_item.item_name,
                    unit_price=order_item.unit_price,
                    quantity=order_item.quantity,
                    line_total=(order_item.unit_price * order_item.quantity).quantize(
                        Decimal("0.01")
                    ),
                    comment=order_item.comment,
                )
            )
    BillItem.objects.bulk_create(bill_items)
    bill = Bill.objects.prefetch_related("items", "payments").get(id=bill.id)
    return recalculate_bill_totals(bill)


OPEN_OR_PAID = (Bill.Status.DRAFT, Bill.Status.ISSUED, Bill.Status.PARTIALLY_PAID, Bill.Status.PAID)


@transaction.atomic
def create_bill_from_lines(
    *,
    partner_id,
    order_item_ids: list,
    kind: str = Bill.Kind.PERSONAL,
    primary_guest=None,
    label: str = "",
) -> Bill:
    """A bill of exactly these lines of one table visit, each line whole
    (PQ-009, step 3): the settlement editor lays a company's lines out by
    who pays. Orders of the lines may end up in several bills; a line is in
    one (``unique_active_order_item_bill_allocation``).

    Locks the orders, then the lines (as ``create_bill_from_orders``)."""

    requested = {str(item_id) for item_id in order_item_ids}
    if not requested:
        raise BillingServiceError(_("Нужно выбрать хотя бы одну позицию для счёта."))
    order_ids = set(
        OrderItem.objects.filter(partner_id=partner_id, id__in=requested)
        .values_list("order_id", flat=True)
    )
    if register_holds_any(order_ids):
        raise BillingServiceError(_(REGISTER_HOLDS_MESSAGE))
    orders = list(
        Order.objects.select_for_update(of=("self",))
        .select_related("table", "table_session")
        .filter(partner_id=partner_id, id__in=order_ids)
        .order_by("id")
    )
    items = list(
        OrderItem.objects.select_for_update()
        .filter(partner_id=partner_id, id__in=requested)
        .order_by("id")
    )
    if len(items) != len(requested):
        raise BillingServiceError(_("Не все позиции найдены в этом заведении."))
    if any(order.status == Order.Status.CANCELED for order in orders):
        raise BillingServiceError(_("Отменённые заказы нельзя включать в новый счёт."))
    if {order.table_id for order in orders} != {orders[0].table_id} or orders[0].table_id is None:
        raise BillingServiceError(_("В один счёт можно объединять только позиции одного стола."))
    visit_ids = {_order_visit_id(order) for order in orders}
    if len(visit_ids) != 1:
        raise BillingServiceError(_("В один счёт можно объединять только заказы одного визита."))
    if BillItem.objects.filter(
        partner_id=partner_id, is_active=True, order_item_id__in=requested,
        bill__status__in=OPEN_OR_PAID,
    ).exists():
        raise BillingServiceError(_("Часть позиций уже включена в другой счёт."))
    if primary_guest is not None and primary_guest.partner_id != partner_id:
        raise BillingServiceError(_("Гость не из этого заведения."))

    bill = Bill.objects.create(
        partner_id=partner_id, table=orders[0].table, visit_id=next(iter(visit_ids)),
        primary_guest=primary_guest, kind=kind, label=label,
    )
    BillOrder.objects.bulk_create(
        [BillOrder(partner_id=partner_id, bill=bill, order=order) for order in orders]
    )
    BillItem.objects.bulk_create([
        BillItem(
            partner_id=partner_id, bill=bill, order_id=item.order_id, order_item=item,
            item_name=item.item_name, unit_price=item.unit_price, quantity=item.quantity,
            line_total=(item.unit_price * item.quantity).quantize(Decimal("0.01")),
            comment=item.comment,
        )
        for item in items
    ])
    bill = Bill.objects.prefetch_related("items", "payments").get(id=bill.id)
    return recalculate_bill_totals(bill)


@transaction.atomic
def issue_bill(bill: Bill) -> Bill:
    try:
        bill = Bill.objects.select_for_update().get(
            id=bill.id,
            partner_id=bill.partner_id,
        )
    except Bill.DoesNotExist as exc:
        raise BillingServiceError(_("Счёт не найден в этом заведении.")) from exc
    if bill.status != Bill.Status.DRAFT:
        raise BillingServiceError(_("Выдать можно только draft-счёт."))
    bill.status = Bill.Status.ISSUED
    bill.issued_at = timezone.now()
    bill.save(update_fields=["status", "issued_at", "updated_at"])
    return bill


@transaction.atomic
def record_payment(
    *,
    bill: Bill,
    amount: Decimal | str,
    method: str,
    created_by=None,
    comment: str = "",
    provider_code: str = "",
    external_payment_id: str = "",
    mark_bill_issued: bool = True,
    split_part: int | None = None,
    award_cashback: bool = True,
) -> Payment:
    """``split_part`` — the equal part of a split bill this pays (PQ-009,
    ``apps/billing/bill_split.py:pay_split_part`` checks it).
    ``award_cashback=False`` — the bill's orders earn no cashback from this
    payment (money a venue's register took, PQ-059: none in v1)."""

    if method not in Payment.Method.values:
        raise BillingServiceError(_("Неизвестный способ оплаты."))
    if method == Payment.Method.BONUSES:
        raise BillingServiceError(
            _("Оплату бонусами нужно запускать через команду оплаты бонусами.")
        )
    try:
        amount_value = Decimal(amount).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise BillingServiceError(_(
            "Сумма оплаты должна быть корректным денежным значением.",
        )) from exc
    if not amount_value.is_finite():
        raise BillingServiceError(_("Сумма оплаты должна быть конечным денежным значением."))
    if amount_value <= 0:
        raise BillingServiceError(_("Сумма оплаты должна быть больше нуля."))

    bill = Bill.objects.select_for_update().prefetch_related("items", "payments").get(
        id=bill.id,
        partner_id=bill.partner_id,
    )
    if bill.status == Bill.Status.CANCELED:
        raise BillingServiceError(_("Нельзя принять оплату по отменённому счёту."))
    if bill.status == Bill.Status.PAID:
        raise BillingServiceError(_("Счёт уже полностью оплачен."))
    recalculate_bill_totals(bill)
    remaining_amount = (bill.total_amount - bill.paid_amount).quantize(Decimal("0.01"))
    if amount_value > remaining_amount:
        raise BillingServiceError(_("Сумма оплаты превышает остаток по счёту."))

    payment = Payment.objects.create(
        partner_id=bill.partner_id,
        bill=bill,
        status=Payment.Status.PAID,
        method=method,
        amount=amount_value,
        provider_code=provider_code,
        external_payment_id=external_payment_id,
        comment=comment,
        paid_at=timezone.now(),
        created_by=created_by,
        split_part=split_part,
    )

    bill = Bill.objects.prefetch_related("items", "payments").get(id=bill.id)
    recalculate_bill_totals(bill)
    if mark_bill_issued and bill.issued_at is None:
        bill.issued_at = timezone.now()
    if bill.paid_amount == bill.total_amount:
        bill.status = Bill.Status.PAID
        bill.closed_at = timezone.now()
    elif bill.paid_amount > 0:
        bill.status = Bill.Status.PARTIALLY_PAID
    elif mark_bill_issued and bill.status == Bill.Status.DRAFT:
        bill.status = Bill.Status.ISSUED
        bill.issued_at = timezone.now()

    update_fields = ["status", "updated_at"]
    if bill.closed_at is not None:
        update_fields.append("closed_at")
    if bill.issued_at is not None:
        update_fields.append("issued_at")
    bill.save(update_fields=update_fields)
    _process_post_payment_updates(bill, award_cashback=award_cashback)
    return payment


@transaction.atomic
def pay_bill_with_bonuses(
    *,
    bill: Bill,
    created_by=None,
    comment: str = "",
) -> BonusPaymentResult:
    """Apply the allowed bonus amount and close only when it covers the bill."""

    try:
        bill = Bill.objects.select_for_update().prefetch_related(
            "items",
            "payments",
            "bill_orders",
        ).get(
            id=bill.id,
            partner_id=bill.partner_id,
        )
    except Bill.DoesNotExist as exc:
        raise BillingServiceError(_("Счёт не найден в этом заведении.")) from exc

    if bill.status == Bill.Status.CANCELED:
        raise BillingServiceError(_("Нельзя оплатить бонусами отменённый счёт."))
    if bill.status == Bill.Status.PAID:
        raise BillingServiceError(_("Счёт уже полностью оплачен."))

    order_ids = list(
        BillOrder.objects.filter(
            partner_id=bill.partner_id,
            bill_id=bill.id,
        )
        .order_by("order_id")
        .values_list("order_id", flat=True)
    )
    locked_orders = list(
        Order.objects.select_for_update()
        .filter(partner_id=bill.partner_id, id__in=order_ids)
        .order_by("id")
    )
    if len(locked_orders) != len(order_ids):
        raise BillingServiceError(_("Не все заказы счёта принадлежат этому заведению."))

    if bill.primary_guest_id is None:
        raise BillingServiceError(_("Оплата бонусами доступна только для персонального счёта."))
    try:
        primary_guest = GuestProfile.objects.select_for_update().get(
            id=bill.primary_guest_id,
            partner_id=bill.partner_id,
        )
    except GuestProfile.DoesNotExist as exc:
        raise BillingServiceError(_("Гость счёта не найден в этом заведении.")) from exc
    bill.primary_guest = primary_guest
    if any(order.guest_id != primary_guest.id for order in locked_orders):
        raise BillingServiceError(_("Заказы персонального счёта принадлежат разным гостям."))
    try:
        assert_bonus_balance_reconciled(primary_guest)
    except BonusServiceError as exc:
        raise BillingServiceError(str(exc)) from exc

    recalculate_bill_totals(bill)
    if bill.bonus_spent_amount > 0:
        raise BillingServiceError(_("Бонусы по этому счёту уже были применены."))
    if bill.paid_amount > 0:
        raise BillingServiceError(_("Оплату бонусами нужно выбрать до первой денежной оплаты."))
    if bill.total_amount <= 0:
        raise BillingServiceError(_("В счёте нет положительной суммы для оплаты бонусами."))

    max_redeemable = get_redeemable_bonus_amount(
        partner_id=bill.partner_id,
        guest=primary_guest,
        purchase_total=bill.total_amount,
    )
    if max_redeemable <= 0:
        raise BillingServiceError(_("По этому счёту сейчас нечего оплачивать бонусами."))

    bill.bonus_spent_amount = max_redeemable
    recalculate_bill_totals(bill)
    BonusTransaction.objects.create(
        partner_id=bill.partner_id,
        guest=primary_guest,
        bill=bill,
        program=None,
        order=locked_orders[0] if len(locked_orders) == 1 else None,
        transaction_type=BonusTransaction.TransactionType.REDEMPTION,
        amount=max_redeemable,
        source_type="bill",
        source_id=str(bill.id),
        idempotency_key=f"bill:{bill.id}:redemption",
        comment=(
            f"Bill #{bill.public_id} bonus payment"
            f"{f' by {created_by.username}' if created_by else ''}."
        ),
    )
    try:
        sync_bonus_balance_from_ledger(primary_guest)
    except BonusServiceError as exc:
        raise BillingServiceError(str(exc)) from exc

    remaining_amount = bill.total_amount.quantize(Decimal("0.01"))
    payment = None
    if remaining_amount == Decimal("0.00"):
        now = timezone.now()
        payment = Payment.objects.create(
            partner_id=bill.partner_id,
            bill=bill,
            status=Payment.Status.PAID,
            method=Payment.Method.BONUSES,
            amount=max_redeemable,
            comment=comment or "Paid fully with bonus balance.",
            paid_at=now,
            created_by=created_by,
        )
        bill.status = Bill.Status.PAID
        bill.issued_at = bill.issued_at or now
        bill.closed_at = now
        bill.save(update_fields=["status", "issued_at", "closed_at", "updated_at"])
        bill = Bill.objects.prefetch_related(
            "items",
            "payments",
            "bill_orders",
        ).get(id=bill.id)
        _process_post_payment_updates(bill)
    elif bill.status == Bill.Status.DRAFT:
        bill.status = Bill.Status.ISSUED
        bill.issued_at = timezone.now()
        bill.save(update_fields=["status", "issued_at", "updated_at"])

    return BonusPaymentResult(
        bill=bill,
        bonus_spent_amount=max_redeemable,
        remaining_amount=remaining_amount,
        payment=payment,
    )


@transaction.atomic
def redeem_bonus_for_bill(
    *,
    bill: Bill,
    created_by=None,
    amount: Decimal | str | None = None,
) -> Decimal:
    bill = Bill.objects.select_for_update().prefetch_related(
        "items",
        "payments",
        "bill_orders",
    ).get(
        id=bill.id,
        partner_id=bill.partner_id,
    )
    if bill.primary_guest_id is None:
        raise BillingServiceError(_(
            "Списание бонусов пока доступно только для персонального счёта.",
        ))
    try:
        primary_guest = GuestProfile.objects.select_for_update().get(
            id=bill.primary_guest_id,
            partner_id=bill.partner_id,
        )
    except GuestProfile.DoesNotExist as exc:
        raise BillingServiceError(_("Гость счёта не найден в этом заведении.")) from exc
    bill.primary_guest = primary_guest
    try:
        assert_bonus_balance_reconciled(primary_guest)
    except BonusServiceError as exc:
        raise BillingServiceError(str(exc)) from exc
    recalculate_bill_totals(bill)

    if bill.status in {Bill.Status.CANCELED, Bill.Status.PAID}:
        raise BillingServiceError(_("Нельзя списать бонусы по закрытому счёту."))
    if bill.bonus_spent_amount > 0:
        raise BillingServiceError(_("Бонусы по этому счёту уже были списаны."))
    if bill.paid_amount > 0:
        raise BillingServiceError(_("Списание бонусов нужно делать до первой оплаты по счёту."))

    max_redeemable = get_redeemable_bonus_amount(
        partner_id=bill.partner_id,
        guest=primary_guest,
        purchase_total=bill.total_amount,
    )
    if max_redeemable <= 0:
        raise BillingServiceError(_("По этому счёту сейчас нечего списывать бонусами."))

    redeem_amount = max_redeemable
    if amount is not None:
        redeem_amount = Decimal(amount).quantize(Decimal("0.01"))
        if redeem_amount <= 0:
            raise BillingServiceError(_("Сумма списания бонусов должна быть больше нуля."))
        if redeem_amount > max_redeemable:
            raise BillingServiceError(_("Сумма списания превышает доступный лимит по бонусам."))

    bill.bonus_spent_amount = redeem_amount
    recalculate_bill_totals(bill)

    BonusTransaction.objects.create(
        partner_id=bill.partner_id,
        guest=primary_guest,
        bill=bill,
        program=None,
        order=bill.bill_orders.first().order if bill.bill_orders.count() == 1 else None,
        transaction_type=BonusTransaction.TransactionType.REDEMPTION,
        amount=redeem_amount,
        source_type="bill",
        source_id=str(bill.id),
        idempotency_key=f"bill:{bill.id}:redemption",
        comment=(
            f"Bill #{bill.public_id} redemption"
            f"{f' by {created_by.username}' if created_by else ''}."
        ),
    )
    try:
        sync_bonus_balance_from_ledger(primary_guest)
    except BonusServiceError as exc:
        raise BillingServiceError(str(exc)) from exc
    return redeem_amount


def _process_post_payment_updates(bill: Bill, *, award_cashback: bool = True) -> None:
    if bill.status != Bill.Status.PAID:
        return

    _sync_orders_after_bill_paid(bill, award_cashback=award_cashback)
    # Table-channel follow-up (requests processed, settled sessions closed);
    # a no-op for bills of other channels. Imported here because
    # table_bills builds on this module (ADR-0009).
    from apps.billing.table_bills import after_table_bill_paid

    after_table_bill_paid(bill)


def _bill_payers(bill: Bill) -> list | None:
    """Who pays a bill, for the cashback (PQ-009, step 3): the guests of the
    equal parts of «Общее», the bill's own guest, or ``None`` — each order's
    guest (a shared bill of several guests)."""

    shares = list(bill.split_shares.select_related("guest").order_by("number"))
    if shares:
        return [share.guest for share in shares]
    if bill.primary_guest_id is not None:
        return [bill.primary_guest]
    return None


def _equal_parts(total: Decimal, count: int) -> list[Decimal]:
    share = (total / count).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    return [share] * (count - 1) + [total - share * (count - 1)]


def _award_bill_cashback(bill: Bill, order: Order, *, was_unpaid: bool, whole: bool,
                         portion: Decimal, bonus_share: Decimal, payers: list | None) -> None:
    """The cashback for this bill's lines of ``order`` goes to who pays them
    (PQ-009, step 3, owner 2026-11-18), not to who ordered. A bill with all
    of an order's lines, paid by the order's own guest, earns as it always
    did (one accrual per order)."""

    if payers is None:
        payers = [order.guest]
    if whole and payers == [order.guest]:
        if not was_unpaid:
            return
        accruals = [(order.guest, order.total_amount, bonus_share, str(order.id))]
    else:
        # ``source_id`` fits 64 characters: the order, the bill's and the
        # payer's codes (both unique in the venue).
        accruals = [
            (payer, amount, bonus, f"{order.id}:{bill.public_id}:{payer.customer_code}")
            for payer, amount, bonus in zip(
                payers, _equal_parts(portion, len(payers)),
                _equal_parts(bonus_share, len(payers)), strict=True,
            )
        ]
    for guest, purchase_total, bonus_paid, source_id in accruals:
        try:
            apply_bonus_programs(
                partner_id=bill.partner_id,
                event=purchase_event_for(order),
                guest=guest,
                order=order,
                bill=bill,
                purchase_total=purchase_total,
                bonus_paid_amount=bonus_paid,
                source_type="order_paid",
                source_id=source_id,
                comment=f"Paid order bonus for order #{order.public_id}.",
            )
        except BonusServiceError as exc:
            raise BillingServiceError(str(exc)) from exc


def _sync_orders_after_bill_paid(bill: Bill, *, award_cashback: bool = True) -> int:
    paid_payments = list(bill.payments.filter(status=Payment.Status.PAID))
    order_payment_method = _derive_order_payment_method(
        paid_payments,
        bonus_spent_amount=bill.bonus_spent_amount,
    )
    order_ids = list(bill.bill_orders.values_list("order_id", flat=True))
    orders = list(
        Order.objects.select_for_update()
        .select_related("guest")
        .filter(id__in=order_ids, partner_id=bill.partner_id)
        .exclude(status=Order.Status.CANCELED)
        .order_by("id")
    )
    bonus_shares = _bill_bonus_share_by_order(bill)
    # An order laid out over several bills (PQ-009, step 3) is paid when the
    # last of them is; this bill earns the cashback for its own lines.
    portions: dict = {}
    for line in bill.items.filter(is_active=True):
        portions[line.order_id] = portions.get(line.order_id, Decimal("0.00")) + line.line_total
    elsewhere = BillItem.objects.filter(
        order_id__in=order_ids, is_active=True, bill__status__in=OPEN_OR_PAID,
    ).exclude(bill_id=bill.id)
    unpaid_elsewhere = set(
        elsewhere.exclude(bill__status=Bill.Status.PAID).values_list("order_id", flat=True)
    )
    split_orders = set(elsewhere.values_list("order_id", flat=True))
    payers = _bill_payers(bill)
    updated_count = 0
    now = timezone.now()
    for order in orders:
        was_unpaid = order.paid_at is None
        if award_cashback:
            _award_bill_cashback(
                bill, order, was_unpaid=was_unpaid, whole=order.id not in split_orders,
                portion=portions.get(order.id, Decimal("0.00")),
                bonus_share=bonus_shares.get(order.id, Decimal("0.00")), payers=payers,
            )
        if order.id in unpaid_elsewhere:
            continue
        if order_payment_method and order.payment_method != order_payment_method:
            order.payment_method = order_payment_method
            order.save(update_fields=["payment_method", "updated_at"])

        if order.status in {Order.Status.READY, Order.Status.DELIVERING}:
            transition_order_status(
                order=order,
                to_status=Order.Status.COMPLETED,
                actor_user=None,
                note=f"Completed after payment for bill #{bill.public_id}.",
            )
            order.refresh_from_db()

        if order.paid_at is None:
            order.paid_at = now
            order.save(update_fields=["paid_at", "updated_at"])
        updated_count += 1
    return updated_count


def _bill_bonus_share_by_order(bill: Bill) -> dict:
    """Split the bill's bonus payment between its orders (PQ-030).

    Shares are proportional to each order's active lines in this bill; the
    rounding remainder goes to the last order, so the shares always add up to
    ``bill.bonus_spent_amount``.
    """

    bonus_spent = Decimal(bill.bonus_spent_amount).quantize(Decimal("0.01"))
    if bonus_spent <= 0:
        return {}
    line_totals: dict = {}
    for item in bill.items.filter(is_active=True).order_by("order_id"):
        line_totals[item.order_id] = line_totals.get(item.order_id, Decimal("0.00")) + Decimal(
            item.line_total
        )
    order_ids = sorted((order_id for order_id, total in line_totals.items() if total > 0), key=str)
    lines_sum = sum((line_totals[order_id] for order_id in order_ids), Decimal("0.00"))
    if lines_sum <= 0:
        return {}
    shares: dict = {}
    allocated = Decimal("0.00")
    for order_id in order_ids[:-1]:
        share = (bonus_spent * line_totals[order_id] / lines_sum).quantize(Decimal("0.01"))
        shares[order_id] = share
        allocated += share
    shares[order_ids[-1]] = bonus_spent - allocated
    return shares


def _derive_order_payment_method(
    paid_payments: list[Payment],
    *,
    bonus_spent_amount: Decimal = Decimal("0.00"),
) -> str | None:
    method_map = {
        Payment.Method.CASH: Order.PaymentMethod.CASH,
        Payment.Method.TERMINAL: Order.PaymentMethod.TERMINAL,
        Payment.Method.TRANSFER: Order.PaymentMethod.TRANSFER,
        Payment.Method.MIXED: Order.PaymentMethod.MIXED,
        Payment.Method.BONUSES: Order.PaymentMethod.BONUSES,
        Payment.Method.COD: Order.PaymentMethod.COD,
    }
    mapped_methods = {
        method_map[payment.method]
        for payment in paid_payments
        if payment.method in method_map
    }
    if bonus_spent_amount > 0 and any(
        payment.method != Payment.Method.BONUSES for payment in paid_payments
    ):
        return Order.PaymentMethod.MIXED
    if len(mapped_methods) > 1:
        return Order.PaymentMethod.MIXED
    if len(mapped_methods) == 1:
        return next(iter(mapped_methods))
    return None


# --- Bill corrections (B3.2 part A, PQ-028) ---------------------------------------
#
# Lock order: Bill -> BillItem -> GuestProfile (void with bonuses) -> Order
# (cancel_order). Every change is recorded as an append-only BillAdjustment.


def user_can_adjust_bills(user, partner_id) -> bool:
    """Return whether ``user`` may change or void bills of ``partner_id``.

    The venue owner always may; other staff only when the owner granted
    ``EmployeeProfile.can_adjust_bills``. In a network (PQ-047) the owner of
    the network and a manager given this venue act for it too, the manager
    with the same rights as at home.
    """

    if user is None or not getattr(user, "is_active", False):
        return False
    if user.is_superuser:
        return True
    if not acts_for_partner(user, partner_id):
        return False
    if user.role == User.Role.OWNER or owns_partner(user, partner_id):
        return True
    return EmployeeProfile.objects.filter(
        user=user,
        is_active=True,
        can_adjust_bills=True,
    ).exists()


def _validate_adjustment_reason(reason_code: str) -> None:
    if reason_code not in BillAdjustment.ReasonCode.values:
        raise BillingServiceError(_("Укажите причину изменения счёта."))


def _lock_bill_for_change(bill: Bill, actor) -> Bill:
    try:
        locked_bill = Bill.objects.select_for_update().get(
            id=bill.id,
            partner_id=bill.partner_id,
        )
    except Bill.DoesNotExist as exc:
        raise BillingServiceError(_("Счёт не найден в этом заведении.")) from exc
    if not user_can_adjust_bills(actor, locked_bill.partner_id):
        raise BillingServiceError(_("Нет права изменять счета. Его выдаёт владелец заведения."))
    if locked_bill.status == Bill.Status.PAID:
        raise BillingServiceError(_("Оплаченный счёт изменить нельзя."))
    if locked_bill.status == Bill.Status.CANCELED:
        raise BillingServiceError(_("Счёт уже аннулирован."))
    return locked_bill


def _release_bill_lines(*, bill: Bill, items: list[BillItem], actor) -> None:
    now = timezone.now()
    for item in items:
        item.is_active = False
        item.removed_at = now
        item.removed_by = actor
        item.updated_at = now
    BillItem.objects.bulk_update(items, ["is_active", "removed_at", "removed_by", "updated_at"])
    affected_order_ids = {item.order_id for item in items}
    still_billed = set(
        BillItem.objects.filter(
            bill_id=bill.id,
            is_active=True,
            order_id__in=affected_order_ids,
        ).values_list("order_id", flat=True)
    )
    BillOrder.objects.filter(
        bill_id=bill.id,
        order_id__in=affected_order_ids - still_billed,
    ).delete()


@transaction.atomic
def remove_bill_lines(
    *,
    bill: Bill,
    order_item_ids: list,
    actor,
    reason_code: str,
    reason_text: str = "",
    kind: str = BillAdjustment.Kind.REMOVE_LINE,
) -> BillAdjustment:
    """Remove lines from an unpaid bill; the total may not drop below the paid amount."""

    _validate_adjustment_reason(reason_code)
    bill = _lock_bill_for_change(bill, actor)
    if bill.bonus_spent_amount > 0:
        raise BillingServiceError(
            _("По счёту применены бонусы: его нельзя менять по позициям, только аннулировать.")
        )

    requested_ids = list(dict.fromkeys(str(item_id) for item_id in order_item_ids))
    if not requested_ids:
        raise BillingServiceError(_("Выберите позиции, которые нужно убрать из счёта."))
    items = list(
        BillItem.objects.select_for_update()
        .filter(
            partner_id=bill.partner_id,
            bill_id=bill.id,
            is_active=True,
            order_item_id__in=requested_ids,
        )
        .order_by("id")
    )
    if len(items) != len(requested_ids):
        raise BillingServiceError(_("Часть позиций не найдена среди активных позиций счёта."))

    bill = Bill.objects.prefetch_related("items", "payments").get(id=bill.id)
    _subtotal, total_before, paid_amount = _compute_bill_totals(bill)
    removed_total = sum((item.line_total for item in items), Decimal("0.00"))
    total_after = max(Decimal("0.00"), total_before - removed_total).quantize(Decimal("0.01"))
    if total_after < paid_amount:
        raise BillingServiceError(
            _(
                "Нельзя уменьшить счёт ниже уже оплаченной суммы ({paid_amount} грн).",
                paid_amount=paid_amount,
            )
        )

    _release_bill_lines(bill=bill, items=items, actor=actor)
    bill = Bill.objects.prefetch_related("items", "payments", "bill_orders").get(id=bill.id)
    recalculate_bill_totals(bill)
    adjustment = BillAdjustment.objects.create(
        partner_id=bill.partner_id,
        bill=bill,
        kind=kind,
        actor=actor,
        reason_code=reason_code,
        reason_text=reason_text[:255],
        total_before=total_before,
        total_after=bill.total_amount,
        payload={
            "order_item_ids": requested_ids,
            "order_ids": sorted({str(item.order_id) for item in items}),
        },
    )

    if bill.paid_amount > 0 and bill.paid_amount == bill.total_amount:
        # The remaining lines are already covered by money payments.
        bill.status = Bill.Status.PAID
        bill.closed_at = timezone.now()
        bill.save(update_fields=["status", "closed_at", "updated_at"])
        _process_post_payment_updates(bill)
    return adjustment


@transaction.atomic
def void_bill(*, bill: Bill, actor, reason_code: str, reason_text: str = "") -> BillAdjustment:
    """Void an unpaid bill, release its orders and return applied bonuses."""

    _validate_adjustment_reason(reason_code)
    bill = _lock_bill_for_change(bill, actor)
    return _void_locked_bill(
        bill=bill,
        actor=actor,
        reason_code=reason_code,
        reason_text=reason_text,
    )


def _void_locked_bill(*, bill: Bill, actor, reason_code: str, reason_text: str) -> BillAdjustment:
    """Void a bill the caller has locked and authorised (see ``void_bill``)."""

    bill = Bill.objects.prefetch_related("items", "payments").get(id=bill.id)
    _subtotal, total_before, paid_amount = _compute_bill_totals(bill)
    if paid_amount > 0:
        raise BillingServiceError(_("По счёту уже есть оплата деньгами — аннулировать его нельзя."))

    items = list(
        BillItem.objects.select_for_update()
        .filter(partner_id=bill.partner_id, bill_id=bill.id, is_active=True)
        .order_by("id")
    )
    bonus_returned = Decimal(bill.bonus_spent_amount).quantize(Decimal("0.01"))
    if bonus_returned > 0:
        _return_bill_bonuses(bill=bill, amount=bonus_returned, actor=actor)

    _release_bill_lines(bill=bill, items=items, actor=actor)
    bill.status = Bill.Status.CANCELED
    bill.closed_at = timezone.now()
    bill.save(update_fields=["status", "closed_at", "updated_at"])

    reopened_requests = list(
        BillingRequest.objects.select_for_update()
        .filter(
            partner_id=bill.partner_id,
            bill_id=bill.id,
            status__in=[BillingRequest.Status.OPEN, BillingRequest.Status.AUTO_PREPARED],
        )
        .order_by("id")
    )
    for billing_request in reopened_requests:
        billing_request.status = BillingRequest.Status.OPEN
        billing_request.bill = None
        billing_request.note = _("Счёт #{public_id} аннулирован.", public_id=bill.public_id)
        billing_request.save(update_fields=["status", "bill", "note", "updated_at"])

    return BillAdjustment.objects.create(
        partner_id=bill.partner_id,
        bill=bill,
        kind=BillAdjustment.Kind.VOID,
        actor=actor,
        reason_code=reason_code,
        reason_text=reason_text[:255],
        total_before=total_before,
        total_after=Decimal("0.00"),
        payload={
            "order_item_ids": [str(item.order_item_id) for item in items],
            "order_ids": sorted({str(item.order_id) for item in items}),
            "bonus_returned": str(bonus_returned),
            "reopened_request_ids": [str(request.id) for request in reopened_requests],
        },
    )


def _return_bill_bonuses(*, bill: Bill, amount: Decimal, actor) -> None:
    if bill.primary_guest_id is None:
        raise BillingServiceError(_("У счёта с бонусами нет гостя — вернуть бонусы некому."))
    guest = GuestProfile.objects.select_for_update().get(
        id=bill.primary_guest_id,
        partner_id=bill.partner_id,
    )
    try:
        assert_bonus_balance_reconciled(guest)
    except BonusServiceError as exc:
        raise BillingServiceError(str(exc)) from exc
    actor_label = getattr(actor, "username", "")
    BonusTransaction.objects.create(
        partner_id=bill.partner_id,
        guest=guest,
        bill=bill,
        transaction_type=BonusTransaction.TransactionType.REVERSAL,
        amount=amount,
        source_type="bill_void",
        source_id=str(bill.id),
        idempotency_key=f"bill:{bill.id}:redemption_reversal",
        comment=(
            f"Bill #{bill.public_id} voided, bonuses returned"
            f"{f' by {actor_label}' if actor_label else ''}."
        ),
    )
    sync_bonus_balance_from_ledger(guest)


@transaction.atomic
def cancel_order(
    *,
    order: Order,
    actor=None,
    reason_code: str = "",
    reason_text: str = "",
    note: str = "",
) -> Order:
    """Cancel an order; if it is in an open bill, remove its lines first.

    Removing the lines of a billed order is a bill change: it needs the bill
    permission and a reason. Orders in a paid bill cannot be cancelled. An
    order the register holds is cancelled there (Poster, step 7).
    """

    if actor is not None and register_holds(order):
        raise BillingServiceError(_(REGISTER_HOLDS_MESSAGE))
    active_items = list(
        BillItem.objects.filter(
            partner_id=order.partner_id,
            order_id=order.id,
            is_active=True,
        ).select_related("bill")
    )
    bills = {item.bill_id: item.bill for item in active_items}
    for bill in sorted(bills.values(), key=lambda value: str(value.id)):
        if bill.status == Bill.Status.PAID:
            raise BillingServiceError(
                _(
                    "Заказ уже оплачен в счёте #{public_id}, отменить его нельзя.",
                    public_id=bill.public_id,
                )
            )
        if not reason_code:
            raise BillingServiceError(
                _(
                    "Заказ уже в счёте #{public_id}. Отмените его через карточку счёта с "
                    "указанием причины.",
                    public_id=bill.public_id,
                )
            )
        remove_bill_lines(
            bill=bill,
            order_item_ids=[item.order_item_id for item in active_items if item.bill_id == bill.id],
            actor=actor,
            reason_code=reason_code,
            reason_text=reason_text,
            kind=BillAdjustment.Kind.ORDER_CANCELED,
        )
    return transition_order_status(
        order=order,
        to_status=Order.Status.CANCELED,
        actor_user=actor,
        note=note or reason_text,
    )


CENT = Decimal("0.01")


def _split(total: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Split ``total`` by ``weights``; the rounding remainder goes to the last."""

    weight_sum = sum(weights, Decimal("0.00"))
    if total <= 0 or weight_sum <= 0:
        return [Decimal("0.00") for _unused in weights]
    parts = [(total * weight / weight_sum).quantize(CENT) for weight in weights[:-1]]
    return [*parts, total - sum(parts, Decimal("0.00"))]


def _refund_amounts(bill: Bill, lines, refunded_ids, selected) -> tuple[Decimal, Decimal, bool]:
    """Money and bonuses due for ``selected`` lines; the last refund takes the rest."""

    remaining = [line for line in lines if line.id not in refunded_ids]
    is_last = len(selected) == len(remaining)
    lines_total = sum((Decimal(line.line_total) for line in lines), Decimal("0.00"))
    selected_total = sum((Decimal(line.line_total) for line in selected), Decimal("0.00"))
    money_paid = Decimal(bill.paid_amount).quantize(CENT)
    bonus_spent = Decimal(bill.bonus_spent_amount).quantize(CENT)
    if is_last:
        money = money_paid - Decimal(bill.refunded_amount).quantize(CENT)
        bonus = bonus_spent - sum(
            (refund.bonus_returned for refund in bill.refunds.all()), Decimal("0.00")
        )
    elif lines_total > 0:
        money = (money_paid * selected_total / lines_total).quantize(CENT)
        bonus = (bonus_spent * selected_total / lines_total).quantize(CENT)
    else:
        money = bonus = Decimal("0.00")
    return max(money, Decimal("0.00")), max(bonus, Decimal("0.00")), is_last


@dataclass(frozen=True)
class RefundableLine:
    id: str
    item_name: str
    quantity: int
    line_total: Decimal
    refunded: bool


def get_order_refund_lines(order: Order) -> tuple[Bill | None, list[RefundableLine]]:
    """The paid bill holding the order and the order's lines in it (read only)."""

    bill = (
        Bill.objects.filter(
            partner_id=order.partner_id,
            status=Bill.Status.PAID,
            items__order_id=order.id,
            items__is_active=True,
        )
        .order_by("created_at")
        .first()
    )
    if bill is None:
        return None, []
    items = list(
        BillItem.objects.filter(
            partner_id=order.partner_id, bill_id=bill.id, order_id=order.id, is_active=True
        )
        .select_related("refund_line")
        .order_by("created_at", "id")
    )
    return bill, [
        RefundableLine(
            id=str(item.id),
            item_name=item.item_name,
            quantity=item.quantity,
            line_total=Decimal(item.line_total),
            refunded=hasattr(item, "refund_line"),
        )
        for item in items
    ]


def get_order_refunded_money(order: Order) -> Decimal:
    """Money refunded for the order's lines so far (PQ-037)."""

    total = RefundLine.objects.filter(
        partner_id=order.partner_id, bill_item__order_id=order.id
    ).values_list("money_amount", flat=True)
    return sum(total, Decimal("0.00"))


def preview_refund(bill: Bill, bill_item_ids) -> tuple[Decimal, Decimal]:
    """(money, bonuses) a refund of these lines would give back now."""

    item_ids = {str(item_id) for item_id in bill_item_ids}
    lines = list(
        BillItem.objects.filter(
            partner_id=bill.partner_id, bill_id=bill.id, is_active=True
        ).order_by("created_at", "id")
    )
    refunded_ids = set(
        RefundLine.objects.filter(bill_item__in=lines).values_list("bill_item_id", flat=True)
    )
    selected = [
        line for line in lines if str(line.id) in item_ids and line.id not in refunded_ids
    ]
    money, bonus, _is_last = _refund_amounts(bill, lines, refunded_ids, selected)
    return money, bonus


def refund_takes_cashback(bill: Bill, bill_item_ids) -> bool:
    """Whether the orders of these lines earned cashback, so a refund takes
    some back (read only; the confirm screen says so only then — an order
    through Poster earns none)."""

    order_ids = BillItem.objects.filter(
        partner_id=bill.partner_id, bill_id=bill.id,
        id__in=[str(item_id) for item_id in bill_item_ids],
    ).values_list("order_id", flat=True)
    return BonusTransaction.objects.filter(
        partner_id=bill.partner_id, order_id__in=order_ids,
        transaction_type=BonusTransaction.TransactionType.ACCRUAL, amount__gt=0,
    ).filter(Q(bill=bill) | Q(bill__isnull=True)).exists()


def refund_can_restock(bill: Bill, bill_item_ids) -> bool:
    """Whether «вернуть на склад» would put any of these open lines back in
    stock (catalog step 3): the screens offer the tick only then (read only)."""

    item_ids = {str(item_id) for item_id in bill_item_ids}
    lines = [
        line
        for line in BillItem.objects.filter(
            partner_id=bill.partner_id, bill_id=bill.id, is_active=True, refund_line__isnull=True
        ).select_related("order_item")
        if str(line.id) in item_ids
    ]
    return returnable(lines)


@transaction.atomic
def refund_bill_lines(
    *,
    bill: Bill,
    bill_item_ids,
    actor,
    reason_code: str,
    method: str,
    reason_text: str = "",
    restock: bool = False,
    by_register: bool = False,
) -> Refund:
    """Give money (and bonuses) back for lines of a paid bill (PQ-037).

    The payments stay as they were; the refund is its own record. Each line
    is refunded once, as a whole. Its share of the money paid and of the
    bonuses spent comes back (the last refund of a bill takes the rounding
    remainders, so the sums add up exactly); cashback earned on the refunded
    part is taken back, but never below the guest's balance (the rest is
    recorded as not taken). An order whose every line is refunded is
    canceled unless it was already completed. The money itself goes back to
    the guest by hand; the guest gets a message after commit.

    ``restock`` — the staff ticked «вернуть на склад» (catalog step 3): the
    refunded goods go back in stock; without it nothing does, not even when
    the refund cancels the order.

    Who: the owner, or staff with the owner-granted bill right
    (``user_can_adjust_bills``), as for bill changes (PQ-028).
    ``by_register`` — the venue's register gave the money back (a Poster
    check deleted, PQ-061): no person, method «На кассе», for an order the
    register holds (``apps/billing/remote_orders.py:undo_remote_order_by_register``);
    staff never refund «На кассе», nor an order whose money the register
    took (``register_refunds``) — a transfer it confirmed (v2) they do.
    Locks: Bill → BillItem → GuestProfile → Order (bill change order).
    """

    if reason_code not in Refund.ReasonCode.values:
        raise BillingServiceError(_("Укажите причину возврата."))
    if (
        method not in Refund.Method.values
        or (method == Refund.Method.REGISTER) != by_register
        or (by_register and actor is not None)
    ):
        raise BillingServiceError(_("Укажите, как вернули деньги."))
    item_ids = {str(item_id) for item_id in bill_item_ids}
    if not item_ids:
        raise BillingServiceError(_("Выберите, что вернуть."))
    try:
        bill = Bill.objects.select_for_update().get(id=bill.id, partner_id=bill.partner_id)
    except Bill.DoesNotExist as exc:
        raise BillingServiceError(_("Счёт не найден в этом заведении.")) from exc
    if not by_register and not user_can_adjust_bills(actor, bill.partner_id):
        raise BillingServiceError(_("Нет права на возвраты. Его выдаёт владелец заведения."))
    if bill.status != Bill.Status.PAID:
        raise BillingServiceError(_("Возврат возможен только по оплаченному счёту."))

    lines = list(
        BillItem.objects.select_for_update()
        .filter(partner_id=bill.partner_id, bill_id=bill.id, is_active=True)
        .order_by("created_at", "id")
    )
    if not by_register and register_refunds_any({line.order_id for line in lines}):
        raise BillingServiceError(_(REGISTER_REFUND_MESSAGE))
    by_id = {str(line.id): line for line in lines}
    if not item_ids <= set(by_id):
        raise BillingServiceError(_("Строка не из этого счёта."))
    refunded_ids = set(
        RefundLine.objects.filter(bill_item__in=lines).values_list("bill_item_id", flat=True)
    )
    selected = [line for line in lines if str(line.id) in item_ids]
    for line in selected:
        if line.id in refunded_ids:
            raise BillingServiceError(_(
                "Строка «{item_name}» уже возвращена.",
                item_name=line.item_name,
            ))
    money, bonus, is_last = _refund_amounts(bill, lines, refunded_ids, selected)
    money_already = Decimal(bill.refunded_amount).quantize(CENT)

    refund = Refund.objects.create(
        partner_id=bill.partner_id,
        bill=bill,
        actor=actor,
        reason_code=reason_code,
        reason_text=(reason_text or "")[:255],
        method=method,
        is_full=is_last,
        money_amount=money,
        bonus_returned=bonus,
    )
    weights = [Decimal(line.line_total) for line in selected]
    for line, line_money, line_bonus in zip(
        selected, _split(money, weights), _split(bonus, weights), strict=True
    ):
        RefundLine.objects.create(
            partner_id=bill.partner_id,
            refund=refund,
            bill_item=line,
            money_amount=line_money,
            bonus_amount=line_bonus,
        )

    # Guests: the one whose bonuses paid the bill and those who earned
    # cashback on its orders — by this bill (the payers, PQ-009 step 3) or,
    # before bills knew it, the orders' own guests; locked in id order.
    order_ids = sorted({line.order_id for line in selected}, key=str)
    earned = BonusTransaction.objects.filter(
        partner_id=bill.partner_id, order_id__in=order_ids,
        transaction_type=BonusTransaction.TransactionType.ACCRUAL, amount__gt=0,
    ).filter(Q(bill=bill) | Q(bill__isnull=True))
    guest_ids = {bill.primary_guest_id} if bonus > 0 else set()
    guest_ids |= set(
        Order.objects.filter(id__in=order_ids).values_list("guest_id", flat=True)
    )
    guest_ids |= set(earned.values_list("guest_id", flat=True))
    guests = {
        guest.id: guest
        for guest in GuestProfile.objects.select_for_update()
        .filter(id__in=[gid for gid in guest_ids if gid], partner_id=bill.partner_id)
        .order_by("id")
    }
    for guest in guests.values():
        try:
            assert_bonus_balance_reconciled(guest)
        except BonusServiceError as exc:
            raise BillingServiceError(str(exc)) from exc
    if bonus > 0:
        guest = guests.get(bill.primary_guest_id)
        if guest is None:
            raise BillingServiceError(_("У счёта с бонусами нет гостя — вернуть бонусы некому."))
        BonusTransaction.objects.create(
            partner_id=bill.partner_id,
            guest=guest,
            bill=bill,
            transaction_type=BonusTransaction.TransactionType.REVERSAL,
            amount=bonus,
            source_type="bill_refund",
            source_id=str(refund.id),
            idempotency_key=f"refund:{refund.id}:redemption_reversal",
            comment=_("Возврат по счёту #{public_id}: бонусы вернулись.", public_id=bill.public_id),
        )
        sync_bonus_balance_from_ledger(guest)

    revoked = not_revoked = Decimal("0.00")
    refunded_lines = {line.id for line in selected} | refunded_ids
    orders = {
        order.id: order
        for order in Order.objects.select_for_update(of=("self",))
        .filter(id__in=order_ids, partner_id=bill.partner_id)
        .order_by("id")
    }
    for order_id in order_ids:
        order = orders[order_id]
        order_lines = [line for line in lines if line.order_id == order_id]
        order_total = sum((Decimal(line.line_total) for line in order_lines), Decimal("0.00"))
        refunded_total = sum(
            (Decimal(line.line_total) for line in order_lines if line.id in refunded_lines),
            Decimal("0.00"),
        )
        # Who earned on these lines: each guest gives back their share.
        by_guest: dict = {}
        for guest_id, amount in earned.filter(order=order).values_list("guest_id", "amount"):
            by_guest[guest_id] = by_guest.get(guest_id, Decimal("0.00")) + amount
        for guest_id in sorted(by_guest, key=str):
            accrued, guest = by_guest[guest_id], guests.get(guest_id)
            if accrued <= 0 or order_total <= 0 or guest is None:
                continue
            all_refunded = refunded_total >= order_total
            target = (
                accrued
                if all_refunded
                else (accrued * refunded_total / order_total).quantize(CENT)
            )
            already = -sum(
                BonusTransaction.objects.filter(
                    partner_id=bill.partner_id,
                    order=order,
                    guest_id=guest_id,
                    source_type="refund_cashback",
                ).filter(Q(bill=bill) | Q(bill__isnull=True)).values_list("amount", flat=True),
                Decimal("0.00"),
            )
            due = max(target - already, Decimal("0.00"))
            guest.refresh_from_db(fields=["loyalty_balance"])
            # Not below the balance — the shared one in a network (PQ-047).
            take = min(due, max(bonus_balance(guest), Decimal("0.00")))
            if take > 0:
                key = f"refund:{refund.id}:cashback:{order.id}"
                BonusTransaction.objects.create(
                    partner_id=bill.partner_id,
                    guest=guest,
                    order=order,
                    bill=bill,
                    transaction_type=BonusTransaction.TransactionType.REVERSAL,
                    amount=-take,
                    source_type="refund_cashback",
                    source_id=str(refund.id),
                    idempotency_key=(key if guest_id == order.guest_id
                                     else f"{key}:{guest.customer_code}"),
                    comment=_(
                        "Возврат по заказу #{public_id}: кешбэк снят.",
                        public_id=order.public_id,
                    ),
                )
                sync_bonus_balance_from_ledger(guest)
            revoked += take
            not_revoked += due - take
        if refunded_total >= order_total and order.status not in {
            Order.Status.COMPLETED,
            Order.Status.CANCELED,
        }:
            transition_order_status(
                order=order,
                to_status=Order.Status.CANCELED,
                actor_user=actor,
                note=_("Полный возврат по счёту #{public_id}.", public_id=bill.public_id),
                restock=False,
            )
    if restock:
        return_for_refund(selected, actor)

    refund.cashback_revoked = revoked
    refund.cashback_not_revoked = not_revoked
    refund.save(update_fields=["cashback_revoked", "cashback_not_revoked", "updated_at"])
    bill.refunded_amount = money_already + money
    bill.save(update_fields=["refunded_amount", "updated_at"])

    from apps.notifications.services import send_guest_refund_notice

    send_guest_refund_notice(refund)
    return refund


ADJUSTMENT_COMMENT_WINDOW = timedelta(minutes=30)


@transaction.atomic
def annotate_bill_adjustment(*, adjustment_id, partner_id, actor, text: str) -> BillAdjustment:
    """Let the author add the optional comment to a just-made bill change.

    The record stays append-only otherwise: only an empty comment of the
    author's own adjustment can be filled, within a short window.
    """

    comment = (text or "").strip()
    if not comment:
        raise BillingServiceError(_("Комментарий пустой."))
    try:
        adjustment = BillAdjustment.objects.select_for_update().get(
            id=adjustment_id,
            partner_id=partner_id,
        )
    except BillAdjustment.DoesNotExist as exc:
        raise BillingServiceError(_("Изменение счёта не найдено.")) from exc
    if actor is None or adjustment.actor_id != actor.id:
        raise BillingServiceError(_("Комментарий может добавить только автор изменения."))
    if adjustment.reason_text:
        raise BillingServiceError(_("Комментарий к этому изменению уже добавлен."))
    if timezone.now() - adjustment.created_at > ADJUSTMENT_COMMENT_WINDOW:
        raise BillingServiceError(_("Время на добавление комментария истекло."))
    adjustment.reason_text = comment[:255]
    adjustment.save(update_fields=["reason_text", "updated_at"])
    return adjustment
