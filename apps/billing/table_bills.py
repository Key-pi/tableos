"""Table billing: bills built from a table visit and guests' bill requests.

The table channel's own settlement (ADR-0007, ADR-0009). The channel-agnostic
bill core — creating a bill from orders, payments, bonuses, bill changes and
voiding — lives in ``apps/billing/services.py``; this module only decides
which orders of a table visit go into a bill and handles the «Запросить
счёт» requests of guests at a table.

An order at a table the venue's Poster register holds (the table through
Poster, v3.4, owner 2026-12-09: the money of a table is taken only at the
register) is not Botera's to bill: it is left out of the visit's bills and
of the guests' requests; when its check closes the register's sync
(``apps/integrations/poster/statuses.py``) gives it its own bill of source
«Касса (POS)» and pays it (``record_table_register_payment``); a rejection
cancels it (``cancel_table_order_by_register``), a deleted check gives the
money back «На кассе» or cancels it (``undo_table_order_by_register``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from itertools import groupby

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from apps.billing.models import (
    Bill,
    BillingRequest,
    BillItem,
    BillOrder,
    Payment,
    Refund,
    RefundLine,
)
from apps.billing.remote_orders import REGISTER_METHODS, _keep_register_difference
from apps.billing.services import (
    BillingServiceError,
    attach_orders_to_bill,
    create_bill_from_orders,
    record_payment,
    refund_bill_lines,
)
from apps.integrations.poster.selectors import with_register_mark
from apps.notifications.services import notify_staff_about_billing_request
from apps.orders.models import Order
from apps.orders.services import complete_order_from_register, transition_order_status
from apps.partners.models import PartnerBotSettings
from apps.tables.models import TableSession, TableVisit
from apps.tables.services import (
    TableSessionError,
    can_close_table_session,
    close_table_session_if_settled,
    get_active_table_session,
)
from core.i18n import _


@dataclass(frozen=True, slots=True)
class BillingRequestResult:
    request: BillingRequest
    bill: Bill | None
    notified_count: int


_VISIT_NOT_GIVEN = object()


def resolve_table_visit_for_billing(*, partner_id, table_id, visit_id=_VISIT_NOT_GIVEN):
    """Return the visit id a table-level staff/Admin bill should use (ADR-0007).

    An explicit ``visit_id`` wins. Otherwise the table's single active visit is
    used; with no active visit the legacy orders without a visit are billed;
    with several active visits staff must choose one.
    """

    if visit_id is not _VISIT_NOT_GIVEN:
        return visit_id
    active_visit_ids = list(
        TableVisit.objects.filter(
            partner_id=partner_id,
            table_id=table_id,
            status=TableVisit.Status.ACTIVE,
        ).values_list("id", flat=True)
    )
    if len(active_visit_ids) > 1:
        raise BillingServiceError(
            _("За столом несколько визитов — выставьте счёт из карточки нужного визита.")
        )
    return active_visit_ids[0] if active_visit_ids else None


def get_table_billable_orders(
    *,
    partner_id,
    table_id,
    visit_id,
) -> list[Order]:
    """Unbilled, not cancelled orders of one table visit.

    ``visit_id=None`` selects the legacy orders of the table that belong to no
    visit (sessions closed before visits existed, or orders without session).
    """

    # Decided per order inside the database: loading every billed order id of
    # the partner made this slower with every month of history (load test
    # 2026-10-25).
    already_billed = Exists(
        BillItem.objects.filter(
            partner_id=partner_id,
            order_id=OuterRef("pk"),
            is_active=True,
            bill__status__in=[
                Bill.Status.DRAFT,
                Bill.Status.ISSUED,
                Bill.Status.PARTIALLY_PAID,
                Bill.Status.PAID,
            ],
        )
    )
    # An order the register holds (Poster, v3.4) is billed at the register.
    orders = list(
        with_register_mark(
            Order.objects.select_related("table", "guest", "guest__telegram_account")
            .prefetch_related("items")
            .filter(
                partner_id=partner_id,
                table_id=table_id,
                table_session__visit_id=visit_id,
            )
            .exclude(status=Order.Status.CANCELED)
            .exclude(already_billed)
        ).filter(poster_held=False).order_by("guest_id", "created_at")
    )
    if visit_id is None:
        # Orders placed without any table session also belong to no visit.
        orders += list(
            with_register_mark(
                Order.objects.select_related("table", "guest", "guest__telegram_account")
                .prefetch_related("items")
                .filter(partner_id=partner_id, table_id=table_id, table_session__isnull=True)
                .exclude(status=Order.Status.CANCELED)
                .exclude(already_billed)
            ).filter(poster_held=False).order_by("guest_id", "created_at")
        )
        orders.sort(key=lambda order: (str(order.guest_id), order.created_at))
    return orders



@transaction.atomic
def create_shared_bill_for_table(
    *,
    partner_id,
    table_id,
    label: str = "",
    visit_id=_VISIT_NOT_GIVEN,
) -> Bill:
    orders = get_table_billable_orders(
        partner_id=partner_id,
        table_id=table_id,
        visit_id=resolve_table_visit_for_billing(
            partner_id=partner_id,
            table_id=table_id,
            visit_id=visit_id,
        ),
    )
    if not orders:
        raise BillingServiceError(_("На этом столе нет заказов, доступных для нового счёта."))

    return create_bill_from_orders(
        partner_id=partner_id,
        order_ids=[str(order.id) for order in orders],
        label=label,
        kind=Bill.Kind.SHARED,
    )



@transaction.atomic
def create_personal_bills_for_table(
    *,
    partner_id,
    table_id,
    visit_id=_VISIT_NOT_GIVEN,
) -> list[Bill]:
    orders = get_table_billable_orders(
        partner_id=partner_id,
        table_id=table_id,
        visit_id=resolve_table_visit_for_billing(
            partner_id=partner_id,
            table_id=table_id,
            visit_id=visit_id,
        ),
    )
    if not orders:
        raise BillingServiceError(_("На этом столе нет заказов, доступных для split bill."))

    bills: list[Bill] = []
    for _guest_id, guest_orders_iter in groupby(orders, key=lambda order: order.guest_id):
        guest_orders = list(guest_orders_iter)
        bills.append(
            create_bill_from_orders(
                partner_id=partner_id,
                order_ids=[str(order.id) for order in guest_orders],
                label="",
                kind=Bill.Kind.PERSONAL,
            )
        )
    return bills


def get_or_create_personal_bill_for_guest_table(
    *,
    partner_id,
    table_id,
    guest_id,
    visit_id,
) -> Bill:
    open_bill = (
        Bill.objects.filter(
            partner_id=partner_id,
            table_id=table_id,
            visit_id=visit_id,
            primary_guest_id=guest_id,
            kind=Bill.Kind.PERSONAL,
            status__in=[Bill.Status.DRAFT, Bill.Status.ISSUED, Bill.Status.PARTIALLY_PAID],
        )
        .order_by("-created_at")
        .first()
    )
    guest_orders = [
        order
        for order in get_table_billable_orders(
            partner_id=partner_id,
            table_id=table_id,
            visit_id=visit_id,
        )
        if order.guest_id == guest_id
    ]
    if open_bill is not None:
        return attach_orders_to_bill(
            bill=open_bill,
            order_ids=[str(order.id) for order in guest_orders],
        )
    if not guest_orders:
        raise BillingServiceError(_("У этого гостя нет новых заказов для персонального счёта."))

    return create_bill_from_orders(
        partner_id=partner_id,
        order_ids=[str(order.id) for order in guest_orders],
        label="",
        kind=Bill.Kind.PERSONAL,
    )


def get_or_create_shared_bill_for_table(
    *,
    partner_id,
    table_id,
    visit_id,
) -> Bill:
    open_bill = (
        Bill.objects.filter(
            partner_id=partner_id,
            table_id=table_id,
            visit_id=visit_id,
            kind=Bill.Kind.SHARED,
            status__in=[Bill.Status.DRAFT, Bill.Status.ISSUED, Bill.Status.PARTIALLY_PAID],
        )
        .order_by("-created_at")
        .first()
    )
    orders = get_table_billable_orders(
        partner_id=partner_id,
        table_id=table_id,
        visit_id=visit_id,
    )
    if open_bill is not None:
        return attach_orders_to_bill(
            bill=open_bill,
            order_ids=[str(order.id) for order in orders],
        )
    if not orders:
        raise BillingServiceError(_("На этом столе нет новых заказов для общего счёта."))
    return create_bill_from_orders(
        partner_id=partner_id,
        order_ids=[str(order.id) for order in orders],
        label="",
        kind=Bill.Kind.SHARED,
    )



@transaction.atomic
def create_billing_request_for_telegram_user(
    *,
    partner_id,
    telegram_id: int,
    request_type: str,
    cooldown_seconds: int = 45,
) -> BillingRequestResult:
    table_session = get_active_table_session(partner_id=partner_id, telegram_id=telegram_id)
    if table_session is None:
        raise BillingServiceError(
            _("Запросить счёт можно только после активации стола по QR-коду.")
        )

    recent_duplicate = BillingRequest.objects.filter(
        partner_id=partner_id,
        table_session=table_session,
        guest=table_session.guest,
        request_type=request_type,
        created_at__gte=timezone.now() - timedelta(seconds=cooldown_seconds),
        status__in=[BillingRequest.Status.OPEN, BillingRequest.Status.AUTO_PREPARED],
    ).exists()
    if recent_duplicate:
        raise BillingServiceError(
            _("Похожий запрос счёта уже был отправлен совсем недавно. Подождите немного.")
        )

    bill = None
    status = BillingRequest.Status.OPEN
    note = ""
    try:
        if request_type == BillingRequest.RequestType.PERSONAL:
            bill = get_or_create_personal_bill_for_guest_table(
                partner_id=partner_id,
                table_id=table_session.table_id,
                guest_id=table_session.guest_id,
                visit_id=table_session.visit_id,
            )
            status = BillingRequest.Status.AUTO_PREPARED
            note = ""
        elif request_type == BillingRequest.RequestType.SHARED:
            bill = get_or_create_shared_bill_for_table(
                partner_id=partner_id,
                table_id=table_session.table_id,
                visit_id=table_session.visit_id,
            )
            status = BillingRequest.Status.AUTO_PREPARED
            note = ""
        elif request_type != BillingRequest.RequestType.CUSTOM_SPLIT:
            raise BillingServiceError(_("Неизвестный тип запроса счёта."))
    except BillingServiceError:
        if not _register_bills_visit(table_session):
            raise
        # Nothing of Botera's to bill, the register's orders wait (Poster,
        # v3.4): the staff are called — the check is printed at the register.
        bill, status = None, BillingRequest.Status.OPEN
        note = _("Заказы стола ведёт касса Poster: счёт печатает и оплату принимает касса.")

    billing_request = BillingRequest.objects.create(
        partner_id=partner_id,
        table=table_session.table,
        guest=table_session.guest,
        table_session=table_session,
        request_type=request_type,
        status=status,
        bill=bill,
        note=note,
    )
    notified_count = notify_staff_about_billing_request(billing_request)
    return BillingRequestResult(
        request=billing_request,
        bill=bill,
        notified_count=notified_count,
    )



def _register_bills_visit(table_session: TableSession) -> bool:
    """The register holds an unpaid order of this table visit (Poster, v3.4)."""

    orders = Order.objects.filter(
        partner_id=table_session.partner_id, table_id=table_session.table_id,
        table_session__visit_id=table_session.visit_id, paid_at__isnull=True,
    ).exclude(status=Order.Status.CANCELED)
    return with_register_mark(orders).filter(poster_held=True).exists()


@transaction.atomic
def mark_billing_request_processed(billing_request: BillingRequest) -> BillingRequest:
    try:
        billing_request = BillingRequest.objects.select_for_update().get(
            id=billing_request.id,
            partner_id=billing_request.partner_id,
        )
    except BillingRequest.DoesNotExist as exc:
        raise BillingServiceError(_("Запрос счёта не найден в этом заведении.")) from exc
    if billing_request.status == BillingRequest.Status.CANCELED:
        raise BillingServiceError(_("Нельзя обработать уже отменённый запрос счёта."))
    if billing_request.status != BillingRequest.Status.PROCESSED:
        billing_request.status = BillingRequest.Status.PROCESSED
        billing_request.processed_at = timezone.now()
        billing_request.save(update_fields=["status", "processed_at", "updated_at"])
    return billing_request



@transaction.atomic
def cancel_billing_request(billing_request: BillingRequest) -> BillingRequest:
    try:
        billing_request = BillingRequest.objects.select_for_update().get(
            id=billing_request.id,
            partner_id=billing_request.partner_id,
        )
    except BillingRequest.DoesNotExist as exc:
        raise BillingServiceError(_("Запрос счёта не найден в этом заведении.")) from exc
    if billing_request.status == BillingRequest.Status.PROCESSED:
        raise BillingServiceError(_("Нельзя отменить уже обработанный запрос счёта."))
    if billing_request.status != BillingRequest.Status.CANCELED:
        billing_request.status = BillingRequest.Status.CANCELED
        billing_request.processed_at = timezone.now()
        billing_request.save(update_fields=["status", "processed_at", "updated_at"])
    return billing_request


def after_table_bill_paid(bill: Bill) -> None:
    """Table follow-up of a paid bill: mark its requests processed and, if the
    venue wants it, close the sessions it settled (PQ-027). Never raises into
    the payment (AA-021)."""

    _mark_related_billing_requests_processed(bill)
    if _partner_auto_closes_table_session_after_payment(partner_id=bill.partner_id):
        _close_settled_sessions_of_bill(bill)


def _partner_auto_closes_table_session_after_payment(*, partner_id) -> bool:
    setting_value = (
        PartnerBotSettings.objects.filter(partner_id=partner_id)
        .values_list("auto_close_table_session_after_payment", flat=True)
        .first()
    )
    if setting_value is None:
        return True
    return setting_value


def _mark_related_billing_requests_processed(bill: Bill) -> int:
    requests = BillingRequest.objects.filter(
        partner_id=bill.partner_id,
        bill=bill,
        status__in=[
            BillingRequest.Status.OPEN,
            BillingRequest.Status.AUTO_PREPARED,
        ],
    )
    processed_count = 0
    for billing_request in requests:
        mark_billing_request_processed(billing_request)
        processed_count += 1
    return processed_count


def _close_settled_sessions_of_bill(bill: Bill) -> int:
    """Auto-close the sessions whose orders this bill settled (PQ-027).

    Only sessions that own at least one order of the bill are candidates; a
    session is closed when it is fully settled, otherwise it stays open. This
    step never raises into the payment command (AA-021).
    """

    session_ids = set(
        Order.objects.filter(
            partner_id=bill.partner_id,
            bill_links__bill_id=bill.id,
            table_session_id__isnull=False,
        ).values_list("table_session_id", flat=True)
    )
    candidate_sessions = TableSession.objects.filter(
        partner_id=bill.partner_id,
        id__in=session_ids,
        status=TableSession.Status.ACTIVE,
    ).order_by("id")

    closed_count = 0
    for session in candidate_sessions:
        is_settled, _reason = can_close_table_session(
            session,
            include_billing_requests=False,
        )
        if not is_settled:
            continue
        # Every order of the session is paid and received, so pending
        # requests of this session are satisfied.
        pending_requests = BillingRequest.objects.filter(
            partner_id=bill.partner_id,
            table_session_id=session.id,
            status__in=[
                BillingRequest.Status.OPEN,
                BillingRequest.Status.AUTO_PREPARED,
            ],
        ).order_by("id")
        for billing_request in pending_requests:
            mark_billing_request_processed(billing_request)
        try:
            closed_session = close_table_session_if_settled(session)
        except TableSessionError:
            continue
        if closed_session.status == TableSession.Status.CLOSED:
            closed_count += 1
    return closed_count


# --- the venue's register (Poster, the table v3.4) -----------------------------------


class TableRegisterError(BillingServiceError):
    """What the register did cannot be repeated in Botera by itself: staff decide."""


def _order_bills(order: Order) -> list[Bill]:
    bill_ids = BillOrder.objects.filter(
        partner_id=order.partner_id, order_id=order.id,
    ).values_list("bill_id", flat=True)
    return list(Bill.objects.filter(id__in=list(bill_ids)).exclude(status=Bill.Status.CANCELED))


def _register_bill(order: Order) -> Bill | None:
    """The order's own bill of the register, None before its check closed;
    ``TableRegisterError`` when the order is in a bill of Botera's."""

    bills = _order_bills(order)
    if any(bill.source != Bill.Source.POS for bill in bills):
        raise TableRegisterError(_("Заказ уже в счёте Botera — решите вручную."))
    return bills[0] if bills else None


@transaction.atomic
def record_table_register_payment(*, order: Order, method: str, provider_code: str,
                                  reference: str, note: str, label: str = "",
                                  register_paid: Decimal | None = None) -> bool:
    """The register took the money of an order at a table (its Poster check
    closed): the order gets its own bill of source «Касса (POS)» (``label``
    — its name, in the venue's language) paid by the register's method,
    without an employee and cashback, with the register's name and check
    number, and is «Завершён». The register counts the money:
    less than the bill (the client's discount, a promotion) pays it, the gap
    becomes a «Разница с чеком кассы» record, as for pickup
    (``remote_orders.py:record_register_payment``). False on a repeat.

    Locks: a bill of the register made earlier → as any payment, Bill →
    Order; the first time the order is locked first and its bill made and
    paid under that lock — the other webhook waits for it and finds the
    order paid; nobody else holds a bill just made."""

    if method not in REGISTER_METHODS:
        raise TableRegisterError(_("Неизвестный способ оплаты кассы."))
    bill = _register_bill(order)
    if bill is not None:
        bill = Bill.objects.select_for_update().get(pk=bill.pk)
    order = Order.objects.select_for_update(of=("self",)).get(
        id=order.id, partner_id=order.partner_id,
    )
    if order.status == Order.Status.CANCELED:
        raise TableRegisterError(_("Заказ уже отменён в Botera."))
    if order.paid_at is not None or (bill is not None and bill.status == Bill.Status.PAID):
        return False
    if bill is None:
        if _register_bill(order) is not None:  # made by the other webhook meanwhile
            return False
        bill = create_bill_from_orders(
            partner_id=order.partner_id, order_ids=[str(order.id)],
            kind=Bill.Kind.PERSONAL, created_source=Bill.Source.POS,
            label=label[:255],
        )
        bill = Bill.objects.select_for_update().get(pk=bill.pk)
    complete_order_from_register(order=order, note=note)
    amount = (bill.total_amount - bill.paid_amount).quantize(Decimal("0.01"))
    if register_paid is not None and Decimal("0.00") < register_paid < amount:
        _keep_register_difference(
            bill=bill, rest=amount, register_paid=register_paid.quantize(Decimal("0.01")),
            provider_code=provider_code, reference=reference, note=note,
        )
        amount = register_paid.quantize(Decimal("0.01"))
    record_payment(
        bill=bill, amount=amount, method=method, created_by=None, comment=note[:255],
        provider_code=provider_code, external_payment_id=reference, award_cashback=False,
    )
    return True


@transaction.atomic
def cancel_table_order_by_register(*, order: Order, note: str) -> bool:
    """The register rejected an order at a table: canceled without an
    employee (its goods back in stock); the guest gets the usual message.
    False when it is closed already; ``TableRegisterError`` when it has a
    bill. Locks: Order."""

    order = Order.objects.select_for_update(of=("self",)).get(
        id=order.id, partner_id=order.partner_id,
    )
    if order.status in {Order.Status.COMPLETED, Order.Status.CANCELED}:
        return False
    if _order_bills(order):
        raise TableRegisterError(_("По заказу уже есть счёт — отменить его автоматически нельзя."))
    transition_order_status(order=order, to_status=Order.Status.CANCELED, actor_user=None,
                            note=note[:255])
    return True


@transaction.atomic
def undo_table_order_by_register(*, order: Order, provider_code: str, reference: str,
                                 note: str) -> str:
    """The register undid an order at a table (its check deleted): the money
    it took comes back as a «На кассе» refund of the lines not refunded yet;
    an unpaid order is canceled. "refunded", "canceled" or "" when nothing is
    left; ``TableRegisterError`` when staff must decide. Locks: Bill, then
    as a refund (Bill → BillItem → GuestProfile → Order), or a cancel
    (Order)."""

    if Order.objects.filter(pk=order.pk, status=Order.Status.CANCELED).exists():
        return ""
    bill = _register_bill(order)
    if bill is None:
        if Order.objects.filter(pk=order.pk, status=Order.Status.COMPLETED).exists():
            raise TableRegisterError(_("Заказ уже завершён в Botera — решите вручную."))
        return "canceled" if cancel_table_order_by_register(order=order, note=note) else ""
    bill = Bill.objects.select_for_update().get(pk=bill.pk)  # the second webhook waits
    if bill.status != Bill.Status.PAID:
        raise TableRegisterError(_("Счёт кассы оплачен не полностью — решите вручную."))
    if bill.payments.filter(status=Payment.Status.PAID).exclude(
        provider_code=provider_code, method__in=REGISTER_METHODS,
    ).exists():
        raise TableRegisterError(_("По заказу есть оплата не кассы — решите вручную."))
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
