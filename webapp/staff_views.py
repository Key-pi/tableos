"""Telegram Mini App for staff (PQ-048, stage 2): open orders and guest calls.

The same actions as the bot's work mode (PQ-044), through the same services:
statuses (``transition_order_status``, ``cancel_order``), the transfer check
(``confirm_transfer`` / ``reject_transfer``), payment on receipt
(``record_payment_on_receipt`` / ``cancel_unpaid_remote_order``), the ТТН
(``mark_order_shipped``), «Иду» on a call (``take_guest_call``). Which actions
an order offers is ``apps/billing/staff_actions.py:staff_order_actions`` —
the same list as the bot's buttons; it is checked again before acting, so a
screen that is out of date cannot do what the order no longer allows.
Bills, tables, quick sales and reports stay in the bot for now.
"""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from functools import wraps

from django.db.models import Count, Max
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.csrf import csrf_exempt

from apps.billing import staff_actions as actions
from apps.billing.models import Payment
from apps.billing.remote_orders import (
    awaits_payment_on_receipt,
    awaits_transfer_check,
    cancel_unpaid_remote_order,
    confirm_transfer,
    map_link,
    mark_order_shipped,
    record_payment_on_receipt,
    reject_transfer,
    shipping_cost_label,
    tracking_link,
)
from apps.billing.repositories import BillingRequestRepository
from apps.billing.services import BillingServiceError, cancel_order, register_refunds
from apps.billing.staff_actions import (
    DELIVERY_STATUS_LABELS,
    SHIPPING_STATUS_LABELS,
    STATUS_LABELS,
    describe_order_action,
    staff_order_actions,
)
from apps.bonuses.services import BonusServiceError
from apps.employees.invites import roles_invitable_by
from apps.notifications.models import StaffNotification
from apps.notifications.services import GuestCallError, take_guest_call
from apps.orders.models import Order
from apps.orders.repositories import OrderRepository
from apps.orders.selectors import get_open_orders_for_partner
from apps.orders.services import (
    OrderFlowError,
    is_order_paid,
    is_order_received,
    requested_time_label,
    transition_order_status,
)
from apps.partners.branding import brand_from, brand_of
from apps.partners.models import PartnerBotSettings
from apps.tables.floor_plan import table_alerts
from apps.tables.reservations import ReservationError
from apps.tables.services import TableSessionError
from bot.services.staff_rights import (
    can_manage_billing,
    can_manage_reservations,
    can_quick_sale,
    can_take_table_orders,
    can_view_day_report,
    can_view_tables,
)
from core.i18n import N_, _, texts
from webapp.context import WebAppDenied, find_bot
from webapp.staff_context import StaffRequest, staff_request
from webapp.views import _body, _denied, _error, _money, _text

STAFF_TEXTS = {
    "title": N_("Рабочий режим"),
    "orders": N_("Открытые заказы"),
    "calls": N_("Вызовы"),
    "no_orders": N_("Сейчас открытых заказов нет."),
    "no_calls": N_("Вызовов нет."),
    "all": N_("Все"),
    "new": N_("Новый"),
    "go": N_("🏃 Иду"),
    "taken": N_("Уже идёт: {name}"),
    "table": N_("Стол {number}"),
    "phone": N_("Телефон"),
    "address": N_("Адрес"),
    "map": N_("Открыть на карте"),
    "recipient": N_("Получатель"),
    "shipping_cost": N_("Пересылка"),
    "tracking": N_("ТТН"),
    "tracking_prompt": N_("Номер ТТН"),
    "comment": N_("Комментарий"),
    "assignee": N_("Взял в работу"),
    "received": N_("Гость подтвердил получение"),
    "total": N_("Сумма"),
    "payment": N_("Оплата"),
    "minutes": N_("{minutes} мин"),
    "confirm": N_("Подтвердить"),
    "back": N_("Назад"),
    "change_point": N_("Сменить заведение"),
    "updated": N_("Готово"),
    "stale": N_("Заказ уже обновлён, показываю актуальный статус"),
    "error": N_("Что-то пошло не так. Попробуйте ещё раз."),
    "retry": N_("Повторить"),
    "currency": N_("грн"),
    "sound_on": N_("🔔 Звук новых заказов"),
    "bills": N_("Счета"),
    "bonuses": N_("Бонусы"),
    "tables": N_("Столы"),
    "no_bills": N_("Открытых счетов и запросов нет."),
    "no_tables": N_("Сейчас за столами никого нет."),
    "plan_free": N_("Свободен"),
    "plan_busy": N_("Гости"),
    "plan_bill": N_("Просят счёт"),
    "plan_call": N_("Зовут"),
    "plan_unplaced": N_("Не на схеме"),
    "table_free": N_("Стол {number} свободен."),
    "order_for_table": N_("Заказ на стол {number}"),
    "order_code_hint": N_("Код гостя — если назвал: бонусы начислятся ему"),
    "send_order": N_("Отправить на кухню и бар"),
    "add_order": N_("＋ Заказ"),
    "bill_requests": N_("Просят счёт"),
    "open_bills": N_("Открытые счета"),
    "unbilled": N_("Заказов без счёта: {count}"),
    "paid": N_("Оплачено"),
    "remaining": N_("К оплате"),
    "bonus_offer": N_("У гостя {balance} бонусов — можно списать до {amount} грн."),
    "removed": N_("Убрано позиций: {count} (см. историю счёта)"),
    "process": N_("Обработан"),
    "cancel_request": N_("Отменить запрос"),
    "open_bill": N_("Открыть счёт"),
    "visit": N_("Визит с {since}"),
    "guests": N_("Гостей: {count}"),
    # The people of a company at a table (PQ-009, step 2).
    "headcount": N_("Гостей за столом"),
    "order_for": N_("Для кого"),
    "new_guest": N_("＋ Новый гость"),
    # The settlement editor (PQ-009, step 3).
    "settle": N_("🧾 Рассчитать"),
    "settle_title": N_("Стол {number} · расчёт"),
    "settle_shared": N_("Общее"),
    "settle_shared_hint": N_("Делят поровну — отметьте, кто"),
    "settle_per_guest": N_("по {amount}"),
    "settle_done": N_("Готово"),
    "settle_paid": N_("✓ рассчитан"),
    "settle_pick_hint": N_("Отметьте позиции, затем нажмите колонку того, кто за них платит."),
    "settle_picked": N_("Отмечено: {count}. Нажмите колонку того, кто за них платит."),
    "settle_pick_all": N_("Отметить все"),
    "settle_unpick": N_("Снять отметки"),
    "settle_drop": N_("Перенести сюда"),
    "settle_paid_fold": N_("Уже оплачено · {count} поз."),
    "settle_table_total": N_("К оплате за столом"),
    "settle_step_layout": N_("1 · Разложить"),
    "settle_step_pay": N_("2 · Оплатить"),
    "settle_with_bot": N_("с ботом"),
    "settle_without_bot": N_("без бота"),
    "settle_with_share": N_("с долей общего {amount}"),
    "guest_unbilled": N_("без счёта {amount}"),
    "guest_to_pay": N_("к оплате {amount}"),
    "settle_relayout": N_("Разложить заново"),
    "settle_new_lines": N_("Есть позиции без счёта — разложите их."),
    "not_billed": N_("Без счёта: {count} на {total} грн"),
    "shared_bill": N_("Общий счёт"),
    "issue_bill": N_("Выставить счёт"),
    "personal_bills": N_("Счёт каждому"),
    "close_visit": N_("Закрыть визит"),
    "close_visit_confirm": N_("Закрыть визит? Стол освободится, гости больше не смогут заказать."),
    "pick_reason": N_("Выберите причину."),
    "refund": N_("↩️ Возврат"),
    "refunded": N_("уже возвращено"),
    "refund_amounts": N_("Гостю вернётся {money} грн и {bonus} бонусов."),
    "restock": N_("Вернуть товар на склад"),
    "refund_reason": N_("Причина возврата?"),
    "refund_method": N_("Как вернёте деньги гостю?"),
    "pick_lines": N_("Отметьте, что вернуть."),
    "next": N_("Дальше →"),
    "find_order": N_("Найти заказ по номеру"),
    "order_number": N_("Номер заказа"),
    "change_bill": N_("Убрать позицию (останется в истории счёта) или отменить заказ целиком:"),
    "remove_line_q": N_("Убрать «{name}» из счёта?"),
    "cancel_order": N_("Отменить заказ #{id}"),
    "void_bill": N_("Аннулировать"),
    "sale": N_("Продажа"),
    "report": N_("Отчёт дня"),
    # Shifts of the staff (PQ-066): webapp/staff_schedule.py.
    "schedule": N_("Мой график"),
    "no_shifts": N_("Смен пока нет."),
    "shift_now": N_("сейчас"),
    "clock_in": N_("▶️ Начать смену"),
    "clock_out": N_("⏹ Закончить смену"),
    "customer_code": N_("Код клиента"),
    "customer_code_hint": N_("Код клиента — для бонусов; без кода — анонимная продажа"),
    "sale_redeem": N_("Списать бонусы: до {amount} грн"),
    "sale_bonus": N_("Гостю начислится бонусов: {bonus}"),
    "sale_confirm": N_("Провести продажу"),
    # A sale at the counter is paid at once (PQ-054): the cashier presses how.
    "sale_cash": N_("Наличные"),
    "sale_card": N_("Карта"),
    # A bill paid in equal parts (PQ-009).
    "split_equally": N_("➗ Поровну"),
    "split_how": N_("На сколько частей делить счёт?"),
    "split_title": N_("Поровну на {parts}"),
    "split_part": N_("Часть {number}"),
    "split_undo": N_("Не делить"),
    # Variants and add-ons in the sale (catalog step 2), as the guest's page.
    "price_from": N_("от {price}"),
    "left": N_("ост. {count}"),
    "variant": N_("Вариант"),
    "required": N_("обязательно"),
    "any_number": N_("можно несколько"),
    "up_to": N_("до {count}"),
    "add_for": N_("Добавить · {price}"),
    "choose_variant": N_("Выберите вариант."),
    "choose_group": N_("Выберите: {group}."),
    "at_most": N_("{group}: не больше {count}."),
    "clear": N_("Очистить"),
    "to_pay": N_("К оплате"),
    # Design pass, 2026-11-19: the receipt beside the menu, the report's details.
    "receipt": N_("Чек"),
    "tap_to_add": N_("Нажмите на позицию — она появится здесь."),
    "sale_lines": N_("{count} поз."),
    "to_cart": N_("Оформить ↓"),
    "orders_tab": N_("Заказы"),
    "report_details": N_("Подробнее"),
    "by_channel": N_("По способам заказа"),
    "by_method": N_("Методы оплаты"),
    "by_staff": N_("По сотрудникам"),
    "invite": N_("Пригласить сотрудника"),
    "invite_role": N_("С какой ролью? Ссылка будет одноразовой и проработает 24 часа."),
    "invite_ready": N_(
        "Отправьте эту ссылку сотруднику. Когда он нажмёт «Start», бот пришлёт вам "
        "кнопки «Подтвердить» и «Отклонить».",
    ),
    "share": N_("📤 Переслать ссылку"),
    "copy": N_("Скопировать"),
    "copied": N_("Ссылка скопирована"),
    # Reservations (PQ-052, step 3).
    "plan_reserved": N_("Бронь"),
    "plan_late": N_("Опаздывают"),
    "plan_view": N_("Схема"),
    "bookings": N_("Бронь"),
    "book": N_("＋ Забронировать"),
    "new_order": N_("Новый заказ"),
    "new_booking": N_("Новая бронь"),
    "edit_booking": N_("Изменить"),
    "seat": N_("Пришли"),
    "no_show": N_("Не пришли"),
    "cancel_booking": N_("Отменить бронь"),
    "cancel_booking_q": N_("Отменить бронь «{name}» на {time}?"),
    "no_show_q": N_("Отметить, что «{name}» не пришли?"),
    "seat_here_q": N_("За столом {number} уже сидят. Это гости брони «{name}»?"),
    "booked_soon_q": N_(
        "Стол {number} забронирован на {time}: {name}, гостей {guests}. Посадить других гостей?"
    ),
    "no_bookings": N_("На этот день броней нет."),
    "today": N_("Сегодня"),
    "f_table": N_("Стол"),
    "f_date": N_("Дата"),
    "f_time": N_("Время"),
    "f_minutes": N_("Длительность"),
    "f_guests": N_("Гостей"),
    "f_name": N_("Имя"),
    "booking_code_hint": N_(
        "Код клиента — если гость с ботом: имя и телефон из профиля, бот пришлёт "
        "подтверждение и напоминание"
    ),
    "hours": N_("{hours} ч"),
    "save": N_("Сохранить"),
    "unbilled_hint": N_("Гости ещё не просили счёт. Счёт по этим заказам — в карточке стола."),
    "to_tables": N_("К столам"),
}


def _labels_for(order: Order) -> dict[str, str]:
    if order.channel == Order.Channel.DELIVERY:
        return DELIVERY_STATUS_LABELS
    if order.channel == Order.Channel.SHIPPING:
        return SHIPPING_STATUS_LABELS
    return STATUS_LABELS


def _action_json(order: Order, code: str) -> dict:
    text = describe_order_action(order, code)
    data = {"code": code, "label": text.label}
    if text.style:
        data["style"] = text.style
    if text.confirm:
        data["confirm"] = text.confirm
    if text.needs_tracking:
        data["input"] = "tracking"
    return data


def _payment_label(order: Order) -> str:
    """As the bot's order card (``bot/handlers/staff.py:_order_payment_label``)."""

    bonus_note = _(" (ещё {bonus_spent} бонусами)", bonus_spent=order.bonus_spent) \
        if order.bonus_spent else ""
    if awaits_transfer_check(order):
        return _(
            "ждёт подтверждения перевода {to_transfer} грн{bonus_note}",
            to_transfer=order.total_amount - order.bonus_spent, bonus_note=bonus_note,
        )
    if awaits_payment_on_receipt(order):
        return _(
            "при получении, {to_pay} грн{bonus_note}",
            to_pay=order.total_amount - order.bonus_spent, bonus_note=bonus_note,
        )
    return _("Оплачен") if is_order_paid(order) else _("Не оплачен")


def _place(order: Order) -> str:
    if order.channel == Order.Channel.PICKUP:
        return _("Самовывоз")
    if order.channel == Order.Channel.DELIVERY:
        return _("Доставка")
    if order.channel == Order.Channel.SHIPPING:
        return _("Почта")
    if order.table_id is not None:
        return _("Стол {number}", number=order.table.number)
    return _("Вне стола")


def _order_json(order: Order, *, now) -> dict:
    remote = order.channel in Order.REMOTE_CHANNELS
    assignee = order.assigned_employee
    data = {
        "id": order.public_id,
        "status": order.status,
        "status_label": order.get_status_display(),
        "channel": order.channel,
        "place": _place(order),
        "when": requested_time_label(order) if order.channel in (
            Order.Channel.PICKUP, Order.Channel.DELIVERY
        ) else "",
        "minutes": max(0, int((now - order.created_at).total_seconds() // 60)),
        "created": order.created_at.isoformat(),
        "total": _money(order.total_amount),
        "payment": _payment_label(order),
        "paid": is_order_paid(order),
        "guest": order.guest.staff_label(),
        "phone": order.guest.phone if remote else "",
        "items": [
            {"name": item.item_name, "quantity": item.quantity} for item in order.items.all()
        ],
        "comment": order.comment,
        "assignee": (assignee.user.get_full_name().strip() or assignee.user.username)
        if assignee is not None else "",
        "received": is_order_received(order) and order.status != Order.Status.COMPLETED,
        "actions": [_action_json(order, code) for code in staff_order_actions(order)],
        # Refund of a paid order (PQ-037): the right is checked when it opens;
        # an order of the Poster register is refunded there (step 7), a
        # transfer it confirmed here (v2).
        "can_refund": order.paid_at is not None and order.status != Order.Status.CANCELED
        and not register_refunds(order),
    }
    if order.channel == Order.Channel.DELIVERY:
        data["address"] = order.delivery_address
        if order.delivery_latitude is not None:
            data["map"] = map_link(order.delivery_latitude, order.delivery_longitude)
    if order.channel == Order.Channel.SHIPPING:
        data.update(
            carrier=order.get_shipping_carrier_display(),
            recipient=order.shipping_destination,
            shipping_cost=shipping_cost_label(order),
            tracking=order.tracking_number,
            tracking_link=tracking_link(order.shipping_carrier, order.tracking_number)
            if order.tracking_number else "",
        )
    return data


def staff_api(method: str):
    def decorate(view):
        @csrf_exempt  # no cookies: the signed header is the credential
        @wraps(view)
        def wrapper(request, bot_hex: str):
            if request.method != method:
                return _error(405, "method not allowed")
            try:
                body = _body(request)
                staff = staff_request(request, bot_hex)
            except WebAppDenied as exc:
                return _denied(exc)
            with texts(staff.language, staff.overrides):
                if not staff.content.supports_orders():
                    return _error(403, _("Модуль заказов отключён для этого заведения."), "off")
                try:
                    return JsonResponse(view(request, staff, body))
                except WebAppDenied as exc:
                    return _error(exc.status, _(exc.message), exc.code)
                except (
                    OrderFlowError, BillingServiceError, GuestCallError, TableSessionError,
                    BonusServiceError, ReservationError,
                ) as exc:
                    return _error(400, str(exc), "refused")

        return wrapper

    return decorate


@xframe_options_exempt
def staff_page(request, bot_hex: str):
    try:
        bot = find_bot(bot_hex)
    except WebAppDenied as exc:
        raise Http404 from exc
    response = render(request, "webapp/staff.html",
                      {"bot_hex": bot_hex, "brand": brand_of(bot.partner)})  # PQ-068
    response["Content-Security-Policy"] = (
        "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org"
    )
    response["Cache-Control"] = "no-store"
    return response


# Calls older than this are not shown: the guest has long been helped.
CALL_HOURS = 3


def _open_calls(staff: StaffRequest):
    since = timezone.now() - timedelta(hours=CALL_HOURS)
    return (
        StaffNotification.objects.filter(
            partner=staff.partner,
            employee=staff.employee,
            category=StaffNotification.Category.GUEST_CALL,
            guest_call__isnull=False,
            guest_call__taken_by__isnull=True,
            created_at__gte=since,
        )
        .select_related("guest_call")
        .order_by("-created_at")[:30]
    )


def _state_version(staff: StaffRequest, call_ids: list, request_ids: list, rights: dict,
                   alerts: list, brand: dict | None = None) -> str:
    """What the screen shows changes only with these: the open orders (any
    change of an order moves its ``updated_at``), this person's calls, the
    bill requests, the tables' alerts, the rights, the language and the
    point's brand (a new colour reaches an open screen, PQ-068). Few cheap
    queries."""

    orders = (
        get_open_orders_for_partner(staff.partner.id)
        .order_by()
        .aggregate(count=Count("id"), last=Max("updated_at"))
    )
    parts = [
        staff.partner.id.hex, staff.employee.id.hex, staff.language,
        orders["count"], orders["last"].isoformat() if orders["last"] else "",
        call_ids, request_ids, alerts, sorted(rights.items()),
        [venue.id.hex for venue in staff.venues], brand,
    ]
    return hashlib.sha1(json.dumps(parts, default=str).encode()).hexdigest()[:16]


def _brand(partner) -> dict | None:
    """The point's brand from the settings the request has read already."""

    try:
        return brand_from(partner.bot_settings)
    except PartnerBotSettings.DoesNotExist:
        return None


def _created(moment) -> str:
    return moment.isoformat()


@staff_api("GET")
def staff_state_view(request, staff: StaffRequest, body: dict) -> dict:
    """Everything the screen shows; while nothing changed since ``?since=``,
    only ``{"unchanged": true}`` — the screen asks every 8 s."""

    employee = staff.employee
    rights = {
        "billing": can_manage_billing(employee, staff.content),
        "tables": can_view_tables(employee, staff.content),
        "sale": can_quick_sale(employee, staff.content),
        "table_orders": can_take_table_orders(employee, staff.content),
        "reservations": can_manage_reservations(employee, staff.content),
        "report": can_view_day_report(employee, staff.content),
        "invite": bool(roles_invitable_by(employee.user, staff.partner.id)),
        "schedule": staff.content.supports_staff_schedule(),
    }
    open_calls = list(_open_calls(staff))
    # Open bill requests of guests, for the red badge of «Счета» (only to
    # those who work with bills).
    request_ids = [
        request_id.hex
        for request_id in BillingRequestRepository.open_for_partner(staff.partner.id)
        .order_by("created_at").values_list("id", flat=True)
    ] if rights["billing"] else []
    # Tables where a guest calls or asks for the bill: the «Столы» tab's red
    # count, for whoever has that tab (owner 2026-11-11); with reservations,
    # bookings 15 minutes late too.
    alerts = (
        table_alerts(staff.partner.id, reservations=rights["reservations"])
        if rights["tables"] or rights["table_orders"] or rights["reservations"] else []
    )
    brand = _brand(staff.partner)  # PQ-068: the point's own colours
    version = _state_version(
        staff, [notification.id.hex for notification in open_calls], request_ids, rights,
        alerts, brand,
    )
    if request.GET.get("since") == version:
        return {"unchanged": True, "version": version}

    now = timezone.now()
    orders = list(get_open_orders_for_partner(staff.partner.id))
    calls = [
        {
            "id": notification.id.hex,
            "table": notification.guest_call.table_number,
            "text": notification.message,
            "minutes": max(0, int((now - notification.created_at).total_seconds() // 60)),
            "created": _created(notification.created_at),
        }
        for notification in open_calls
    ]
    return {
        "version": version,
        # The screen counts the minutes itself from these.
        "now": _created(now),
        "texts": {key: _(msgid) for key, msgid in STAFF_TEXTS.items()},
        "language": staff.language,  # dates of the bookings are written in it
        "venue": {"id": staff.partner.id.hex, "name": staff.partner.name},
        "brand": brand,
        "venues": [
            {"id": venue.id.hex, "name": venue.name} for venue in staff.venues
        ] if len(staff.venues) > 1 else [],
        "employee": employee.user.get_full_name().strip() or employee.user.username,
        "rights": rights,
        "orders": [_order_json(order, now=now) for order in orders],
        "calls": calls,
        "bill_requests": request_ids,
        "table_alerts": alerts,
    }


def _load_order(staff: StaffRequest, public_id: str) -> Order:
    try:
        return OrderRepository.by_public_id_for_partner(staff.partner.id, public_id)
    except Order.DoesNotExist as exc:
        raise WebAppDenied(404, N_("Заказ не найден.")) from exc


@staff_api("GET")
def staff_order_view(request, staff: StaffRequest, body: dict) -> dict:
    """One order of this venue by its number, open or not (to find and refund it)."""

    public_id = (request.GET.get("id") or "").strip().lower().lstrip("#")
    return {"order": _order_json(_load_order(staff, public_id), now=timezone.now())}


RECEIPT_METHODS = {
    actions.RECEIPT_CASH: Payment.Method.CASH,
    actions.RECEIPT_CARD: Payment.Method.TERMINAL,
    actions.RECEIPT_COD: Payment.Method.COD,
}


@staff_api("POST")
def staff_action_view(request, staff: StaffRequest, body: dict) -> dict:
    """``{"order": …, "action": …, "tracking": …}``: one button of the card."""

    order = _load_order(staff, _text(body, "order"))
    code = _text(body, "action")
    if code not in staff_order_actions(order):
        # The card was out of date: someone else already moved the order.
        return {"ok": False, "stale": True, "order": _order_json(order, now=timezone.now())}
    actor = staff.employee.user
    if code.startswith(actions.STATUS):
        status = code[len(actions.STATUS):]
        if status == Order.Status.CANCELED:
            cancel_order(order=order, actor=actor, note="Cancelled via Mini App")
        else:
            transition_order_status(
                order=order, to_status=status, actor_user=actor, note="Updated via Mini App"
            )
    elif code == actions.TRANSFER_OK:
        confirm_transfer(order=order, actor=actor)
    elif code == actions.TRANSFER_NO:
        reject_transfer(order=order, actor=actor)
    elif code in RECEIPT_METHODS:
        record_payment_on_receipt(order=order, actor=actor, method=RECEIPT_METHODS[code])
    elif code == actions.RECEIPT_NO:
        cancel_unpaid_remote_order(order=order, actor=actor)
    elif code == actions.SHIP:
        mark_order_shipped(order=order, actor=actor, tracking_number=_text(body, "tracking"))
    order = _load_order(staff, order.public_id)
    return {"ok": True, "order": _order_json(order, now=timezone.now())}


@staff_api("POST")
def staff_call_view(request, staff: StaffRequest, body: dict) -> dict:
    """«🏃 Иду» on a guest call: the first one takes it (``take_guest_call``)."""

    import uuid

    try:
        notification_id = uuid.UUID(hex=_text(body, "call"))
    except ValueError as exc:
        raise WebAppDenied(400, N_("Этот вызов уже нельзя принять.")) from exc
    call = take_guest_call(
        partner_id=staff.partner.id, notification_id=notification_id, employee=staff.employee
    )
    return {"ok": True, "table": call.table_number}
