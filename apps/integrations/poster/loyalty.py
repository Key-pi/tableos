"""The guest's Poster discount for the bot (PQ-061, owner 2026-12-08; plan —
docs/architecture/POSTER.md, «Решения владельца 2026-12-08»).

The register gives a guest the discount of their Poster client card, found
by the phone of the online order (discount check 2026-12-08). The bot shows
the same before the order: ``guest_discount`` finds the card by the guest's
phone (``clients.getClients`` with ``phone``) and keeps what it found in
``PosterGuestDiscount``:

- the discount is the bigger of the card's group discount («Скидочная
  система», ``loyalty_type`` 2) and its personal one (``discount_per``), as
  the register gives it; a bonus group gives none in the bot — bonuses are
  paid at the register (owner 2026-12-08);
- Poster finds a card by a part of the number, so only cards whose number
  ends with the guest's last nine digits count; several — the smallest
  discount: the bot never promises more than the register may give;
- Poster is asked again only after ``FRESH``; when it does not answer, the
  last discount found for this phone and Poster account counts for
  ``LAST_KNOWN``, otherwise none and ``checked`` is False — the bot says it
  could not check (owner 2026-12-08).

Network: call it outside any transaction, before the checkout's own work.
Which items get the discount — ``selectors.py:no_discount_items`` (Poster's
«без скидки»).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.utils import timezone

from apps.integrations.poster.client import PosterClient, PosterError
from apps.integrations.poster.models import PosterConnection, PosterGuestDiscount

logger = logging.getLogger(__name__)

FRESH = timedelta(minutes=5)  # the guest goes through checkout: one question to Poster
LAST_KNOWN = timedelta(days=1)  # owner 2026-12-08: Poster did not answer
LOOKUP_TIMEOUT = 5.0  # seconds: the guest waits for the bot's answer
LOOKUP_LIMIT = 100
MATCH_DIGITS = 9  # «0XX XXX XX XX» and «+380 XX XXX XX XX» are one number
DISCOUNT_GROUP = "2"  # ``loyalty_type``: 1 — bonuses, 2 — a discount
NONE = Decimal("0.00")
HUNDRED = Decimal("100.00")


@dataclass(frozen=True)
class GuestDiscount:
    percent: Decimal  # 0 — no discount
    checked: bool = True  # False: Poster did not answer and nothing is known for a day


def _digits(value) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _same_phone(card: dict, phone: str) -> bool:
    for field in ("phone", "phone_number"):
        digits = _digits(card.get(field))
        if len(digits) >= MATCH_DIGITS and digits[-MATCH_DIGITS:] == phone[-MATCH_DIGITS:]:
            return True
    return False


def _percent(value) -> Decimal:
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return NONE
    if not number.is_finite():
        return NONE
    return min(max(number, NONE), HUNDRED).quantize(Decimal("0.01"))


def card_discount(card: dict) -> Decimal:
    """What the register gives this card: the bigger of the group's and the
    personal discount (check K7, 2026-12-08); a bonus group — nothing."""

    if str(card.get("loyalty_type")) != DISCOUNT_GROUP:
        return NONE
    return max(_percent(card.get("client_groups_discount")), _percent(card.get("discount_per")))


def _client_id(card: dict) -> int | None:
    digits = _digits(card.get("client_id"))
    return int(digits) if digits else None


def _lookup(token: str, phone: str) -> tuple[int | None, Decimal]:
    """The guest's card in Poster and its discount; network only."""

    with PosterClient(token, timeout=LOOKUP_TIMEOUT) as client:
        rows = client.call("clients.getClients",
                           params={"phone": "+" + phone, "num": LOOKUP_LIMIT})
    if not isinstance(rows, list):
        raise PosterError("Poster answered the clients without a list")
    cards = [
        row for row in rows
        if isinstance(row, dict) and str(row.get("delete") or "0") != "1"
        and _same_phone(row, phone)
    ]
    if not cards:
        return None, NONE
    card = min(cards, key=lambda row: (card_discount(row), _client_id(row) or 0))
    return _client_id(card), card_discount(card)


def _remember(*, partner_id, guest_id, account: str, phone: str, client_id: int | None,
              percent: Decimal, now) -> None:
    # One row per guest; two lookups at once — the unique row decides (PostgreSQL test).
    PosterGuestDiscount.objects.update_or_create(
        partner_id=partner_id, guest_id=guest_id,
        defaults={"account": account, "phone": phone, "poster_client_id": client_id,
                  "percent": percent, "checked_at": now},
    )


def guest_discount(*, partner_id, guest, now=None) -> GuestDiscount | None:
    """The discount the venue's register will give this guest; None when the
    venue is not on Poster or the guest has no phone. Outside transactions."""

    now = now or timezone.now()
    if guest is None or guest.partner_id != partner_id:
        return None
    phone = _digits(guest.phone)
    connection = PosterConnection.objects.filter(
        partner_id=partner_id, status=PosterConnection.Status.ACTIVE,
    ).first()
    token = connection.get_access_token() if connection is not None else ""
    if not token or len(phone) < MATCH_DIGITS:
        return None
    known = PosterGuestDiscount.objects.filter(
        partner_id=partner_id, guest_id=guest.pk, account=connection.account, phone=phone,
    ).first()
    if known is not None and now - known.checked_at < FRESH:
        return GuestDiscount(known.percent)
    try:
        client_id, percent = _lookup(token, phone)
    except PosterError as exc:
        logger.warning("Poster client lookup failed for partner %s: %s", partner_id, exc.message)
        if known is not None and now - known.checked_at < LAST_KNOWN:
            return GuestDiscount(known.percent)
        return GuestDiscount(NONE, checked=False)
    _remember(partner_id=partner_id, guest_id=guest.pk, account=connection.account, phone=phone,
              client_id=client_id, percent=percent, now=now)
    return GuestDiscount(percent)
