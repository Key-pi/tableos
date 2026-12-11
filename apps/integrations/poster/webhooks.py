"""Poster webhooks (PQ-058, step 4; plan — docs/architecture/POSTER.md, «Вебхуки»).

``POST /integrations/poster/webhook/`` (``views.webhook``) answers at once;
the work is a Celery task.

1. ``signature_ok`` — md5 of ``account;object;object_id;action;[data;]time;secret``
   with ``data`` as it came (a JSON string), compared in constant time. A
   wrong signature, or no secret on the platform, writes nothing (403).
2. ``receive`` — one ``PosterWebhookEvent`` per event
   (``PosterWebhookEvent.dedupe_key_for``); Poster repeating an event, even
   at the same moment, is answered «accept» with no second row and no second
   task (the unique key settles a race). ``poster.process_webhook`` is queued
   after the commit.
3. ``process`` (the task) — the venues are the working connections of the
   signed ``account`` login; ``account_number`` is not signed and chooses
   nothing. A suspended venue is skipped. None left — the event is «не наш».
   A change of the menu (``product``, ``dish``, ``category``) marks each
   connection (``PosterConnection.menu_changed_at``) and puts off
   ``poster.sync_menu_after_changes`` by a minute: Poster sends a webhook per
   changed product, the menu is brought once, after the last one
   (``menu_quiet``). An online order or a check (``incoming_order``,
   ``transaction``) of a Botera order queues ``poster.sync_order_state``
   (``statuses.py``, step 6); the cashier's own checks and other objects
   (``client``…) are not ours. A change of the stock (``stock``) of a venue
   that hides what Poster's stock has not (owner 2026-12-10) queues one
   reading of the stock a minute later (``PosterConnection.stock_sync_due_at``;
   further changes until then ride on it): at most one a minute, even while
   every sale changes the stock. Botera Shop removed in Poster
   (``application`` / ``removed``, marketplace step 8.3) — the account's
   token is dead: every venue of the account, suspended or waiting for its
   spot too, is disconnected as by «Отключить», with the reason on its
   «Poster» page (``_app_removed``).

Locks: the ``PosterWebhookEvent`` row → the account's ``PosterConnection``
rows by id. An event is processed once: its status is checked under its lock.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta
from urllib.parse import parse_qsl

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.integrations.poster.models import (
    PosterConnection,
    PosterInstallation,
    PosterWebhookEvent,
)
from apps.partners.models import Partner
from core.i18n import _

MENU_OBJECTS = frozenset({"product", "dish", "category"})
STOCK_OBJECTS = frozenset({"stock"})
STOCK_EVERY_SECONDS = 60
ORDER_OBJECTS = frozenset({"incoming_order", "transaction"})
APPLICATION = "application"  # Botera Shop installed or removed in Poster
MENU_QUIET_SECONDS = 60
Status = PosterWebhookEvent.Status


# --- the request ---------------------------------------------------------------


def read_body(raw: bytes) -> dict | None:
    """Poster posts JSON; a form is read too (``application/x-www-form-urlencoded``)."""

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    try:
        body = json.loads(text)
    except ValueError:
        body = dict(parse_qsl(text, keep_blank_values=True))
    return body if isinstance(body, dict) and body else None


def _signed_data(data) -> str | None:
    if data is None:
        return None
    if isinstance(data, str):
        return data
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def signature(body: dict, secret: str) -> str:
    parts = [str(body.get(name, "")) for name in ("account", "object", "object_id", "action")]
    data = _signed_data(body.get("data"))
    if data is not None:
        parts.append(data)
    parts += [str(body.get("time", "")), secret]
    return hashlib.md5(";".join(parts).encode("utf-8")).hexdigest()


def signature_ok(body: dict, secret: str) -> bool:
    given = body.get("verify")
    if not secret or not isinstance(given, str) or not given:
        return False
    return hmac.compare_digest(signature(body, secret), given)


# --- the inbox --------------------------------------------------------------


def _clip(value, name: str) -> str:
    return str(value if value is not None else "")[: PosterWebhookEvent._meta.get_field(
        name).max_length]


def _unix_time(value) -> int:
    try:
        return max(int(str(value).strip()), 0)
    except (TypeError, ValueError):
        return 0


def _seen(key: str) -> bool:
    return PosterWebhookEvent.objects.filter(dedupe_key=key).exists()


def receive(body: dict) -> PosterWebhookEvent | None:
    """Keep a signed event; None when Poster repeats one already kept."""

    from apps.integrations.poster.tasks import process_webhook_task

    key = PosterWebhookEvent.dedupe_key_for(body)
    if _seen(key):
        return None
    try:
        with transaction.atomic():
            event = PosterWebhookEvent.objects.create(
                dedupe_key=key,
                account=_clip(body.get("account"), "account"),
                entity=_clip(body.get("object"), "entity"),
                entity_id=_clip(body.get("object_id"), "entity_id"),
                action=_clip(body.get("action"), "action"),
                event_time=_unix_time(body.get("time")),
                payload={name: value for name, value in body.items() if name != "verify"},
            )
            transaction.on_commit(lambda: process_webhook_task.delay(str(event.pk)))
    except IntegrityError:
        return None  # the same event, written a moment ago by Poster's repeat
    return event


# --- processing ---------------------------------------------------------------


def _finish(event: PosterWebhookEvent, status: str, note: str = "") -> str:
    event.status = status
    event.error = note
    event.processed_at = timezone.now()
    event.save(update_fields=["partner", "status", "error", "processed_at", "updated_at"])
    return status


def _connections_of(event: PosterWebhookEvent) -> list[PosterConnection]:
    """The working connections of the signed login, locked by id."""

    return list(
        PosterConnection.objects.select_for_update(of=("self",))
        .filter(account=event.account, status=PosterConnection.Status.ACTIVE)
        .exclude(partner__status=Partner.Status.SUSPENDED)
        .order_by("pk")
    )


def _app_removed(event: PosterWebhookEvent) -> str:
    """Botera Shop removed in the venue's Poster: its token is dead. Every
    venue of the signed login that still has one is disconnected, as by
    «Отключить» (``services.py:disconnect``); orders stay in Botera. An
    installation from the catalog not linked yet (8.3б) is removed too —
    locked first, as linking locks it before the connection."""

    installations = list(
        PosterInstallation.objects.select_for_update()
        .filter(account=event.account, status__in=PosterInstallation.WAITING).order_by("pk")
    )
    for installation in installations:
        installation.status = PosterInstallation.Status.REMOVED
        installation.clear_access_token()
        installation.save(update_fields=[
            "status", "access_token_encrypted", "token_expires_at", "updated_at",
        ])
    connections = list(
        PosterConnection.objects.select_for_update(of=("self",))
        .filter(account=event.account).exclude(status=PosterConnection.Status.DISCONNECTED)
        .order_by("pk")
    )
    if not connections:
        if installations:
            return _finish(event, Status.PROCESSED)
        return _finish(event, Status.IGNORED, _(
            "Нет работающего подключения к этому аккаунту Poster."
        ))
    now = timezone.now()
    for connection in connections:
        connection.status = PosterConnection.Status.DISCONNECTED
        connection.clear_access_token()
        connection.last_error = _(
            "Приложение Botera Shop удалено в Poster — заказы больше не уходят на кассу. "
            "Чтобы продолжить, подключите Poster снова."
        )
        connection.last_error_at = now
        connection.save(update_fields=[
            "status", "access_token_encrypted", "token_expires_at", "last_error",
            "last_error_at", "updated_at",
        ])
    event.partner_id = connections[0].partner_id if len(connections) == 1 else None
    return _finish(event, Status.PROCESSED)


def process(event_id) -> str:
    """Do what the event asks; "" when it was processed already."""

    from apps.integrations.poster.statuses import order_pushes
    from apps.integrations.poster.tasks import (
        sync_menu_after_changes_task,
        sync_order_state_task,
        sync_stock_due_task,
    )

    with transaction.atomic():
        event = PosterWebhookEvent.objects.select_for_update().filter(pk=event_id).first()
        if event is None or event.status != Status.RECEIVED:
            return ""
        if event.entity == APPLICATION:
            if event.action == "removed":
                return _app_removed(event)
            return _finish(event, Status.IGNORED, _("Этот вебхук Botera не нужен."))
        connections = _connections_of(event)
        if not connections:
            return _finish(event, Status.IGNORED, _(
                "Нет работающего подключения к этому аккаунту Poster."
            ))
        # One account may serve several venues (its spots); then no single one.
        event.partner_id = connections[0].partner_id if len(connections) == 1 else None
        if event.entity in ORDER_OBJECTS:
            pushes = order_pushes(event, connections)
            if not pushes:
                return _finish(event, Status.IGNORED, _(
                    "Этот онлайн-заказ или чек — не заказ Botera."
                ))
            event.partner_id = pushes[0].partner_id
            push_ids = [str(push.pk) for push in pushes]
            transaction.on_commit(lambda: [
                sync_order_state_task.delay(push_id) for push_id in push_ids
            ])
            return _finish(event, Status.PROCESSED)
        if event.entity in STOCK_OBJECTS:
            return _stock_changed(event, connections, sync_stock_due_task)
        if event.entity not in MENU_OBJECTS:
            return _finish(event, Status.IGNORED, _("Этот вебхук Botera не нужен."))
        changed_at = timezone.now()
        for connection in connections:
            connection.menu_changed_at = changed_at
            connection.save(update_fields=["menu_changed_at", "updated_at"])
        later = [(str(connection.pk), changed_at.isoformat()) for connection in connections]
        transaction.on_commit(lambda: [
            sync_menu_after_changes_task.apply_async(args, countdown=MENU_QUIET_SECONDS)
            for args in later
        ])
        return _finish(event, Status.PROCESSED)


def _stock_changed(event, connections, task) -> str:
    """One reading of the stock a minute after a change, unless one is
    coming already."""

    hiding = [connection for connection in connections
              if connection.hide_out_of_stock or connection.hide_short_dishes]
    if not hiding:
        return _finish(event, Status.IGNORED, _(
            "Склад Poster в этом заведении не скрывает позиции."
        ))
    now = timezone.now()
    later = []
    for connection in hiding:
        if connection.stock_sync_due_at is not None and connection.stock_sync_due_at > now:
            continue
        connection.stock_sync_due_at = now + timedelta(seconds=STOCK_EVERY_SECONDS)
        connection.save(update_fields=["stock_sync_due_at", "updated_at"])
        later.append((str(connection.pk), connection.stock_sync_due_at.isoformat()))
    transaction.on_commit(lambda: [
        task.apply_async(args, countdown=STOCK_EVERY_SECONDS) for args in later
    ])
    return _finish(event, Status.PROCESSED)


def stock_read(connection_id, stamp: str) -> None:
    """The reading of ``stamp`` is done: the next change queues another."""

    try:
        due = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return
    PosterConnection.objects.filter(pk=connection_id, stock_sync_due_at=due).update(
        stock_sync_due_at=None,
    )


def menu_quiet(connection_id, stamp: str) -> bool:
    """Nothing changed in Poster since the change of ``stamp``."""

    try:
        changed_at = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return False
    last = (
        PosterConnection.objects.filter(pk=connection_id)
        .values_list("menu_changed_at", flat=True).first()
    )
    return last is not None and last == changed_at
