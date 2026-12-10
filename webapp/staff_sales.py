"""The sale at the counter and the day report on the Mini App's staff screen
(PQ-048, PQ-054).

The same rights as the bot's work mode (``bot/services/staff_rights.py``).
A sale is an order «На кассе» with its bill and payment
(``apps/billing/counter_sales.py``): the cashier presses «Наличные» or
«Карта». The screen keeps the chosen items itself and sends them whole each
time; nothing is saved until then.
"""

from __future__ import annotations

import re
import uuid
from decimal import Decimal, InvalidOperation

from apps.analytics.services import build_daily_operations_report
from apps.billing.counter_sales import preview_counter_sale, sell_at_counter
from apps.billing.models import Payment
from apps.menu.options import catalog_choices, has_choices, needs_choice, price_from
from apps.menu.repositories import MenuItemRepository
from apps.menu.stock import counted, shown_left, stock_on
from apps.menu.tech_cards import mark_dishes
from bot.services.staff_rights import can_quick_sale, can_view_day_report
from core.i18n import N_, _
from webapp.context import WebAppDenied
from webapp.staff_context import StaffRequest
from webapp.staff_views import staff_api
from webapp.views import MAX_OPTIONS, _choices_json, _money, _text

MAX_LINES = 50


def _sales(staff: StaffRequest) -> None:
    if not can_quick_sale(staff.employee, staff.content):
        raise WebAppDenied(
            403, N_("Быстрая продажа сейчас доступна только владельцу, менеджеру или кассиру."),
            code="no_right",
        )


def _quantity(quantity) -> int:
    if not isinstance(quantity, int) or isinstance(quantity, bool) or not 0 < quantity <= 99:
        raise WebAppDenied(400, N_("Количество должно изменяться хотя бы на 1."))
    return quantity


def _item_id(value) -> uuid.UUID:
    try:
        return uuid.UUID(hex=str(value))
    except ValueError as exc:
        raise WebAppDenied(400, N_("Сначала добавьте позиции.")) from exc


def _items(body: dict) -> list[dict]:
    """``{item id: quantity}`` (a screen opened before catalog step 2), or a
    list of lines ``{"item", "quantity", "variant", "options"}``."""

    raw = body.get("items")
    if isinstance(raw, dict) and len(raw) <= MAX_LINES:
        return [
            {"menu_item_id": _item_id(item_id), "quantity": _quantity(quantity)}
            for item_id, quantity in raw.items()
        ]
    if not isinstance(raw, list) or len(raw) > MAX_LINES:
        raise WebAppDenied(400, N_("Сначала добавьте позиции."))
    items = []
    for line in raw:
        if not isinstance(line, dict):
            raise WebAppDenied(400, N_("Сначала добавьте позиции."))
        variant, options = line.get("variant"), line.get("options", [])
        if variant is not None and not isinstance(variant, str):
            raise WebAppDenied(400, "bad variant")
        if not isinstance(options, list) or len(options) > MAX_OPTIONS or not all(
            isinstance(option, str) for option in options
        ):
            raise WebAppDenied(400, "bad options")
        items.append({
            "menu_item_id": _item_id(line.get("item")),
            "quantity": _quantity(line.get("quantity")),
            "variant_id": variant or None,
            "modifier_ids": options,
        })
    return items


def _redeem(body: dict) -> bool:
    return body.get("redeem") is True


@staff_api("GET")
def sale_menu_view(request, staff: StaffRequest, body: dict) -> dict:
    _sales(staff)
    items = list(
        MenuItemRepository.active_for_partner(staff.partner.id).select_related("category__parent")
    )
    return menu_json(staff, items)


def menu_json(staff: StaffRequest, items: list, *, channel: str | None = None) -> dict:
    """Categories with their items, variants, add-ons and what is left, for
    the staff's quick sale and tablet order (PQ-052); ``channel`` — the
    tablet's table (Poster's sizes and add-ons only at its tables, v3.5)."""

    categories: dict = {}
    # Variants and add-ons as the guest chooses them (owner, 2026-11-07).
    choices = catalog_choices(staff.partner, items, channel=channel)
    stock = stock_on(staff.partner.id)
    if stock:
        # Portions of dishes (warehouse step 4).
        mark_dishes(staff.partner.id, items, choices, staff=True)
    for item in items:
        # A subcategory with its parent: «Одежда › Футболки» (catalog, 2026-11-07).
        category = categories.setdefault(
            item.category_id,
            {"id": item.category_id.hex, "name": item.category.full_name, "items": []},
        )
        entry = {
            "id": item.id.hex, "name": item.name,
            "price": _money(price_from(item, choices[item.id])),
            "price_from": bool(choices[item.id].variants),
            "photo": item.photo_url,
            "choice": "required" if needs_choice(item, choices[item.id])
            else "optional" if has_choices(item, choices[item.id]) else "none",
        }
        if entry["choice"] != "none":
            entry.update(_choices_json(choices[item.id]))
        if stock and counted(item, on=True):
            # How many are left, for the staff (catalog step 3, owner
            # 2026-11-07): by variant when it has them; the till may sell
            # below zero. A dish — its portions; one sold without
            # counting — nothing (warehouse step 4).
            variants = choices[item.id].variants
            if variants:
                for row, variant in zip(entry["variants"], variants, strict=True):
                    if shown_left(variant) is not None:
                        row["left"] = shown_left(variant)
            elif shown_left(item) is not None:
                entry["left"] = shown_left(item)
        category["items"].append(entry)
    return {"categories": list(categories.values())}


def _preview_json(preview) -> dict:
    return {
        "guest": preview.guest.staff_label() if preview.guest is not None else "",
        "items": [
            {
                "id": line["menu_item_id"].hex, "name": line["item_name"],
                "quantity": line["quantity"], "key": line["key"],
                "total": _money(line["unit_price"] * line["quantity"]),
            }
            for line in preview.lines
        ],
        "total": _money(preview.total),
        "redeemable": _money(preview.redeemable),
        "to_pay": _money(preview.to_pay),
        "bonus_awarded": _money(preview.bonus_awarded),
    }


@staff_api("POST")
def sale_preview_view(request, staff: StaffRequest, body: dict) -> dict:
    """The current sale: who (a guest code or nobody), what, how much."""

    _sales(staff)
    preview = preview_counter_sale(
        partner_id=staff.partner.id,
        customer_code=_text(body, "customer_code"),
        items=_items(body) if body.get("items") else [],
        use_bonuses=_redeem(body),
    )
    return {"sale": _preview_json(preview)}


# The screen makes one key per sale (staff.js) and sends it again on a retry.
SALE_KEY = re.compile(r"[A-Za-z0-9_-]{8,64}")


def _expected_to_pay(body: dict) -> Decimal | None:
    """The amount the cashier saw; a screen without it (opened before PQ-054)
    is not checked."""

    raw = body.get("to_pay")
    if raw in (None, ""):
        return None
    try:
        return Decimal(str(raw))
    except InvalidOperation as exc:
        raise WebAppDenied(400, N_("Проверьте сумму ещё раз.")) from exc


@staff_api("POST")
def sale_confirm_view(request, staff: StaffRequest, body: dict) -> dict:
    """«Наличные» or «Карта»: the sale is made and paid (PQ-054)."""

    _sales(staff)
    items = _items(body)
    if not items:
        raise WebAppDenied(400, N_("Сначала добавьте позиции."))
    key = _text(body, "key")
    if key and not SALE_KEY.fullmatch(key):
        raise WebAppDenied(400, N_("Обновите экран и проведите продажу ещё раз."))
    sale = sell_at_counter(
        partner_id=staff.partner.id,
        seller=staff.employee,
        customer_code=_text(body, "customer_code"),
        items=items,
        payment=_text(body, "payment"),
        use_bonuses=_redeem(body),
        expected_to_pay=_expected_to_pay(body),
        comment=_text(body, "comment"),
        request_key=key,
    )
    methods = ", ".join(
        str(Payment.Method(method).label) for method in sale.bill.payments.filter(
            status=Payment.Status.PAID
        ).values_list("method", flat=True)
    )
    text = (
        N_("Эта продажа уже проведена: {amount} грн ({methods}), бонусов начислено {bonus}.")
        if sale.repeated
        else N_("Продажа проведена: {amount} грн ({methods}), бонусов начислено {bonus}.")
    )
    return {
        "ok": True,
        "repeated": sale.repeated,
        "notice": _(text, amount=sale.order.total_amount, methods=methods,
                    bonus=sale.bonus_awarded),
    }


@staff_api("GET")
def report_view(request, staff: StaffRequest, body: dict) -> dict:
    if not can_view_day_report(staff.employee, staff.content):
        raise WebAppDenied(
            403, N_("Отчёт дня сейчас доступен только владельцу, менеджеру или кассиру."),
            code="no_right",
        )
    report = build_daily_operations_report(partner_id=staff.partner.id)
    return {
        "date": report.local_date_label,
        # ``tile``: shown big over the report; ``money``: a count that is an
        # amount (design pass, 2026-11-19).
        "money": [
            {"label": _("Всего выручка"), "value": _money(report.total_revenue), "strong": True,
             "tile": True},
            {"label": _("По счетам"), "value": _money(report.bill_revenue)},
            *([{"label": _("Возвраты"), "value": "-" + _money(report.refunds_total)}]
              if report.refunds_total else []),
        ],
        "counts": [
            # PQ-009, step 2: purchases — a table visit once however many
            # bills paid it; the people at the tables.
            {"label": _("Покупок"), "value": report.purchases_count, "tile": True},
            {"label": _("Средний чек"), "value": _money(report.average_check), "tile": True,
             "money": True},
            *([{"label": _("Гостей за столами"), "value": report.table_guests, "tile": True},
               {"label": _("Чек на гостя"), "value": _money(report.average_per_guest),
                "tile": True, "money": True}]
              if report.table_guests else []),
            {"label": _("Оплаченных счетов"), "value": report.paid_bills_count},
            {"label": _("Создано заказов"), "value": report.created_orders_count},
            {"label": _("Открытых заказов"), "value": report.open_orders_count},
            {"label": _("Открытых счетов"), "value": report.open_bills_count},
        ],
        "channels": [
            {"label": item["label"], "orders": item["orders_count"],
             "revenue": _money(item["revenue"])}
            for item in report.channel_breakdown
        ],
        "methods": [
            {"label": str(method), "amount": _money(amount),
             "count": report.payment_method_counts.get(method, 0)}
            for method, amount in report.payment_method_totals.items()
            if amount > 0 or report.payment_method_counts.get(method, 0)
        ],
        "staff": [
            {"label": item["label"], "amount": _money(item["total_amount"]),
             "payments": item["payments_count"]}
            for item in report.staff_breakdown[:12]
        ],
    }


# --- inviting a staff member (PQ-046) ---------------------------------------------


@staff_api("GET")
def invite_roles_view(request, staff: StaffRequest, body: dict) -> dict:
    from apps.employees.invites import roles_invitable_by
    from apps.users.models import User

    roles = roles_invitable_by(staff.employee.user, staff.partner.id)
    if not roles:
        raise WebAppDenied(
            403, N_("Приглашать сотрудников может владелец или менеджер."), code="no_right"
        )
    return {"roles": [{"code": role, "label": str(User.Role(role).label)} for role in roles]}


@staff_api("POST")
def invite_view(request, staff: StaffRequest, body: dict) -> dict:
    """A one-time link for 24 hours, as from the bot; the issuer confirms the
    person in the bot when they press it (``apps/employees/invites.py``)."""

    from urllib.parse import quote

    from apps.employees.invites import StaffInviteError, create_staff_invite, invite_link

    try:
        invite = create_staff_invite(
            partner_id=staff.partner.id, actor=staff.employee.user, role=_text(body, "role")
        )
    except StaffInviteError as exc:
        raise WebAppDenied(400, str(exc)) from exc
    link = invite_link(invite.code, staff.bot.username)
    share_text = _("Приглашение в команду «{partner_name}»", partner_name=staff.partner.name)
    return {
        "link": link,
        "share": f"https://t.me/share/url?url={quote(link, safe='')}&text={quote(share_text)}",
    }
