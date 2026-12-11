from __future__ import annotations

import asyncio
import html
import uuid
from collections.abc import Callable
from datetime import timedelta

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings as django_settings
from django.db import transaction
from django.db.models import Count, Max, Q
from django.utils import timezone

from apps.employees.models import EmployeeProfile
from apps.employees.timesheet import only_on_shift
from apps.menu.translations import line_names_in
from apps.notifications import telegram_transport
from apps.notifications.models import (
    BroadcastCampaign,
    BroadcastDelivery,
    GuestCall,
    StaffNotification,
)
from apps.notifications.repositories import (
    BroadcastCampaignRepository,
    NotificationPreferenceRepository,
)
from apps.partners.bot_texts import INLINE_BUTTON_TEXTS
from apps.partners.languages import speaking_to_employee, speaking_to_guest
from apps.partners.models import BotInstance, Partner
from apps.partners.networks import (
    bot_for_partner,
    network_bot,
    remember_message_point,
    serves_network,
)
from apps.tables.services import get_active_table_session
from apps.users.models import GuestProfile, TelegramAccount
from core.i18n import _, default_language, texts
from core.settings.env import app_settings

DELIVER_STAFF_NOTIFICATION_TASK = "notifications.deliver_staff_notification"
SEND_GUEST_ORDER_STATUS_UPDATE_TASK = "notifications.send_guest_order_status_update"
SEND_BROADCAST_CAMPAIGN_TASK = "notifications.send_broadcast_campaign"
SEND_GUEST_REFUND_NOTICE_TASK = "notifications.send_guest_refund_notice"
SEND_RESERVATION_NOTICE_TASK = "notifications.send_reservation_notice"
SEND_NEW_BUSINESS_NOTICE_TASK = "notifications.send_new_business_notice"
PROCESS_SCHEDULED_BROADCAST_CAMPAIGNS_TASK = "notifications.process_scheduled_broadcast_campaigns"
RECOVER_STALLED_BROADCASTS_TASK = "notifications.recover_stalled_broadcast_campaigns"
# A claimed broadcast message whose result is not recorded within this time is
# treated as lost by its worker: it becomes ``unknown`` and is never resent.
BROADCAST_CLAIM_LEASE = timedelta(minutes=30)
BROADCAST_BATCH_SIZE = max(1, app_settings.notification_broadcast_batch_size)


class NotificationDeliveryError(Exception):
    """Raised when partner bot delivery cannot be performed safely."""


class RetryableDeliveryError(NotificationDeliveryError):
    """A transient Telegram failure: the Celery task retries (PQ-015)."""


class GuestCallError(Exception):
    """Raised when a guest cannot safely request staff assistance."""


def _escape_html(value) -> str:
    """Escape a dynamic value for Telegram HTML parse mode (AA-024)."""

    return html.escape("" if value is None else str(value), quote=False)


def _active_partner_bot(partner_id) -> BotInstance:
    # The venue's own bot, else its network's bot (PQ-047).
    bot_instance = bot_for_partner(partner_id)
    if bot_instance is None or bot_instance.mode != BotInstance.Mode.POLLING:
        raise NotificationDeliveryError(_("У заведения нет включённого бота."))
    status = Partner.objects.filter(id=partner_id).values_list("status", flat=True).first()
    if status != Partner.Status.ACTIVE:
        raise NotificationDeliveryError(_("Заведение приостановлено — сообщения не отправляются."))
    if not bot_instance.has_usable_token:
        raise NotificationDeliveryError(_("Токен бота заведения не задан или неверный."))
    return bot_instance


async def _send_telegram_messages(
    token: str,
    messages: list[tuple],
    *,
    on_result=None,
) -> list[tuple[int, bool, str, bool, bool]]:
    """Send messages one by one; never call this inside a database transaction.

    Each result is ``(chat_id, sent, error, blocked, retryable[, message_id])``. ``retryable``
    marks failures where Telegram may or may not have delivered the message
    (a message is ``(chat_id, text)`` or ``(chat_id, text, reply_markup)``)
    (network or server errors): operational notifications retry them, a
    broadcast records them as ``unknown``. ``on_result`` (async) is awaited
    after every message so callers can persist each outcome immediately.
    """

    # One kept-open connection per worker process (AA-044): no new TLS
    # connection and no 0.25 s close per delivery.
    results: list[tuple[int, bool, str, bool, bool]] = []
    for chat_id, text, *markup in messages:
        while True:
            try:
                sent = await telegram_transport.send_message(
                    token,
                    chat_id=chat_id,
                    text=text,
                    reply_markup=markup[0] if markup else None,
                )
            except TelegramRetryAfter as exc:
                await asyncio.sleep(max(float(exc.retry_after), 1.0))
                continue
            except TelegramForbiddenError as exc:
                result = (chat_id, False, str(exc), True, False)
            except (TelegramNetworkError, TelegramServerError) as exc:
                result = (chat_id, False, str(exc), False, True)
            except TelegramBadRequest as exc:
                result = (chat_id, False, str(exc), False, False)
            except TelegramAPIError as exc:
                result = (chat_id, False, str(exc), False, False)
            except Exception as exc:  # noqa: BLE001
                result = (chat_id, False, str(exc), False, True)
            else:
                # The sixth value is the message id (a taken call edits it).
                result = (chat_id, True, "", False, False, getattr(sent, "message_id", None))
            break
        results.append(result)
        if on_result is not None:
            await on_result(result)
    return results


def _remember_points(bot_instance, partner_id, results) -> None:
    """In a network's bot, a button of this message acts for this venue
    later, whichever venue the reader has open (PQ-047)."""

    if not serves_network(bot_instance):
        return
    for result in results:
        if len(result) > 5 and result[1] and result[5] is not None:
            remember_message_point(bot_instance.id, result[0], result[5], partner_id)


def _unpack_delivery_result(result) -> tuple[int, bool, str, bool]:
    chat_id = result[0]
    is_sent = result[1]
    error_message = result[2]
    should_mark_blocked = result[3] if len(result) > 3 else False
    return chat_id, is_sent, error_message, should_mark_blocked


def _is_retryable_result(result) -> bool:
    return bool(result[4]) if len(result) > 4 else False


def _sent_message_id(result):
    return result[5] if len(result) > 5 else None


@transaction.atomic
def mark_staff_notifications_read(*, employee_id, partner_id) -> int:
    """Mark unread staff notifications as read for one employee within one partner."""

    unread_notifications = StaffNotification.objects.filter(
        employee_id=employee_id,
        partner_id=partner_id,
        is_read=False,
    )
    if not unread_notifications.exists():
        return 0

    now = timezone.now()
    return unread_notifications.update(
        is_read=True,
        read_at=now,
        updated_at=now,
    )


@transaction.atomic
def mark_staff_notification_read(*, notification_id, employee_id, partner_id) -> bool:
    updated = StaffNotification.objects.filter(
        id=notification_id,
        employee_id=employee_id,
        partner_id=partner_id,
        is_read=False,
    ).update(
        is_read=True,
        read_at=timezone.now(),
        updated_at=timezone.now(),
    )
    return bool(updated)


def deliver_staff_notification(notification: StaffNotification):
    from apps.notifications.tasks import deliver_staff_notification_task

    transaction.on_commit(
        lambda: deliver_staff_notification_task.delay(str(notification.id))
    )


def deliver_staff_notification_now(notification: StaffNotification) -> StaffNotification:
    """Deliver one staff notification at least once (PQ-015).

    Already sent notifications are not sent again. The employee must still be
    active, linked to the partner and opted in to bot notifications. Transient
    Telegram failures (network/server errors) are recorded and raised as
    ``RetryableDeliveryError`` so the Celery task retries; definite failures
    are recorded and not retried.
    """

    notification = (
        StaffNotification.objects.select_related(
            "employee__telegram_account",
            "employee__user",
            "guest_call",
        )
        .filter(id=notification.id)
        .first()
    )
    if notification is None:
        return None
    if notification.delivery_status == StaffNotification.DeliveryStatus.SENT:
        return notification
    employee = notification.employee
    # Security alerts reach the owner even with bot notifications off (AA-035).
    opted_in = (
        employee is not None
        and (
            employee.bot_notifications_enabled
            or notification.category == StaffNotification.Category.SECURITY
        )
    )
    if employee is not None and not (
        employee.is_active
        and opted_in
        and employee.partner_id == notification.partner_id
        and employee.user.is_active
        and employee.user.partner_id == notification.partner_id
    ):
        notification.delivery_status = StaffNotification.DeliveryStatus.FAILED
        notification.delivery_error = _("Сотрудник больше не получает уведомления.")
        notification.save(update_fields=["delivery_status", "delivery_error", "updated_at"])
        return notification
    if employee is None or employee.telegram_account_id is None:
        notification.delivery_status = StaffNotification.DeliveryStatus.FAILED
        notification.delivery_error = _("У сотрудника не привязан Telegram.")
        notification.save(update_fields=["delivery_status", "delivery_error", "updated_at"])
        return notification

    try:
        bot_instance = _active_partner_bot(notification.partner_id)
        with speaking_to_employee(employee):
            markup = _staff_notification_markup(notification)
        message = (
            employee.telegram_account.telegram_id,
            staff_notification_text(
                notification, venue_name=_venue_name(bot_instance, notification.partner_id)
            ),
        )
        results = async_to_sync(_send_telegram_messages)(
            bot_instance.token, [(*message, markup) if markup is not None else message]
        )
        _remember_points(bot_instance, notification.partner_id, results)
    except NotificationDeliveryError as exc:
        notification.delivery_status = StaffNotification.DeliveryStatus.FAILED
        notification.delivery_error = str(exc)
        notification.save(update_fields=["delivery_status", "delivery_error", "updated_at"])
        return notification

    _chat_id, is_sent, error_message, should_mark_blocked = _unpack_delivery_result(results[0])
    notification.delivery_status = (
        StaffNotification.DeliveryStatus.SENT
        if is_sent
        else StaffNotification.DeliveryStatus.FAILED
    )
    notification.delivered_at = timezone.now() if is_sent else None
    notification.delivery_error = error_message
    notification.telegram_message_id = _sent_message_id(results[0]) if is_sent else None
    if should_mark_blocked:
        employee.telegram_account.is_blocked = True
        employee.telegram_account.save(update_fields=["is_blocked", "updated_at"])
    notification.save(
        update_fields=[
            "delivery_status",
            "delivered_at",
            "delivery_error",
            "telegram_message_id",
            "updated_at",
        ]
    )
    if not is_sent and _is_retryable_result(results[0]):
        raise RetryableDeliveryError(error_message or "Transient Telegram delivery failure.")
    return notification


def staff_notification_text(notification: StaffNotification, *, venue_name: str = "") -> str:
    # Title and message are plain text built from venue and guest data; only
    # the <b> wrapper is markup (AA-024). ``venue_name``: in a network's bot
    # the reader may work in several venues (PQ-047).
    venue = f"📍 {_escape_html(venue_name)}\n" if venue_name else ""
    return (
        f"{venue}<b>{_escape_html(notification.title)}</b>\n"
        f"{_escape_html(notification.message)}"
    )


def _venue_name(bot_instance, partner_id) -> str:
    """The venue named in a staff message of a network's bot, else ""."""

    if not serves_network(bot_instance):
        return ""
    return Partner.objects.filter(id=partner_id).values_list("name", flat=True).first() or ""


def _staff_notification_markup(notification: StaffNotification):
    """«🏃 Иду» under a call nobody has taken yet (PQ-044)."""

    call = notification.guest_call
    if call is None or call.taken_by_id is not None:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=_("🏃 Иду"),
                    callback_data=f"staffcalltake:{notification.id.hex}",
                )
            ]
        ]
    )


# The staff call names, translated for each employee (PQ-040).
CALL_TARGET_TEXTS = {
    "waiter": INLINE_BUTTON_TEXTS["button_call_waiter_label"],
    "bartender": INLINE_BUTTON_TEXTS["button_call_bartender_label"],
    "hookah": INLINE_BUTTON_TEXTS["button_call_hookah_label"],
}


def _guest_call_role_targets(call_target: str) -> tuple[str, ...]:
    if call_target == "waiter":
        return ("waiter", "manager", "owner")
    if call_target == "bartender":
        return ("cashier", "manager", "owner")
    if call_target == "hookah":
        return ("hookah_master", "manager", "owner")
    raise GuestCallError(_("Неизвестный тип вызова персонала."))


def _employee_display_name(employee) -> str:
    if employee is None:
        return ""
    full_name = employee.user.get_full_name().strip()
    return full_name or employee.user.username


def _order_delivery_context_label(order) -> str:
    if order.channel == order.Channel.PICKUP:
        from apps.orders.services import requested_time_label

        return _("Самовывоз: {requested_time}", requested_time=requested_time_label(order))
    if order.channel == order.Channel.DELIVERY:
        from apps.orders.services import requested_time_label

        return (
            _(
                "Доставка: {requested_time}, {delivery_address}",
                requested_time=requested_time_label(order),
                delivery_address=_escape_html(order.delivery_address),
            )
        )
    if order.channel == order.Channel.SHIPPING:
        return (
            _(
                "Отправка: {shipping_carrier}, {shipping_destination}",
                shipping_carrier=_escape_html(order.get_shipping_carrier_display()),
                shipping_destination=_escape_html(order.shipping_destination),
            )
        )
    if order.table_id is not None:
        return _("Стол: #{number}", number=order.table.number)
    return _("Сценарий: заказ без привязки к столу")


def _remote_status_note(order, to_status: str) -> str:
    if order.channel not in order.REMOTE_CHANNELS:
        return ""
    prepaid = order.payment_timing == order.PaymentTiming.PREPAID
    if to_status == order.Status.ACCEPTED:
        return _(
            "Оплата подтверждена — готовим ваш заказ.",
        ) if prepaid else _(
            "Заказ принят — готовим.",
        )
    if to_status == order.Status.READY and order.channel == order.Channel.PICKUP:
        return _("Заказ готов — можно забирать.")
    if order.channel == order.Channel.SHIPPING:
        if to_status == order.Status.READY:
            return _("Заказ собран — скоро отправим.")
        if to_status == order.Status.DELIVERING:
            from apps.billing.remote_orders import tracking_link

            number = _escape_html(order.tracking_number)
            text = (
                _(
                    "Заказ отправлен: {shipping_carrier}, ТТН <code>{number}</code>.",
                    shipping_carrier=_escape_html(order.get_shipping_carrier_display()),
                    number=number,
                )
            )
            link = tracking_link(order.shipping_carrier, order.tracking_number)
            if link:
                text += _("\n<a href=\"{link}\">Отследить посылку</a>", link=_escape_html(link))
            return text + _("\nКогда заберёте посылку, нажмите «Получил(а)».")
        if to_status == order.Status.COMPLETED:
            return _("Заказ получен. Спасибо!")
    if order.channel == order.Channel.DELIVERY:
        if to_status == order.Status.READY:
            return _("Заказ собран — скоро передадим курьеру.")
        if to_status == order.Status.DELIVERING:
            return _("Заказ в пути — курьер уже едет к вам.")
        if to_status == order.Status.COMPLETED:
            return _("Заказ доставлен. Приятного аппетита!")
    if to_status == order.Status.CANCELED and prepaid and order.paid_at is None:
        from apps.integrations.poster.selectors import sent_to_register

        if sent_to_register(order):
            # The cashier rejected it (Poster v2, PQ-061): not «the money did
            # not come» — staff are told to return it.
            return _(
                "Заведение отклонило заказ. Если вы уже перевели деньги — заведение вернёт их.",
            )
        return (
            _(
                "Оплата не поступила, заказ отменён. Если вы переводили деньги, свяжитесь с "
                "заведением.",
            )
        )
    return ""


def send_guest_order_status_update(*, order, from_status: str, to_status: str):
    if not NotificationPreferenceRepository.guest_allows_order_updates(order.guest_id):
        return None

    from apps.notifications.tasks import send_guest_order_status_update_task

    transaction.on_commit(
        lambda: send_guest_order_status_update_task.delay(
            str(order.id),
            from_status,
            to_status,
        )
    )


def send_guest_order_status_update_now(
    *,
    order_id: str,
    from_status: str,
    to_status: str,
) -> bool:
    from apps.orders.models import Order

    try:
        order = (
            Order.objects.select_related(
                "partner",
                "guest__telegram_account",
                "table",
                "assigned_employee__user",
            )
            .get(id=order_id)
        )
    except Order.DoesNotExist:
        return False

    if not NotificationPreferenceRepository.guest_allows_order_updates(order.guest_id):
        return False
    if order.guest.is_anonymous:
        # Ordered through staff without the bot (PQ-052): nobody to tell.
        return False

    try:
        bot_instance = _active_partner_bot(order.partner_id)
        guest_chat_id = order.guest.telegram_account.telegram_id
    except NotificationDeliveryError:
        return False

    # The guest reads it in their language, whoever changed the status (PQ-040).
    with speaking_to_guest(order.guest):
        lines = [
            _("<b>Обновление по заказу #{public_id}</b>", public_id=order.public_id),
            _order_delivery_context_label(order),
            _("Новый статус: {status}", status=order.get_status_display()),
            _(
                "Оплата: {value}",
                value=_("получена") if order.paid_at else _("ещё не зафиксирована"),
            ),
            _(
                "Получение: {value}",
                value=_("подтверждено") if order.received_at else _("ещё не подтверждено"),
            ),
        ]
        if to_status == order.Status.ACCEPTED and order.assigned_employee_id:
            lines.append(
                _(
                    "Заказ взял в работу: {employee_display_name}",
                    employee_display_name=_escape_html(_employee_display_name(order.assigned_employee)),
                )
            )
        elif order.assigned_employee_id:
            lines.append(
                _(
                    "Ответственный: {employee_display_name}",
                    employee_display_name=_escape_html(_employee_display_name(order.assigned_employee)),
                )
            )

        if order.comment:
            lines.append(_("Комментарий: {comment}", comment=_escape_html(order.comment)))
        remote_note = _remote_status_note(order, to_status)
        if remote_note:
            lines.append(remote_note)

        message = (guest_chat_id, "\n".join(lines))
        if (
            order.channel == order.Channel.SHIPPING
            and to_status == order.Status.DELIVERING
            and order.status == order.Status.DELIVERING
        ):
            # The guest confirms the parcel is received (PQ-029, PQ-034).
            message += (
                InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=_("✅ Получил(а)"),
                                callback_data=f"guestorderconfirm:{order.public_id}",
                            )
                        ]
                    ]
                ),
            )
    results = async_to_sync(_send_telegram_messages)(bot_instance.token, [message])
    _remember_points(bot_instance, order.partner_id, results)
    _chat_id, is_sent, error_message, should_mark_blocked = _unpack_delivery_result(results[0])
    if should_mark_blocked:
        order.guest.telegram_account.is_blocked = True
        order.guest.telegram_account.save(update_fields=["is_blocked", "updated_at"])
    if not is_sent and _is_retryable_result(results[0]):
        # At least once (PQ-015): only a transient failure is retried; nothing
        # after a successful send raises, so a sent update is not repeated.
        raise RetryableDeliveryError(error_message or "Transient Telegram delivery failure.")
    return is_sent


def send_guest_refund_notice(refund) -> None:
    """Tell the guest about a refund after it is committed (PQ-037)."""

    from apps.notifications.tasks import send_guest_refund_notice_task

    transaction.on_commit(lambda: send_guest_refund_notice_task.delay(str(refund.id)))


def render_guest_refund_notice(refund) -> str:
    lines = [_(
        "<b>Возврат по счёту #{public_id}</b>",
        public_id=_escape_html(refund.bill.public_id),
    )]
    by_order: dict[str, list[str]] = {}
    refunded = list(
        refund.lines.select_related(
            "bill_item__order", "bill_item__order_item__menu_item",
            "bill_item__order_item__variant",
        ).order_by("created_at")
    )
    # The lines in the guest's language (catalog step 4).
    names = line_names_in([line.bill_item.order_item for line in refunded])
    for line, name in zip(refunded, names, strict=True):
        item = line.bill_item
        if item.order_item.item_name != item.item_name:
            name = item.item_name
        by_order.setdefault(item.order.public_id, []).append(
            f"{_escape_html(name)} × {item.quantity}"
        )
    for public_id, items in by_order.items():
        lines.append(_(
            "Заказ #{public_id}: {items}",
            public_id=_escape_html(public_id),
            items=', '.join(items),
        ))
    if refund.money_amount > 0 and refund.method != refund.Method.NONE:
        lines.append(
            _(
                "Деньги: {money_amount} грн — {method}.",
                money_amount=refund.money_amount,
                method=refund.get_method_display().lower(),
            )
        )
    if refund.bonus_returned > 0:
        lines.append(_("Бонусы вернулись: {bonus_returned}.", bonus_returned=refund.bonus_returned))
    if refund.cashback_revoked > 0:
        lines.append(_(
            "Кешбэк за возвращённое снят: {cashback_revoked}.",
            cashback_revoked=refund.cashback_revoked,
        ))
    lines.append(_("Причина: {reason_code}.", reason_code=refund.get_reason_code_display()))
    if refund.reason_text:
        lines.append(_escape_html(refund.reason_text))
    return "\n".join(lines)


def send_guest_refund_notice_now(refund_id: str) -> bool:
    from apps.billing.models import Refund

    refund = (
        Refund.objects.select_related("bill__primary_guest__telegram_account", "partner")
        .filter(id=refund_id)
        .first()
    )
    if refund is None:
        return False
    guest = refund.bill.primary_guest
    if guest is None:
        first_line = refund.lines.select_related("bill_item__order__guest").first()
        guest = first_line.bill_item.order.guest if first_line else None
    if guest is None or guest.telegram_account_id is None:
        return False
    try:
        bot_instance = _active_partner_bot(refund.partner_id)
    except NotificationDeliveryError:
        return False
    with speaking_to_guest(guest):
        text = render_guest_refund_notice(refund)
    results = async_to_sync(_send_telegram_messages)(
        bot_instance.token,
        [(guest.telegram_account.telegram_id, text)],
    )
    _remember_points(bot_instance, refund.partner_id, results)
    _chat_id, is_sent, error_message, should_mark_blocked = _unpack_delivery_result(results[0])
    if should_mark_blocked:
        guest.telegram_account.is_blocked = True
        guest.telegram_account.save(update_fields=["is_blocked", "updated_at"])
    if not is_sent and _is_retryable_result(results[0]):
        raise RetryableDeliveryError(error_message or "Transient Telegram delivery failure.")
    return is_sent


RESERVATION_NOTICE_KINDS = ("confirm", "changed", "reminder")


def send_reservation_notice(reservation_id, kind: str) -> None:
    """Tell the booking's guest after the commit (PQ-056): ``confirm`` — the
    booking is made, ``changed`` — a new time or table, ``reminder`` — soon."""

    from apps.notifications.tasks import send_reservation_notice_task

    transaction.on_commit(
        lambda: send_reservation_notice_task.delay(str(reservation_id), kind)
    )


def render_reservation_notice(booking, kind: str) -> str:
    title = {
        "confirm": _("<b>Бронь подтверждена</b>"),
        "changed": _("<b>Бронь изменена</b>"),
        "reminder": _("<b>Напоминаем о брони</b>"),
    }[kind]
    starts = timezone.localtime(booking.starts_at)
    return "\n".join([
        title,
        _("{venue}: стол {table}, {day} в {time}.",
          venue=_escape_html(booking.partner.name), table=booking.table.number,
          day=starts.strftime("%d.%m"), time=starts.strftime("%H:%M")),
        _("Гостей: {guests}.", guests=booking.guests),
    ])


def send_reservation_notice_now(reservation_id: str, kind: str) -> bool:
    """A booking still «Ждём» whose guest has the bot; else nothing is sent."""

    from apps.tables.models import Reservation

    if kind not in RESERVATION_NOTICE_KINDS:
        return False
    booking = (
        Reservation.objects.select_related("guest__telegram_account", "table", "partner")
        .filter(id=reservation_id, status=Reservation.Status.BOOKED)
        .first()
    )
    if booking is None or booking.guest is None or booking.guest.telegram_account_id is None:
        return False
    try:
        bot_instance = _active_partner_bot(booking.partner_id)
    except NotificationDeliveryError:
        return False
    guest = booking.guest
    with speaking_to_guest(guest):
        text = render_reservation_notice(booking, kind)
    results = async_to_sync(_send_telegram_messages)(
        bot_instance.token, [(guest.telegram_account.telegram_id, text)],
    )
    _remember_points(bot_instance, booking.partner_id, results)
    _chat_id, is_sent, error_message, should_mark_blocked = _unpack_delivery_result(results[0])
    if should_mark_blocked:
        guest.telegram_account.is_blocked = True
        guest.telegram_account.save(update_fields=["is_blocked", "updated_at"])
    if not is_sent and _is_retryable_result(results[0]):
        raise RetryableDeliveryError(error_message or "Transient Telegram delivery failure.")
    return is_sent


def tell_platform_about_new_business(partner_id) -> None:
    """After the commit (PQ-045): the platform owner learns of a new business
    through the platform bot; without its token or chat — nobody is told."""

    from apps.notifications.tasks import send_new_business_notice_task

    transaction.on_commit(lambda: send_new_business_notice_task.delay(str(partner_id)))


def render_new_business_notice(partner, bot, owner) -> str:
    from apps.partners.onboarding import admin_link

    account = owner.telegram_account if owner else None
    lines = [_("<b>Новый бизнес</b>"), _escape_html(partner.name)]
    if bot is not None:
        lines.append(_("Бот: @{bot}", bot=_escape_html(bot.username)))
    if owner is not None:
        lines.append(_("Владелец: {name}, Telegram ID {telegram_id}",
                       name=_escape_html(owner.user.get_full_name() or owner.user.username),
                       telegram_id=account.telegram_id if account else "—"))
    lines.append(_("Admin: {link}", link=_escape_html(admin_link(partner))))
    return "\n".join(lines)


def send_new_business_notice_now(partner_id: str) -> bool:
    token = django_settings.PLATFORM_BOT_TOKEN
    chat_id = django_settings.PLATFORM_OWNER_TELEGRAM_ID
    if not token or not chat_id:
        return False
    partner = Partner.objects.filter(id=partner_id).first()
    if partner is None:
        return False
    bot = BotInstance.objects.filter(partner=partner).order_by("created_at").first()
    owner = (
        EmployeeProfile.objects.select_related("user", "telegram_account")
        .filter(partner=partner, user__role="owner")
        .order_by("created_at")
        .first()
    )
    # The platform owner is no one's employee: the platform's language.
    with texts(default_language()):
        text = render_new_business_notice(partner, bot, owner)
    results = async_to_sync(_send_telegram_messages)(token, [(chat_id, text)])
    _chat_id, is_sent, error_message, _blocked = _unpack_delivery_result(results[0])
    if not is_sent and _is_retryable_result(results[0]):
        raise RetryableDeliveryError(error_message or "Transient Telegram delivery failure.")
    return is_sent


@transaction.atomic
def request_staff_assistance(
    *,
    partner_id,
    telegram_id: int,
    call_target: str,
    call_target_label: str,
    cooldown_seconds: int = 45,
) -> tuple[int, int]:
    # Validate the delivery channel up front so the guest never sees a
    # successful response when the venue bot is not actually able to notify staff.
    try:
        _active_partner_bot(partner_id)
    except NotificationDeliveryError as exc:
        raise GuestCallError(str(exc)) from exc

    table_session = get_active_table_session(partner_id=partner_id, telegram_id=telegram_id)
    if table_session is None:
        raise GuestCallError(
            _("Позвать персонал можно только после сканирования QR-кода стола.")
        )

    table_number = table_session.table.number
    recent_cutoff = timezone.now() - timedelta(seconds=cooldown_seconds)
    # Language-neutral: staff read the call in their own languages (PQ-040).
    dedupe_key = f"call:{call_target}:table:{table_number}"
    recent_duplicate_exists = StaffNotification.objects.filter(
        partner_id=partner_id,
        category=StaffNotification.Category.GUEST_CALL,
        created_at__gte=recent_cutoff,
        dedupe_key=dedupe_key,
    ).exists()
    if recent_duplicate_exists:
        raise GuestCallError(
            _("Похожий вызов уже был отправлен совсем недавно. Подождите немного.")
        )

    recipient_roles = _guest_call_role_targets(call_target)
    recipients = list(
        only_on_shift(  # PQ-066, step 3
            EmployeeProfile.objects.filter(
                partner_id=partner_id,
                is_active=True,
                bot_notifications_enabled=True,
                notify_on_guest_calls=True,
                telegram_account__isnull=False,
                user__role__in=recipient_roles,
                user__is_active=True,
                user__partner_id=partner_id,
            ),
            partner_id,
            table_id=table_session.table_id,  # PQ-067
        ).select_related("telegram_account", "user", "partner")
    )
    if not recipients:
        raise GuestCallError(
            _("Сейчас нет сотрудников с подключёнными Telegram-уведомлениями для этого вызова.")
        )

    guest_identity = table_session.guest.staff_label()
    label_text = CALL_TARGET_TEXTS.get(call_target)
    call = GuestCall.objects.create(
        partner_id=partner_id,
        table_session=table_session,
        guest=table_session.guest,
        table_number=table_number,
        call_target=call_target,
    )
    queued_count = 0
    for employee in recipients:
        with speaking_to_employee(employee):
            target = _(label_text) if label_text else call_target_label
            notification = StaffNotification.objects.create(
                partner_id=partner_id,
                employee=employee,
                category=StaffNotification.Category.GUEST_CALL,
                guest_call=call,
                dedupe_key=dedupe_key,
                title=_(
                    "Стол #{table_number} зовёт: {call_target}",
                    table_number=table_number,
                    call_target=target,
                ),
                message=_("Гость: {guest_identity}", guest_identity=guest_identity),
            )
        deliver_staff_notification(notification)
        queued_count += 1

    return table_number, queued_count


ANNOUNCE_GUEST_CALL_TAKEN_TASK = "notifications.announce_guest_call_taken"


def _employee_name(employee: EmployeeProfile) -> str:
    return employee.user.get_full_name().strip() or employee.user.username


@transaction.atomic
def take_guest_call(*, partner_id, notification_id, employee: EmployeeProfile) -> GuestCall:
    """An employee pressed «🏃 Иду» on a call (PQ-044): the first one takes it.

    Locks only the ``GuestCall`` row, so two presses at once take it once; a
    repeated press by the same employee is harmless. After commit the guest
    is told and the other employees' messages say who went.
    """

    if not (
        employee.is_active
        and employee.partner_id == partner_id
        and employee.user.is_active
        and employee.user.partner_id == partner_id
    ):
        raise GuestCallError(_("Принять вызов может только сотрудник этого заведения."))
    notification = (
        StaffNotification.objects.filter(
            id=notification_id,
            partner_id=partner_id,
            employee_id=employee.id,
            category=StaffNotification.Category.GUEST_CALL,
        )
        .only("guest_call_id")
        .first()
    )
    if notification is None or notification.guest_call_id is None:
        raise GuestCallError(_("Этот вызов уже нельзя принять."))
    # Lock the call row alone: after waiting for the lock PostgreSQL re-reads
    # only that row, so who took it is loaded after the lock, not joined.
    call = GuestCall.objects.select_for_update().get(
        id=notification.guest_call_id, partner_id=partner_id
    )
    if call.taken_by_id == employee.id:
        return call
    if call.taken_by_id is not None:
        taken_by = EmployeeProfile.objects.select_related("user").get(id=call.taken_by_id)
        raise GuestCallError(_("Уже идёт: {name}", name=_employee_name(taken_by)))
    now = timezone.now()
    call.taken_by = employee
    call.taken_at = now
    call.save(update_fields=["taken_by", "taken_at", "updated_at"])
    StaffNotification.objects.filter(guest_call=call, is_read=False).update(
        is_read=True, read_at=now, updated_at=now
    )
    transaction.on_commit(lambda: _queue_guest_call_taken(str(call.id)))
    return call


def _queue_guest_call_taken(call_id: str) -> None:
    from apps.notifications.tasks import announce_guest_call_taken_task

    announce_guest_call_taken_task.delay(call_id)


def announce_guest_call_taken_now(*, call_id) -> None:
    """Tell the guest someone is coming and mark the call in the other
    employees' messages. Telegram is called outside any transaction."""

    call = (
        GuestCall.objects.select_related(
            "guest__telegram_account", "taken_by__user", "partner"
        )
        .filter(id=call_id, taken_by__isnull=False)
        .first()
    )
    if call is None:
        return
    bot_instance = _active_partner_bot(call.partner_id)
    if call.guest_told_at is None:
        guest = call.guest
        with speaking_to_guest(guest):
            label = CALL_TARGET_TEXTS.get(call.call_target)
            text = _(
                "{call_target} идёт к вам, стол #{table_number}.",
                call_target=_(label) if label else call.call_target,
                table_number=call.table_number,
            )
        results = async_to_sync(_send_telegram_messages)(
            bot_instance.token, [(guest.telegram_account.telegram_id, text)]
        )
        _remember_points(bot_instance, call.partner_id, results)
        _chat_id, is_sent, error_message, _blocked = _unpack_delivery_result(results[0])
        if is_sent:
            GuestCall.objects.filter(id=call.id, guest_told_at__isnull=True).update(
                guest_told_at=timezone.now()
            )
        elif _is_retryable_result(results[0]):
            raise RetryableDeliveryError(error_message or "Transient Telegram delivery failure.")

    others = (
        StaffNotification.objects.select_related("employee__telegram_account", "employee__user")
        .filter(guest_call=call, telegram_message_id__isnull=False)
        .exclude(employee_id=call.taken_by_id)
    )
    name = _employee_name(call.taken_by)
    venue_name = _venue_name(bot_instance, call.partner_id)
    for notification in others:
        employee = notification.employee
        if employee is None or employee.telegram_account_id is None:
            continue
        with speaking_to_employee(employee):
            text = staff_notification_text(notification, venue_name=venue_name) + "\n" + _(
                "✓ Идёт: {name}", name=_escape_html(name)
            )
        try:
            async_to_sync(telegram_transport.edit_message_text)(
                bot_instance.token,
                chat_id=employee.telegram_account.telegram_id,
                message_id=notification.telegram_message_id,
                text=text,
            )
        except TelegramAPIError:
            # An old or deleted message cannot be edited; the call is taken anyway.
            continue


def notify_staff_about_parallel_visit(visit) -> int:
    """Tell staff that a new party started at a table whose previous visit is open.

    ADR-0007: the previous visit is not closed automatically; staff settle and
    close it. Recipients are the staff who receive billing requests.
    """

    recipients = list(
        only_on_shift(  # PQ-066, step 3
            EmployeeProfile.objects.filter(
                partner_id=visit.partner_id,
                is_active=True,
                bot_notifications_enabled=True,
                notify_on_billing_requests=True,
                telegram_account__isnull=False,
                user__role__in=("waiter", "cashier", "manager", "owner"),
                user__is_active=True,
                user__partner_id=visit.partner_id,
            ),
            visit.partner_id,
            table_id=visit.table_id,  # PQ-067
        ).select_related("telegram_account", "user")
    )
    table_number = visit.table.number
    queued_count = 0
    for employee in recipients:
        with speaking_to_employee(employee):
            notification = StaffNotification.objects.create(
                partner_id=visit.partner_id,
                employee=employee,
                category=StaffNotification.Category.TABLE_VISIT,
                title=_("Стол #{table_number}: новый визит", table_number=table_number),
                message=_(
                    "За столом #{table_number} начат новый визит, предыдущий не закрыт. "
                    "Рассчитайте и закройте предыдущий визит в разделе «Столы».",
                    table_number=table_number,
                ),
            )
        deliver_staff_notification(notification)
        queued_count += 1
    return queued_count


def notify_staff_about_order_problem(
    order, *, title: Callable[[], str], message: Callable[[], str]
) -> int:
    """Something staff must do by hand about an order — an order that did
    not reach the venue's Poster register (PQ-058). Goes to the staff who
    hear about this way of ordering, also when they mute new-order messages:
    the order waits for them. ``title`` and ``message`` are built per
    employee, in their language (PQ-040)."""

    recipients = EmployeeProfile.objects.filter(
        partner_id=order.partner_id,
        is_active=True,
        bot_notifications_enabled=True,
        telegram_account__isnull=False,
        user__is_active=True,
        user__partner_id=order.partner_id,
    )
    channel_field = EmployeeProfile.CHANNEL_NOTIFY_FIELDS.get(order.channel)
    if channel_field:
        recipients = recipients.filter(**{channel_field: True})
    queued_count = 0
    for employee in recipients.select_related("user", "telegram_account"):
        with speaking_to_employee(employee):
            notification = StaffNotification.objects.create(
                partner_id=order.partner_id,
                employee=employee,
                order=order,
                category=StaffNotification.Category.ORDER_STATUS_CHANGED,
                title=title(),
                message=message(),
            )
        deliver_staff_notification(notification)
        queued_count += 1
    return queued_count


def notify_partner_owners(
    *, partner_id, title: Callable[[], str], message: Callable[[], str]
) -> int:
    """A security alert to the venue owners linked to the staff bot.

    Owners are the users with an active owner admin profile or the owner role.
    The per-topic notification switches do not apply: the owner must know
    when payment details or rights change (AA-035). ``title`` and ``message``
    are built per owner, in their language (PQ-040).
    """

    recipients = EmployeeProfile.objects.filter(
        Q(user__admin_access_profile__is_partner_owner=True)
        | Q(user__role="owner"),
        partner_id=partner_id,
        is_active=True,
        telegram_account__isnull=False,
        user__is_active=True,
        user__partner_id=partner_id,
    ).distinct().select_related("user", "telegram_account")
    queued_count = 0
    for employee in recipients:
        with speaking_to_employee(employee):
            notification = StaffNotification.objects.create(
                partner_id=partner_id,
                employee=employee,
                category=StaffNotification.Category.SECURITY,
                title=title(),
                message=message(),
            )
        deliver_staff_notification(notification)
        queued_count += 1
    return queued_count


def notify_owners_about_transfer_details_change(*, settings, actor) -> int:
    username = getattr(actor, "username", "")
    details = settings.transfer_payment_details

    def message() -> str:
        return _(
            "Реквизиты для перевода изменил пользователь {who}.\n"
            "Новые реквизиты: {details}\n"
            "Если это сделали не вы — сразу верните реквизиты, смените пароль и проверьте "
            "доступы в Admin.",
            who=username or _("неизвестно"),
            details=details or _("(пусто)"),
        )

    return notify_partner_owners(
        partner_id=settings.partner_id,
        title=lambda: _("Изменены реквизиты для оплаты"),
        message=message,
    )


def notify_staff_about_billing_request(billing_request) -> int:
    recipients = list(
        only_on_shift(  # PQ-066, step 3
            EmployeeProfile.objects.filter(
                partner_id=billing_request.partner_id,
                is_active=True,
                bot_notifications_enabled=True,
                notify_on_billing_requests=True,
                telegram_account__isnull=False,
                user__role__in=("waiter", "cashier", "manager", "owner"),
                user__is_active=True,
                user__partner_id=billing_request.partner_id,
            ),
            billing_request.partner_id,
            table_id=billing_request.table_id,  # PQ-067
        ).select_related("telegram_account", "user")
    )
    if not recipients:
        return 0

    guest_identity = billing_request.guest.staff_label()
    queued_count = 0
    for employee in recipients:
        with speaking_to_employee(employee):
            lines = [
                _("Тип: {request_type}", request_type=billing_request.get_request_type_display()),
                _("Стол: #{number}", number=billing_request.table.number),
                _("Гость: {guest_identity}", guest_identity=guest_identity),
            ]
            if billing_request.bill_id:
                lines.append(
                    _(
                        "Подготовлен счёт #{public_id} на {total} грн",
                        public_id=billing_request.bill.public_id,
                        total=billing_request.bill.total_amount,
                    )
                )
            notification = StaffNotification.objects.create(
                partner_id=billing_request.partner_id,
                employee=employee,
                category=StaffNotification.Category.BILLING_REQUEST,
                title=_("Стол #{number} просит счёт", number=billing_request.table.number),
                message="\n".join(lines),
            )
        deliver_staff_notification(notification)
        queued_count += 1
    return queued_count


@transaction.atomic
def send_broadcast_campaign(campaign: BroadcastCampaign) -> BroadcastCampaign:
    """Queue a campaign. Re-queueing reaches only guests not yet attempted."""

    campaign = BroadcastCampaign.objects.select_for_update().get(id=campaign.id)
    if campaign.status in {
        BroadcastCampaign.Status.SCHEDULED,
        BroadcastCampaign.Status.SENDING,
        BroadcastCampaign.Status.SENT,
    }:
        return campaign

    campaign.status = BroadcastCampaign.Status.SCHEDULED
    campaign.delivery_started_at = None
    campaign.sent_at = None
    campaign.last_error = ""
    campaign.save(
        update_fields=[
            "status",
            "delivery_started_at",
            "sent_at",
            "last_error",
            "updated_at",
        ]
    )
    _enqueue_broadcast_task(campaign.id)
    return campaign


def _enqueue_broadcast_task(campaign_id) -> None:
    from apps.notifications.tasks import send_broadcast_campaign_task

    transaction.on_commit(lambda: send_broadcast_campaign_task.delay(str(campaign_id), ""))


def send_broadcast_campaign_now(
    campaign: BroadcastCampaign,
    *,
    after_guest_id: str = "",
) -> BroadcastCampaign:
    """Send one batch of a campaign; queue the next batch if work remains.

    Delivery contract (PQ-014, AA-008): every guest receives a campaign at most
    once. The audience is recorded as ``BroadcastDelivery`` rows when sending
    starts; a batch is claimed in a short transaction, sent with no
    transaction open, and every outcome is stored in its own short
    transaction. Duplicate or retried tasks and parallel workers only claim
    rows that are still ``pending``.

    ``after_guest_id`` is accepted for tasks queued before this contract (the
    old cursor); it limits the recorded audience to guests after it.
    """

    started = _start_broadcast(campaign.id, legacy_after_guest_id=after_guest_id)
    if started is None:
        return BroadcastCampaign.objects.get(id=campaign.id)

    try:
        if _network_points_of(started) is not None:
            # To the whole network: only its bot reaches guests of every venue.
            bot_instance = network_bot(
                Partner.objects.values_list("network_id", flat=True).get(id=started.partner_id)
            )
            if bot_instance is None or not bot_instance.has_usable_token:
                raise NotificationDeliveryError(
                    _("У сети нет бота сети: выберите его в настройках сети.")
                )
        else:
            bot_instance = _active_partner_bot(started.partner_id)
    except NotificationDeliveryError as exc:
        return _fail_broadcast(started.id, str(exc))

    claim_token, deliveries = _claim_broadcast_batch(started.id)
    if deliveries:
        _send_claimed_broadcast_batch(
            campaign=started,
            token=bot_instance.token,
            claim_token=claim_token,
            deliveries=deliveries,
        )

    return _advance_broadcast(started.id)


@transaction.atomic
def _start_broadcast(campaign_id, *, legacy_after_guest_id: str = ""):
    """Lock the campaign, record its audience once, return it if sendable."""

    campaign = BroadcastCampaign.objects.select_for_update().get(id=campaign_id)
    if campaign.status in {BroadcastCampaign.Status.SENT, BroadcastCampaign.Status.FAILED}:
        return None

    has_deliveries = campaign.deliveries.exists()
    if campaign.status != BroadcastCampaign.Status.SENDING:
        _record_broadcast_audience(campaign)
        campaign.status = BroadcastCampaign.Status.SENDING
        campaign.delivery_started_at = timezone.now()
        campaign.last_error = ""
        campaign.sent_at = None
        campaign.save(
            update_fields=[
                "status",
                "delivery_started_at",
                "last_error",
                "sent_at",
                "updated_at",
            ]
        )
    elif not has_deliveries:
        # A campaign that was mid-way under the old cursor-based sender.
        if legacy_after_guest_id:
            _record_broadcast_audience(campaign, after_guest_id=legacy_after_guest_id)
        elif campaign.delivered_count or campaign.failed_count:
            _fail_locked_broadcast(
                campaign,
                "Sending was interrupted by the delivery upgrade; not resumed to "
                "avoid duplicate messages.",
            )
            return None
        else:
            _record_broadcast_audience(campaign)

    if not campaign.deliveries.exists():
        _fail_locked_broadcast(campaign, _("Нет гостей, которым можно отправить рассылку."))
        return None
    return campaign


def _network_points_of(campaign: BroadcastCampaign) -> list | None:
    """The venues of a whole-network campaign (PQ-047); None for a venue's own."""

    if not campaign.whole_network:
        return None
    network_id = (
        Partner.objects.filter(id=campaign.partner_id).values_list("network_id", flat=True).first()
    )
    if network_id is None:
        return None
    return list(
        Partner.objects.filter(network_id=network_id, status=Partner.Status.ACTIVE).values_list(
            "id", flat=True
        )
    )


def _network_marketing_guests(partner_ids):
    """Guests of these venues who take campaigns: one profile per person (a
    guest of three venues gets a network campaign once), and nobody who opted
    out at any of them."""

    opted_out = (
        GuestProfile.objects.filter(partner_id__in=partner_ids)
        .exclude(
            id__in=NotificationPreferenceRepository.marketing_guests_for(partner_ids).values("id")
        )
        .values("telegram_account_id")
    )
    return (
        NotificationPreferenceRepository.marketing_guests_for(partner_ids)
        .exclude(telegram_account_id__in=opted_out)
        .exclude(telegram_account__is_blocked=True)
    )


def _record_network_audience(campaign: BroadcastCampaign, partner_ids) -> int:
    seen: set = set()
    deliveries = []
    for guest in _network_marketing_guests(partner_ids).order_by("telegram_account_id", "id"):
        if guest.telegram_account_id in seen:
            continue
        seen.add(guest.telegram_account_id)
        deliveries.append(
            BroadcastDelivery(partner_id=campaign.partner_id, campaign=campaign, guest=guest)
        )
    BroadcastDelivery.objects.bulk_create(deliveries, ignore_conflicts=True, batch_size=1000)
    return len(deliveries)


def _record_broadcast_audience(campaign: BroadcastCampaign, *, after_guest_id: str = "") -> int:
    network_points = _network_points_of(campaign)
    if network_points is not None:
        return _record_network_audience(campaign, network_points)
    created = 0
    cursor = after_guest_id or None
    while True:
        guests = NotificationPreferenceRepository.marketing_guests_batch(
            campaign.partner_id,
            after_guest_id=cursor,
            limit=1000,
        )
        if not guests:
            return created
        BroadcastDelivery.objects.bulk_create(
            [
                BroadcastDelivery(
                    partner_id=campaign.partner_id,
                    campaign=campaign,
                    guest=guest,
                )
                for guest in guests
            ],
            ignore_conflicts=True,
        )
        created += len(guests)
        cursor = str(guests[-1].id)


def _fail_broadcast(campaign_id, error: str) -> BroadcastCampaign:
    with transaction.atomic():
        campaign = BroadcastCampaign.objects.select_for_update().get(id=campaign_id)
        if campaign.status != BroadcastCampaign.Status.SENDING:
            return campaign
        _fail_locked_broadcast(campaign, error)
        return campaign


def _fail_locked_broadcast(campaign: BroadcastCampaign, error: str) -> None:
    _refresh_broadcast_counters(campaign)
    campaign.status = BroadcastCampaign.Status.FAILED
    campaign.last_error = error
    campaign.save(
        update_fields=[
            "status",
            "last_error",
            "delivered_count",
            "failed_count",
            "unknown_count",
            "updated_at",
        ]
    )


@transaction.atomic
def _claim_broadcast_batch(campaign_id):
    claim_token = uuid.uuid4()
    pending_ids = list(
        BroadcastDelivery.objects.select_for_update(skip_locked=True)
        .filter(campaign_id=campaign_id, status=BroadcastDelivery.Status.PENDING)
        .order_by("guest_id")
        .values_list("id", flat=True)[:BROADCAST_BATCH_SIZE]
    )
    if not pending_ids:
        return claim_token, []
    BroadcastDelivery.objects.filter(
        id__in=pending_ids,
        status=BroadcastDelivery.Status.PENDING,
    ).update(
        status=BroadcastDelivery.Status.SENDING,
        claim_token=claim_token,
        claimed_at=timezone.now(),
        updated_at=timezone.now(),
    )
    deliveries = list(
        BroadcastDelivery.objects.select_related("guest__telegram_account")
        .filter(claim_token=claim_token, status=BroadcastDelivery.Status.SENDING)
        .order_by("guest_id")
    )
    return claim_token, deliveries


def _send_claimed_broadcast_batch(*, campaign, token, claim_token, deliveries) -> None:
    # Eligibility is rechecked right before sending: a guest who opted out or
    # blocked the bot since the audience was recorded is skipped.
    network_points = _network_points_of(campaign)
    eligible = (
        _network_marketing_guests(network_points)
        if network_points is not None
        else NotificationPreferenceRepository.marketing_guests(campaign.partner_id)
    )
    eligible_ids = set(
        eligible.filter(id__in=[delivery.guest_id for delivery in deliveries])
        .exclude(telegram_account__is_blocked=True)
        .values_list("id", flat=True)
    )
    to_send = []
    for delivery in deliveries:
        if delivery.guest_id in eligible_ids:
            to_send.append(delivery)
        else:
            _finish_broadcast_delivery(
                delivery.id,
                claim_token,
                status=BroadcastDelivery.Status.SKIPPED,
                error=_("Гость больше не получает рассылки."),
            )
    if not to_send:
        return

    by_chat_id = {delivery.guest.telegram_account.telegram_id: delivery for delivery in to_send}
    recorded: set = set()

    def record(result) -> None:
        chat_id, is_sent, error_message, should_mark_blocked = _unpack_delivery_result(result)
        delivery = by_chat_id.get(chat_id)
        if delivery is None or delivery.id in recorded:
            return
        recorded.add(delivery.id)
        if is_sent:
            status = BroadcastDelivery.Status.SENT
        elif _is_retryable_result(result):
            # Telegram may have delivered it; at most once means no resend.
            status = BroadcastDelivery.Status.UNKNOWN
        else:
            status = BroadcastDelivery.Status.FAILED
        _finish_broadcast_delivery(delivery.id, claim_token, status=status, error=error_message)
        if should_mark_blocked:
            TelegramAccount.objects.filter(telegram_id=chat_id).update(
                is_blocked=True,
                updated_at=timezone.now(),
            )

    results = async_to_sync(_send_telegram_messages)(
        token,
        [(chat_id, campaign.message) for chat_id in by_chat_id],
        on_result=sync_to_async(record),
    )
    for result in results:
        record(result)


def _finish_broadcast_delivery(delivery_id, claim_token, *, status, error: str = "") -> None:
    BroadcastDelivery.objects.filter(
        id=delivery_id,
        claim_token=claim_token,
        status=BroadcastDelivery.Status.SENDING,
    ).update(
        status=status,
        error=error,
        finished_at=timezone.now(),
        updated_at=timezone.now(),
    )


def _advance_broadcast(campaign_id) -> BroadcastCampaign:
    """Update counters; queue the next batch or finalize the campaign."""

    with transaction.atomic():
        campaign = BroadcastCampaign.objects.select_for_update().get(id=campaign_id)
        if campaign.status != BroadcastCampaign.Status.SENDING:
            return campaign
        # Rows only move from open to finished, so read the open rows first:
        # counters read afterwards include every row seen as finished here.
        open_statuses = set(
            campaign.deliveries.filter(
                status__in=[BroadcastDelivery.Status.PENDING, BroadcastDelivery.Status.SENDING]
            ).values_list("status", flat=True)
        )
        _refresh_broadcast_counters(campaign)
        if BroadcastDelivery.Status.PENDING in open_statuses:
            campaign.save(
                update_fields=["delivered_count", "failed_count", "unknown_count", "updated_at"]
            )
            _enqueue_next_broadcast_batch(campaign.id)
            return campaign
        if BroadcastDelivery.Status.SENDING in open_statuses:
            # Another worker still owns a batch; it finalizes when done, and
            # recovery handles it if that worker died.
            campaign.save(
                update_fields=["delivered_count", "failed_count", "unknown_count", "updated_at"]
            )
            return campaign
        _finalize_locked_broadcast(campaign)
        return campaign


def _enqueue_next_broadcast_batch(campaign_id) -> None:
    from apps.notifications.tasks import send_broadcast_campaign_task

    transaction.on_commit(lambda: send_broadcast_campaign_task.delay(str(campaign_id), ""))


def _refresh_broadcast_counters(campaign: BroadcastCampaign) -> None:
    counts = campaign.deliveries.aggregate(
        sent=Count("id", filter=Q(status=BroadcastDelivery.Status.SENT)),
        failed=Count("id", filter=Q(status=BroadcastDelivery.Status.FAILED)),
        unknown=Count("id", filter=Q(status=BroadcastDelivery.Status.UNKNOWN)),
    )
    campaign.delivered_count = counts["sent"]
    campaign.failed_count = counts["failed"]
    campaign.unknown_count = counts["unknown"]
    last_failure = (
        campaign.deliveries.filter(
            status__in=[BroadcastDelivery.Status.FAILED, BroadcastDelivery.Status.UNKNOWN]
        )
        .exclude(error="")
        .order_by("-finished_at")
        .values_list("error", flat=True)
        .first()
    )
    if last_failure:
        campaign.last_error = last_failure


def _finalize_locked_broadcast(campaign: BroadcastCampaign) -> None:
    campaign.sent_at = timezone.now()
    if campaign.delivered_count == 0:
        campaign.status = BroadcastCampaign.Status.FAILED
        if not campaign.last_error:
            campaign.last_error = _("Рассылка не дошла ни до одного гостя.")
    else:
        campaign.status = BroadcastCampaign.Status.SENT
    campaign.save(
        update_fields=[
            "sent_at",
            "status",
            "last_error",
            "delivered_count",
            "failed_count",
            "unknown_count",
            "updated_at",
        ]
    )


def recover_stalled_broadcast_campaigns(*, now=None) -> int:
    """Periodic recovery for broadcasts whose worker or task was lost.

    Expired ``sending`` claims become ``unknown`` (never resent). A sending
    campaign with pending rows and no recent claim gets a new task; one with
    no open rows is finalized. Returns the number of campaigns touched.
    """

    now = now or timezone.now()
    expired_before = now - BROADCAST_CLAIM_LEASE
    BroadcastDelivery.objects.filter(
        status=BroadcastDelivery.Status.SENDING,
        claimed_at__lt=expired_before,
    ).update(
        status=BroadcastDelivery.Status.UNKNOWN,
        error="The worker stopped before recording the result; not resent.",
        finished_at=now,
        updated_at=now,
    )
    touched = 0
    sending = BroadcastCampaign.objects.filter(status=BroadcastCampaign.Status.SENDING).annotate(
        last_claim=Max("deliveries__claimed_at"),
        open_sending=Count(
            "deliveries",
            filter=Q(deliveries__status=BroadcastDelivery.Status.SENDING),
        ),
    )
    for campaign in sending:
        if campaign.open_sending:
            continue
        last_activity = campaign.last_claim or campaign.delivery_started_at or campaign.updated_at
        if last_activity and last_activity >= expired_before:
            continue
        _advance_broadcast(campaign.id)
        touched += 1
    return touched


def process_scheduled_broadcast_campaigns() -> int:
    processed_count = 0
    for campaign in BroadcastCampaignRepository.due_scheduled():
        send_broadcast_campaign(campaign)
        processed_count += 1
    return processed_count
