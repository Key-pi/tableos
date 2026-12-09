"""Connecting a venue to Poster (PQ-058, step 2; plan — docs/architecture/POSTER.md).

1. The venue's owner presses «Подключить Poster» in Admin (a POST):
   ``start_connection`` remembers the venue in the Django session and gives
   the address of Poster's login. Poster does not return ``state`` (step 0),
   so the session is what ties Poster's return to this press; it is spent
   once and lives 15 minutes.
2. Poster returns to ``views.oauth_callback``: ``take_started_connection``
   checks the session, then ``finish_connection`` trades the code for a
   token and reads the account's spots — both requests before any
   transaction (AGENTS.md) — and saves the connection under a lock of the
   venue's row. One spot starts working at once; several wait for the
   owner's choice (``choose_spot``).
3. ``disconnect`` forgets the token; the record and its history stay.

The table through Poster (owner 2026-12-09, v3.2): how a table's order comes
to the register (``set_table_accept``) and which waiter Poster gets — it
requires one: chosen in Admin from the employees with the register
(``refresh_waiters``, ``choose_waiter``; the app needs Poster's «Доступ»
rights), until then the one who connected Poster (the OAuth answer's
``user``). Employees are read before any transaction, like the spots.

Installing from Poster's catalog (step 8.3б, owner 2026-12-09): Poster's
return comes without a press in Admin. ``receive_installation`` trades the
code at once (it lives briefly) and keeps a ``PosterInstallation`` — its
number goes into this browser's session, not into an address: only the
browser of the installation links it (``session_installation``, for a day),
and only the owner of the chosen venue (``link_installation``), which then
reads the spots again with the token — before any transaction — and saves
the venue's connection as the button does. Poster does not return ``state``,
so a stranger's code can be brought into someone's browser: the page shows
whose Poster it is (account and spots) before «Подключить».

Who: the owner of the venue or of its network (``owns_partner``) or the
platform; checked at every step again. Lock: only the venue's
``PosterConnection`` row (linking an installation: ``PosterInstallation``,
then it); one Poster spot serves one venue — checked before
saving and guaranteed by the ``poster_connection_active_spot_unique`` index.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.integrations.poster.client import PosterClient, PosterError, exchange_code
from apps.integrations.poster.models import (
    POSTER_ACCOUNT_RE,
    PosterConnection,
    PosterInstallation,
)
from apps.partners.networks import owns_partner
from core.i18n import _

SESSION_KEY = "poster_oauth"
START_LIFETIME = timedelta(minutes=15)
# An installation from Poster's catalog (8.3б): the browser that made it may
# link it for a day; after that — install again in Poster.
INSTALL_SESSION_KEY = "poster_install"
INSTALL_LIFETIME = timedelta(days=1)
# Poster's token lives two years (docs/architecture/POSTER.md); a new login renews it.
TOKEN_LIFETIME = timedelta(days=730)
POSTER_AUTH_URL = "https://joinposter.com/api/auth"
NO_RIGHTS = 20  # Poster: «Application doesn't have rights to access this method»
TERMINAL = 1  # the bit of the register in an employee's ``access_mask``


class PosterConnectError(Exception):
    """Why connecting did not happen, in words for the venue's owner."""


def poster_configured() -> bool:
    return bool(
        settings.POSTER_APPLICATION_ID
        and settings.POSTER_APPLICATION_SECRET
        and settings.POSTER_REDIRECT_URI
    )


def may_manage_poster(user, partner_id) -> bool:
    if user is None or not getattr(user, "is_active", False) or partner_id is None:
        return False
    return bool(user.is_superuser or owns_partner(user, partner_id))


def _require_manager(user, partner_id) -> None:
    if not may_manage_poster(user, partner_id):
        raise PosterConnectError(_("Подключать и отключать Poster может владелец заведения."))


def start_connection(*, session, user, partner_id) -> str:
    """Remember the press in the session; the address of Poster's login."""

    if not poster_configured():
        raise PosterConnectError(_("Подключение к Poster на платформе ещё не настроено."))
    _require_manager(user, partner_id)
    session[SESSION_KEY] = {
        "partner_id": str(partner_id),
        "user_id": user.pk,
        "started_at": timezone.now().isoformat(),
    }
    return POSTER_AUTH_URL + "?" + urlencode({
        "application_id": settings.POSTER_APPLICATION_ID,
        "redirect_uri": settings.POSTER_REDIRECT_URI,
        "response_type": "code",
    })


def take_started_connection(*, session, user) -> str:
    """The venue of the press this return answers; the press is spent."""

    entry = session.pop(SESSION_KEY, None)
    if not isinstance(entry, dict):
        raise PosterConnectError(_(
            "Подключение не было начато в Admin или уже завершено. "
            "Начните заново: «Настройки» → «Poster» → «Подключить Poster»."
        ))
    try:
        started = datetime.fromisoformat(entry["started_at"])
    except (KeyError, TypeError, ValueError):
        started = None
    if started is None or timezone.now() - started > START_LIFETIME:
        raise PosterConnectError(_(
            "Вход в Poster длился слишком долго. Начните подключение заново."
        ))
    if entry.get("user_id") != user.pk:
        raise PosterConnectError(_("Подключение начал другой человек. Начните его заново."))
    partner_id = entry.get("partner_id")
    _require_manager(user, partner_id)
    return partner_id


def fetch_spots(token: str) -> list[dict]:
    """The account's working spots (``spots.getSpots``)."""

    with PosterClient(token) as client:
        rows = client.call("spots.getSpots")
    spots = []
    for row in rows or []:
        if not isinstance(row, dict) or str(row.get("spot_delete", "0")) == "1":
            continue
        spot_id = int(row["spot_id"])
        spots.append({
            "spot_id": spot_id,
            "name": str(row.get("name") or row.get("spot_name") or spot_id),
            "address": str(row.get("address") or ""),
        })
    return spots


def fetch_waiters(token: str) -> list[dict]:
    """The account's employees who work at the register (``access.getEmployees``,
    the bit «Терминал» of ``access_mask``)."""

    with PosterClient(token) as client:
        rows = client.call("access.getEmployees")
    waiters = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        try:
            user_id, mask = int(row["user_id"]), int(row.get("access_mask") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if mask & TERMINAL and user_id > 0:
            waiters.append({
                "user_id": user_id,
                "name": str(row.get("name") or user_id)[:120],
                "role": str(row.get("role_name") or "")[:60],
            })
    return waiters


def _poster_user(answer: dict) -> tuple[int | None, str]:
    """Who connected Poster, from the OAuth answer."""

    user = answer.get("user")
    if not isinstance(user, dict):
        return None, ""
    try:
        user_id = int(user.get("id"))
    except (TypeError, ValueError):
        return None, ""
    return (user_id if user_id > 0 else None), str(user.get("name") or "")[:120]


def _spot_taken(connection: PosterConnection, spot_id: int) -> bool:
    return (
        PosterConnection.objects
        .filter(status=PosterConnection.Status.ACTIVE, account_number=connection.account_number,
                spot_id=spot_id)
        .exclude(partner_id=connection.partner_id)
        .exists()
    )


def _spot_name(connection: PosterConnection, spot_id: int) -> str:
    for spot in connection.available_spots or []:
        if spot.get("spot_id") == spot_id:
            return spot.get("name") or str(spot_id)
    return str(spot_id)


def _activate(connection: PosterConnection, spot_id: int) -> None:
    if _spot_taken(connection, spot_id):
        raise PosterConnectError(_(
            "Точка «{spot}» уже подключена к другому заведению Botera.",
            spot=_spot_name(connection, spot_id),
        ))
    connection.spot_id = spot_id
    connection.status = PosterConnection.Status.ACTIVE


def _spot_taken_error() -> PosterConnectError:
    return PosterConnectError(_(
        "Эта точка Poster уже подключена к другому заведению Botera — "
        "или подключение уже идёт. Обновите страницу."
    ))


def _check_return(account: str, code: str) -> None:
    if not POSTER_ACCOUNT_RE.fullmatch(account or ""):
        raise PosterConnectError(_("Poster вернул непонятный аккаунт. Начните подключение заново."))
    if not code:
        raise PosterConnectError(_("Poster не передал код входа. Начните подключение заново."))


def _trade_code(account: str, code: str) -> tuple[dict, list[dict]]:
    """Poster's answer to the code (the token, the account's number, tariff,
    who logged in) and the account's spots; network, outside transactions."""

    try:
        answer = exchange_code(
            account=account,
            code=code,
            application_id=settings.POSTER_APPLICATION_ID,
            application_secret=settings.POSTER_APPLICATION_SECRET,
            redirect_uri=settings.POSTER_REDIRECT_URI,
        )
        spots = fetch_spots(answer["access_token"])
    except PosterError as exc:
        raise PosterConnectError(
            _("Poster не подтвердил вход: {reason}", reason=exc.message),
        ) from None
    if not spots:
        raise PosterConnectError(_("В аккаунте Poster нет ни одной точки."))
    return answer, spots


def _tariff(answer: dict) -> dict:
    tariff = answer.get("tariff")
    if not isinstance(tariff, dict):
        tariff = {} if tariff is None else {"value": tariff}
    return tariff


def _read_waiters(token: str) -> list[dict] | None:
    try:
        return fetch_waiters(token)
    except PosterError:
        return None  # no «Доступ» rights yet: the one who connected is the waiter


def _save_connection(*, partner_id, user, account: str, account_number: str, token: str,
                     token_expires_at, tariff: dict, spots: list[dict], poster_user,
                     waiters) -> PosterConnection:
    """The venue's connection to this login, under a lock of its row; one
    spot starts working at once. Inside the caller's transaction."""

    connection = (
        PosterConnection.objects.select_for_update().filter(partner_id=partner_id).first()
        or PosterConnection(partner_id=partner_id)
    )
    connection.account = account
    connection.account_number = account_number
    connection.set_access_token(token)
    connection.token_expires_at = token_expires_at
    connection.tariff = tariff
    connection.available_spots = spots
    connection.connected_by = user
    connection.poster_user_id, connection.poster_user_name = poster_user
    if waiters is not None:
        _keep_waiters(connection, waiters)
    connection.last_error = ""
    connection.last_error_at = None
    connection.spot_id = None
    connection.status = PosterConnection.Status.PENDING_SPOT
    if len(spots) == 1:
        _activate(connection, spots[0]["spot_id"])
    connection.save()
    return connection


def finish_connection(*, user, partner_id, account: str, code: str) -> PosterConnection:
    """Trade Poster's code for a token and save the venue's connection."""

    _require_manager(user, partner_id)
    _check_return(account, code)
    # Network first, outside any transaction.
    answer, spots = _trade_code(account, code)
    token = answer["access_token"]
    waiters = _read_waiters(token)
    try:
        with transaction.atomic():
            return _save_connection(
                partner_id=partner_id, user=user, account=account,
                account_number=str(answer.get("account_number") or ""), token=token,
                token_expires_at=timezone.now() + TOKEN_LIFETIME, tariff=_tariff(answer),
                spots=spots, poster_user=_poster_user(answer), waiters=waiters,
            )
    except IntegrityError:
        raise _spot_taken_error() from None


# --- installing from Poster's catalog (8.3б) ---------------------------------------


def receive_installation(*, session, account: str, code: str) -> PosterInstallation:
    """Poster's return without a press in Admin: trade the code now, keep the
    installation, remember it in this browser's session."""

    if not poster_configured():
        raise PosterConnectError(_("Подключение к Poster на платформе ещё не настроено."))
    _check_return(account, code)
    answer, spots = _trade_code(account, code)
    installation = PosterInstallation(
        account=account, account_number=str(answer.get("account_number") or ""),
        token_expires_at=timezone.now() + TOKEN_LIFETIME, tariff=_tariff(answer),
        available_spots=spots,
    )
    installation.poster_user_id, installation.poster_user_name = _poster_user(answer)
    installation.set_access_token(answer["access_token"])
    installation.save()
    session[INSTALL_SESSION_KEY] = {"id": str(installation.pk)}
    return installation


def session_installation(session) -> PosterInstallation | None:
    """The installation this browser made, still waiting for its venue (a
    request too) and not older than a day."""

    entry = session.get(INSTALL_SESSION_KEY)
    if not isinstance(entry, dict) or not entry.get("id"):
        return None
    return PosterInstallation.objects.filter(
        pk=entry["id"], status__in=PosterInstallation.WAITING,
        created_at__gt=timezone.now() - INSTALL_LIFETIME,
    ).first()


def request_installation(*, installation_id, name: str, phone: str, venue_name: str,
                         comment: str) -> PosterInstallation:
    """No venue in Botera (8.3в): the request the platform connects by —
    name, phone, the venue's name, a comment; sent again, it is corrected.
    Lock: ``PosterInstallation`` — a link meanwhile wins."""

    name, venue_name = (name or "").strip()[:120], (venue_name or "").strip()[:255]
    phone, comment = (phone or "").strip()[:32], (comment or "").strip()[:1000]
    if not name or not venue_name:
        raise PosterConnectError(_("Укажите своё имя и название заведения."))
    if not 9 <= sum(ch.isdigit() for ch in phone) <= 15:
        raise PosterConnectError(_("Укажите телефон, по которому с вами связаться."))
    with transaction.atomic():
        installation = PosterInstallation.objects.select_for_update().filter(
            pk=installation_id,
        ).first()
        if installation is None or installation.status not in PosterInstallation.WAITING:
            raise PosterConnectError(_(
                "Эта установка уже связана с заведением или удалена в Poster."
            ))
        installation.contact_name, installation.contact_phone = name, phone
        installation.venue_name, installation.comment = venue_name, comment
        installation.status = PosterInstallation.Status.REQUESTED
        installation.requested_at = timezone.now()
        installation.save()
    return installation


def owned_venues(user) -> list:
    """The venues this person may connect: theirs as the owner of the venue
    or of its network."""

    from apps.partners.models import Partner
    from apps.partners.networks import admin_partner_ids

    ids = [pid for pid in admin_partner_ids(user) if owns_partner(user, pid)]
    return list(Partner.objects.filter(pk__in=ids).order_by("name"))


def link_installation(*, installation_id, user, partner_id) -> PosterConnection:
    """Connect the venue to the installed Poster: the token moves from the
    installation to the venue's connection. Locks: ``PosterInstallation``,
    then the venue's ``PosterConnection``; a second link finds it linked."""

    _require_manager(user, partner_id)
    installation = PosterInstallation.objects.filter(pk=installation_id).first()
    if installation is None or installation.status not in PosterInstallation.WAITING:
        raise PosterConnectError(_("Эта установка уже связана с заведением или удалена в Poster."))
    token = installation.get_access_token()
    # Network first: the token is alive and the spots are today's.
    try:
        spots = fetch_spots(token)
    except PosterError as exc:
        raise PosterConnectError(
            _("Poster не подтвердил вход: {reason}", reason=exc.message),
        ) from None
    if not spots:
        raise PosterConnectError(_("В аккаунте Poster нет ни одной точки."))
    waiters = _read_waiters(token)
    try:
        with transaction.atomic():
            installation = PosterInstallation.objects.select_for_update().get(pk=installation.pk)
            if installation.status not in PosterInstallation.WAITING:
                raise PosterConnectError(_(
                    "Эта установка уже связана с заведением или удалена в Poster."
                ))
            connection = _save_connection(
                partner_id=partner_id, user=user, account=installation.account,
                account_number=installation.account_number, token=token,
                token_expires_at=installation.token_expires_at, tariff=installation.tariff,
                spots=spots,
                poster_user=(installation.poster_user_id, installation.poster_user_name),
                waiters=waiters,
            )
            installation.status = PosterInstallation.Status.LINKED
            installation.partner_id = partner_id
            installation.linked_by = user
            installation.linked_at = timezone.now()
            installation.available_spots = spots
            installation.clear_access_token()
            installation.save()
    except IntegrityError:
        raise _spot_taken_error() from None
    return connection


def choose_spot(*, connection_id, user, spot_id) -> PosterConnection:
    """The owner picks which spot of the account this venue is."""

    try:
        spot_id = int(spot_id)
    except (TypeError, ValueError):
        raise PosterConnectError(_("Такой точки нет в аккаунте Poster.")) from None
    try:
        with transaction.atomic():
            connection = PosterConnection.objects.select_for_update().get(pk=connection_id)
            _require_manager(user, connection.partner_id)
            if connection.status == PosterConnection.Status.DISCONNECTED or not (
                connection.access_token_encrypted
            ):
                raise PosterConnectError(_("Poster отключён. Подключите его заново."))
            if spot_id not in {spot.get("spot_id") for spot in connection.available_spots or []}:
                raise PosterConnectError(_("Такой точки нет в аккаунте Poster."))
            _activate(connection, spot_id)
            connection.save(update_fields=["spot_id", "status", "updated_at"])
    except IntegrityError:
        raise _spot_taken_error() from None
    return connection


def set_menu_mode(*, connection_id, user, mode) -> PosterConnection:
    """«Меню в боте» (owner 2026-11-21, step 7): only Poster's menu where
    orders go to the register, or Botera's own items too."""

    if mode not in PosterConnection.MenuMode.values:
        raise PosterConnectError(_("Такого варианта меню нет."))
    with transaction.atomic():
        connection = PosterConnection.objects.select_for_update().get(pk=connection_id)
        _require_manager(user, connection.partner_id)
        connection.menu_mode = mode
        connection.save(update_fields=["menu_mode", "updated_at"])
    return connection


def set_table_accept(*, connection_id, user, mode) -> PosterConnection:
    """How a table's order comes to the register (owner 2026-12-09, v3.2)."""

    if mode not in PosterConnection.TableAccept.values:
        raise PosterConnectError(_("Такого варианта нет."))
    with transaction.atomic():
        connection = PosterConnection.objects.select_for_update().get(pk=connection_id)
        _require_manager(user, connection.partner_id)
        connection.table_accept = mode
        connection.save(update_fields=["table_accept", "updated_at"])
    return connection


def _keep_waiters(connection: PosterConnection, waiters: list[dict]) -> None:
    """The new list; a chosen waiter who left it is no longer the waiter."""

    connection.available_waiters = waiters
    if connection.table_waiter_id is not None and connection.table_waiter_id not in {
        waiter["user_id"] for waiter in waiters
    }:
        connection.table_waiter_id = None
        connection.table_waiter_name = ""


def refresh_waiters(*, connection_id, user) -> PosterConnection:
    """Read the employees with the register from Poster again."""

    connection = PosterConnection.objects.get(pk=connection_id)
    _require_manager(user, connection.partner_id)
    if connection.status != PosterConnection.Status.ACTIVE:
        raise PosterConnectError(_("Poster не подключён."))
    # Network first, outside any transaction.
    try:
        waiters = fetch_waiters(connection.get_access_token())
    except PosterError as exc:
        if exc.code == NO_RIGHTS:
            raise PosterConnectError(_(
                "У приложения Botera Shop в Poster нет прав «Доступ» — сотрудников не прочитать. "
                "Владелец приложения добавляет их в кабинете разработчика Poster, потом Poster "
                "подключают заново. Пока официант заказов со стола — тот, кто подключил Poster."
            )) from None
        raise PosterConnectError(
            _("Poster не отдал сотрудников: {reason}", reason=exc.message),
        ) from None
    with transaction.atomic():
        connection = PosterConnection.objects.select_for_update().get(pk=connection_id)
        _require_manager(user, connection.partner_id)
        _keep_waiters(connection, waiters)
        connection.save(update_fields=[
            "available_waiters", "table_waiter_id", "table_waiter_name", "updated_at",
        ])
    return connection


def _find_waiter(connection: PosterConnection, waiter_id: int) -> dict | None:
    return next((waiter for waiter in connection.available_waiters or []
                 if waiter.get("user_id") == waiter_id), None)


def choose_waiter(*, connection_id, user, waiter_id) -> PosterConnection:
    """The waiter of the table's orders: one of the employees read from Poster."""

    try:
        waiter_id = int(waiter_id)
    except (TypeError, ValueError):
        raise PosterConnectError(_("Такого сотрудника нет в Poster.")) from None
    with transaction.atomic():
        connection = PosterConnection.objects.select_for_update().get(pk=connection_id)
        _require_manager(user, connection.partner_id)
        waiter = _find_waiter(connection, waiter_id)
        if waiter is None:
            raise PosterConnectError(_("Такого сотрудника нет в Poster. Обновите список."))
        connection.table_waiter_id = waiter_id
        connection.table_waiter_name = str(waiter.get("name") or waiter_id)[:120]
        connection.save(update_fields=["table_waiter_id", "table_waiter_name", "updated_at"])
    return connection


def disconnect(*, connection_id, user) -> PosterConnection:
    """Orders stop going to Poster; the record and the menu stay."""

    with transaction.atomic():
        connection = PosterConnection.objects.select_for_update().get(pk=connection_id)
        _require_manager(user, connection.partner_id)
        connection.status = PosterConnection.Status.DISCONNECTED
        connection.clear_access_token()
        connection.save(update_fields=[
            "status", "access_token_encrypted", "token_expires_at", "updated_at",
        ])
    return connection
