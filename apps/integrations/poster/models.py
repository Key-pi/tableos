"""Data of the Poster integration (ADR-0010, PQ-058; plan — docs/architecture/POSTER.md).

Step 1 keeps only the records; connecting, menu sync, order pushes and
webhook processing come in the next steps and write here through their own
services.
"""

from __future__ import annotations

import hashlib
import json
import re

from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q

from core.database.models import PartnerBoundModel, TimeStampedModel
from core.i18n import gettext_lazy as _lazy
from core.labels import venue_label
from core.security.crypto import decrypt_text, encrypt_text

# A Poster login is the subdomain of ``https://<login>.joinposter.com``; it
# arrives in the OAuth callback's query, so only a plain login is accepted.
POSTER_ACCOUNT_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62})$")
poster_account_validator = RegexValidator(
    POSTER_ACCOUNT_RE, _lazy("Логин Poster: латинские буквы, цифры и дефис."),
)


class PosterConnection(PartnerBoundModel):
    """A venue's link to one spot of a Poster account."""

    class Status(models.TextChoices):
        PENDING_SPOT = "pending_spot", _lazy("Ждёт выбора точки")
        ACTIVE = "active", _lazy("Работает")
        DISCONNECTED = "disconnected", _lazy("Отключено")

    class MenuMode(models.TextChoices):
        """What the guest sees where orders go to the register (owner
        2026-11-21, step 7): Botera's own items and add-ons cannot be sent."""

        POSTER = "poster", _lazy("Только меню Poster")
        WITH_OWN = "with_own", _lazy("Меню Poster и свои позиции Botera")

    class TableAccept(models.TextChoices):
        """How a table's order comes to the register (owner 2026-12-09, v3.2):
        Poster keeps the table only when the order goes straight into a check."""

        WAIT = "wait", _lazy("Ждёт «Прийняти» на кассе")
        AUTO = "auto", _lazy("Сразу в чек на столе")

    account = models.CharField(
        max_length=63, validators=[poster_account_validator],
        verbose_name=_lazy("Аккаунт Poster"),
    )
    account_number = models.CharField(max_length=32, verbose_name=_lazy("Номер аккаунта Poster"))
    spot_id = models.PositiveIntegerField(null=True, blank=True, verbose_name=_lazy("Точка Poster"))
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING_SPOT,
        verbose_name=_lazy("Статус"),
    )
    # Fernet with BOT_TOKEN_ENCRYPTION_KEY, like bot tokens; never shown.
    access_token_encrypted = models.TextField(blank=True, verbose_name=_lazy("Токен (зашифрован)"))
    token_expires_at = models.DateTimeField(
        null=True, blank=True, verbose_name=_lazy("Токен действует до"),
    )
    tariff = models.JSONField(default=dict, blank=True, verbose_name=_lazy("Тариф Poster"))
    # Spots of the account at the last login: [{"spot_id", "name", "address"}].
    available_spots = models.JSONField(
        default=list, blank=True, verbose_name=_lazy("Точки аккаунта"),
    )
    connected_by = models.ForeignKey(
        "users.User", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="+", verbose_name=_lazy("Подключил"),
    )
    last_synced_at = models.DateTimeField(
        null=True, blank=True, verbose_name=_lazy("Меню обновлено"),
    )
    # The last menu webhook (step 4): the sync a minute later runs only if
    # nothing changed since — one sync after a burst of changes.
    menu_changed_at = models.DateTimeField(
        null=True, blank=True, verbose_name=_lazy("Меню изменено в Poster"),
    )
    menu_mode = models.CharField(
        max_length=16, choices=MenuMode.choices, default=MenuMode.POSTER,
        verbose_name=_lazy("Меню в боте"),
        help_text=_lazy(
            "В самовывозе и доставке. «Только меню Poster» — позиций и добавок Botera, которых "
            "нет в Poster, гость там не видит. «Меню Poster и свои позиции Botera» — видит; "
            "заказ с ними в Poster не уходит, персонал вносит его на кассу сам."
        ),
    )
    # The table through Poster (owner 2026-12-09, v3.2): how its orders come
    # to the register and which waiter Poster gets (it requires one).
    table_accept = models.CharField(
        max_length=8, choices=TableAccept.choices, default=TableAccept.WAIT,
        verbose_name=_lazy("Заказ со стола"),
        help_text=_lazy(
            "«Ждёт „Прийняти“» — на кассе звук и кнопки, стол кассир выбирает сам: Poster его "
            "так не сохраняет, Botera пишет стол первым в комментарии. «Сразу в чек на столе» — "
            "чек сразу на нужном столе, без звука и подтверждения; персоналу — «Новый заказ» "
            "в Telegram."
        ),
    )
    # Who connected Poster (the OAuth answer): the waiter until one is chosen.
    poster_user_id = models.PositiveIntegerField(
        null=True, blank=True, verbose_name=_lazy("Подключил в Poster (ID сотрудника)"),
    )
    poster_user_name = models.CharField(
        max_length=120, blank=True, verbose_name=_lazy("Подключил в Poster"),
    )
    # Employees with the register at the last reading: [{"user_id", "name", "role"}].
    available_waiters = models.JSONField(
        default=list, blank=True, verbose_name=_lazy("Сотрудники Poster"),
    )
    table_waiter_id = models.PositiveIntegerField(
        null=True, blank=True, verbose_name=_lazy("Официант заказов со стола (ID в Poster)"),
    )
    table_waiter_name = models.CharField(
        max_length=120, blank=True, verbose_name=_lazy("Официант заказов со стола"),
    )
    # Poster's stock (owner 2026-12-10, ``stock_sync.py``): products and their
    # sizes with nothing left are hidden; Botera's own stock of Poster's items
    # is not counted then.
    hide_out_of_stock = models.BooleanField(
        default=False,
        verbose_name=_lazy("Скрывать то, чего нет на складе Poster"),
        help_text=_lazy(
            "Товары Poster и их размеры с остатком 0 и меньше гость не видит, пока их снова "
            "не станет на складе точки. Блюда по техкарте — как раньше, скрытием в Poster. "
            "Включайте, если ведёте склад в Poster."
        ),
    )
    # Dishes by Poster's stock of their ingredients (warehouse step 7, owner
    # 2026-12-11, ``stock_sync.py``): apart from the goods, off by default.
    hide_short_dishes = models.BooleanField(
        default=False,
        verbose_name=_lazy("Скрывать блюда, когда на складе Poster не хватает ингредиента"),
        help_text=_lazy(
            "Блюдо по техкарте Poster гость не видит, пока какого-то ингредиента (или "
            "полуфабриката) на складе точки меньше, чем нужно на порцию. Включайте, если ведёте "
            "в Poster склад ингредиентов."
        ),
    )
    stock_synced_at = models.DateTimeField(
        null=True, blank=True, verbose_name=_lazy("Склад Poster прочитан"),
    )
    # The next reading after a ``stock`` webhook: at most one a minute.
    stock_sync_due_at = models.DateTimeField(
        null=True, blank=True, verbose_name=_lazy("Склад прочитать в"),
    )
    last_error = models.TextField(blank=True, verbose_name=_lazy("Последняя ошибка"))
    last_error_at = models.DateTimeField(
        null=True, blank=True, verbose_name=_lazy("Когда была ошибка"),
    )

    class Meta:
        verbose_name = _lazy("подключение к Poster")
        verbose_name_plural = _lazy("Подключение к Poster")
        constraints = [
            models.UniqueConstraint(fields=["partner"], name="poster_connection_one_per_partner"),
            # One spot serves one venue at a time; a disconnected venue frees it.
            models.UniqueConstraint(
                fields=["account_number", "spot_id"],
                condition=Q(status="active"),
                name="poster_connection_active_spot_unique",
            ),
        ]

    def __str__(self) -> str:
        return venue_label(self, f"Poster {self.account}")

    def set_access_token(self, raw_token: str) -> None:
        self.access_token_encrypted = encrypt_text(raw_token)

    def get_access_token(self) -> str:
        if not self.access_token_encrypted:
            return ""
        return decrypt_text(self.access_token_encrypted)

    def clear_access_token(self) -> None:
        self.access_token_encrypted = ""
        self.token_expires_at = None


class PosterInstallation(TimeStampedModel):
    """Botera Shop installed from Poster's catalog (step 8.3б, owner
    2026-12-09): Poster's return came without a press of «Подключить Poster»
    in Admin, so it belongs to no venue yet. The code was traded at once (it
    lives briefly); the token waits here, encrypted, until the owner of a
    venue in Botera links it from the browser of the installation
    (``services.py:link_installation``) — then it moves to the venue's
    ``PosterConnection`` and is gone from here. Without a venue in Botera
    (8.3в) the browser leaves a request (``request_installation``): the
    platform sees «Заявки из Poster», makes the venue and links it."""

    class Status(models.TextChoices):
        PENDING = "pending", _lazy("Ждёт заведение")
        REQUESTED = "requested", _lazy("Заявка")
        LINKED = "linked", _lazy("Связана с заведением")
        REMOVED = "removed", _lazy("Удалена в Poster")

    WAITING = (Status.PENDING, Status.REQUESTED)

    account = models.CharField(
        max_length=63, validators=[poster_account_validator], verbose_name=_lazy("Аккаунт Poster"),
    )
    account_number = models.CharField(max_length=32, verbose_name=_lazy("Номер аккаунта Poster"))
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING,
        verbose_name=_lazy("Статус"),
    )
    # Fernet with BOT_TOKEN_ENCRYPTION_KEY, as in the connection; never shown.
    access_token_encrypted = models.TextField(blank=True, verbose_name=_lazy("Токен (зашифрован)"))
    token_expires_at = models.DateTimeField(
        null=True, blank=True, verbose_name=_lazy("Токен действует до"),
    )
    tariff = models.JSONField(default=dict, blank=True, verbose_name=_lazy("Тариф Poster"))
    available_spots = models.JSONField(
        default=list, blank=True, verbose_name=_lazy("Точки аккаунта"),
    )
    poster_user_id = models.PositiveIntegerField(
        null=True, blank=True, verbose_name=_lazy("Установил в Poster (ID сотрудника)"),
    )
    poster_user_name = models.CharField(
        max_length=120, blank=True, verbose_name=_lazy("Установил в Poster"),
    )
    # The request of a venue without Botera (8.3в).
    contact_name = models.CharField(max_length=120, blank=True, verbose_name=_lazy("Имя"))
    contact_phone = models.CharField(max_length=32, blank=True, verbose_name=_lazy("Телефон"))
    venue_name = models.CharField(max_length=255, blank=True,
                                  verbose_name=_lazy("Название заведения"))
    comment = models.TextField(blank=True, verbose_name=_lazy("Комментарий"))
    requested_at = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Заявка"))
    partner = models.ForeignKey(
        "partners.Partner", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="+", verbose_name=_lazy("Заведение"),
        help_text=_lazy("Пока заявка не связана — заведение, к которому платформа её подключит."),
    )
    linked_by = models.ForeignKey(
        "users.User", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="+", verbose_name=_lazy("Связал"),
    )
    linked_at = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Связана"))

    class Meta:
        verbose_name = _lazy("установка из Poster")
        verbose_name_plural = _lazy("Установки из Poster")
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["account", "status"], name="poster_install_account_idx")]

    def __str__(self) -> str:
        return f"Poster {self.account}"

    def set_access_token(self, raw_token: str) -> None:
        self.access_token_encrypted = encrypt_text(raw_token)

    def get_access_token(self) -> str:
        if not self.access_token_encrypted:
            return ""
        return decrypt_text(self.access_token_encrypted)

    def clear_access_token(self) -> None:
        self.access_token_encrypted = ""
        self.token_expires_at = None


class PosterRef(PartnerBoundModel):
    """Which Botera object a Poster object became (menu sync, step 3; halls
    and tables — ``floor_sync``, v3.1)."""

    class Kind(models.TextChoices):
        CATEGORY = "category", _lazy("Категория")
        PRODUCT = "product", _lazy("Позиция")
        VARIANT = "variant", _lazy("Вариант")
        MODIFIER_GROUP = "modifier_group", _lazy("Группа добавок")
        MODIFIER = "modifier", _lazy("Добавка")
        HALL = "hall", _lazy("Зал")
        TABLE = "table", _lazy("Стол")

    kind = models.CharField(max_length=16, choices=Kind.choices, verbose_name=_lazy("Что это"))
    # A variant has no id of its own in Poster: «<product_id>:<modificator_id>».
    poster_id = models.CharField(max_length=64, verbose_name=_lazy("ID в Poster"))
    object_id = models.UUIDField(verbose_name=_lazy("ID в Botera"))
    removed_in_poster = models.BooleanField(default=False, verbose_name=_lazy("Удалено в Poster"))
    # What Poster said at the last sync (categories and items): only a change
    # there hides or shows the row, so Botera's stop list survives (step 3).
    hidden_in_poster = models.BooleanField(default=False, verbose_name=_lazy("Скрыто в Poster"))
    # A product's «без скидки» in Poster (``nodiscount``): the register gives
    # it no client discount, the bot neither (PQ-061, owner 2026-12-08).
    no_discount = models.BooleanField(default=False, verbose_name=_lazy("Без скидки в Poster"))
    # Poster's stock (owner 2026-12-10): where a product or a size is on the
    # storage (``ingredient_id``) and what the stock said at the last reading.
    stock_id = models.CharField(
        max_length=32, blank=True, verbose_name=_lazy("ID на складе Poster"),
    )
    out_of_stock = models.BooleanField(default=False, verbose_name=_lazy("Нет на складе Poster"))
    # A dish's tech card in Poster (warehouse step 7, owner 2026-12-11), read
    # with the menu when it is wanted (``menu_sync.fetch_menu``): what one
    # portion takes — [{"id", "name", "netto", "unit", "stock_unit", "prepack",
    # "cost"}], ``netto`` in ``unit``, ``cost`` in kopecks, as Poster gives.
    recipe = models.JSONField(default=list, blank=True, verbose_name=_lazy("Техкарта Poster"))

    class Meta:
        verbose_name = _lazy("соответствие Poster")
        verbose_name_plural = _lazy("Соответствия Poster")
        constraints = [
            models.UniqueConstraint(
                fields=["partner", "kind", "poster_id"], name="poster_ref_unique_poster_object",
            ),
            models.UniqueConstraint(
                fields=["partner", "kind", "object_id"], name="poster_ref_unique_botera_object",
            ),
        ]

    def __str__(self) -> str:
        return venue_label(self, f"{self.get_kind_display()} {self.poster_id}")

    MENU_KINDS = (Kind.CATEGORY, Kind.PRODUCT, Kind.VARIANT, Kind.MODIFIER_GROUP, Kind.MODIFIER)
    FLOOR_KINDS = (Kind.HALL, Kind.TABLE)

    @staticmethod
    def variant_key(product_id, modificator_id) -> str:
        return f"{product_id}:{modificator_id}"


class PosterGuestDiscount(PartnerBoundModel):
    """The discount the venue's Poster gives a guest, found by the guest's
    phone (PQ-061, owner 2026-12-08; ``loyalty.py``): kept so the bot does
    not ask Poster at every step and, when Poster does not answer, gives the
    last one found for a day."""

    guest = models.ForeignKey(
        "users.GuestProfile", on_delete=models.CASCADE, related_name="+",
        verbose_name=_lazy("Гость"),
    )
    account = models.CharField(max_length=63, verbose_name=_lazy("Аккаунт Poster"))
    phone = models.CharField(max_length=32, verbose_name=_lazy("Телефон, цифры"))
    poster_client_id = models.PositiveBigIntegerField(
        null=True, blank=True, verbose_name=_lazy("Клиент Poster"),
    )
    percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=0, verbose_name=_lazy("Скидка, %"),
    )
    checked_at = models.DateTimeField(verbose_name=_lazy("Проверено"))

    class Meta:
        verbose_name = _lazy("скидка гостя в Poster")
        verbose_name_plural = _lazy("Скидки гостей в Poster")
        constraints = [
            models.UniqueConstraint(
                fields=["partner", "guest"], name="poster_guest_discount_unique",
            ),
        ]

    def __str__(self) -> str:
        return venue_label(self, f"{self.percent} %")


class PosterOrderPush(PartnerBoundModel):
    """Sending one Botera order to the Poster register (outbox, step 5)."""

    class Status(models.TextChoices):
        PENDING = "pending", _lazy("Ждёт отправки")
        SENDING = "sending", _lazy("Отправляется")
        SENT = "sent", _lazy("В Poster")
        FAILED = "failed", _lazy("Не дошёл")
        UNKNOWN = "unknown", _lazy("Неизвестно, проверяется")

    order = models.OneToOneField(
        "orders.Order", on_delete=models.CASCADE, related_name="poster_push",
        verbose_name=_lazy("Заказ"),
    )
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING,
        verbose_name=_lazy("Статус"),
    )
    attempts = models.PositiveSmallIntegerField(default=0, verbose_name=_lazy("Попыток"))
    claimed_at = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Взят в работу"))
    sent_at = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Отправлен"))
    incoming_order_id = models.PositiveBigIntegerField(
        null=True, blank=True, verbose_name=_lazy("Онлайн-заказ Poster"),
    )
    transaction_id = models.PositiveBigIntegerField(
        null=True, blank=True, verbose_name=_lazy("Чек Poster"),
    )
    poster_sum = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True, verbose_name=_lazy("Сумма чека"),
    )
    poster_payed_sum = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
        verbose_name=_lazy("Оплачено по чеку"),
    )
    # Cash is rounded at the register (NBU No. 115, 2025): what it took above
    # (+) or below (−) the exact sum; Botera's payment is the exact sum.
    poster_rounding = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
        verbose_name=_lazy("Округление наличных"),
        help_text=_lazy("Сколько касса взяла сверх точной суммы (+) или меньше неё (−), "
                        "округляя наличные. В Botera оплата — точной суммой."),
    )
    last_error = models.TextField(blank=True, verbose_name=_lazy("Последняя ошибка"))
    # What the register said last (step 6): the online order 0 new / 1
    # accepted / 7 rejected; the check 0 open / 2 closed / 3 removed / 4
    # rejected; ``pay_type`` 0 none / 1 cash / 2 card / 3 mixed.
    poster_status = models.PositiveSmallIntegerField(
        null=True, blank=True, verbose_name=_lazy("Статус онлайн-заказа"),
    )
    check_status = models.PositiveSmallIntegerField(
        null=True, blank=True, verbose_name=_lazy("Статус чека"),
    )
    pay_type = models.PositiveSmallIntegerField(
        null=True, blank=True, verbose_name=_lazy("Оплата по чеку"),
    )
    # What staff must look at by hand (PQ-059); told once when it appears.
    attention = models.CharField(
        max_length=255, blank=True, verbose_name=_lazy("Требует внимания"),
    )

    class Meta:
        verbose_name = _lazy("передача заказа в Poster")
        verbose_name_plural = _lazy("Передача заказов в Poster")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return venue_label(self, f"#{self.order.public_id}")


class PosterWebhookEvent(TimeStampedModel):
    """Inbox of Poster webhooks: one row per event, however often Poster
    repeats it (step 4). The venue is known only after the signature is
    checked and the account matched to a connection."""

    class Status(models.TextChoices):
        RECEIVED = "received", _lazy("Принят")
        PROCESSED = "processed", _lazy("Обработан")
        IGNORED = "ignored", _lazy("Не наш")
        FAILED = "failed", _lazy("Ошибка")

    partner = models.ForeignKey(
        "partners.Partner", null=True, blank=True, on_delete=models.CASCADE,
        related_name="poster_webhook_events", verbose_name=_lazy("Заведение"),
    )
    dedupe_key = models.CharField(max_length=64, unique=True, verbose_name=_lazy("Ключ события"))
    account = models.CharField(max_length=63, verbose_name=_lazy("Аккаунт Poster"))
    entity = models.CharField(max_length=32, verbose_name=_lazy("Объект"))
    entity_id = models.CharField(max_length=64, verbose_name=_lazy("ID объекта"))
    action = models.CharField(max_length=32, verbose_name=_lazy("Действие"))
    event_time = models.PositiveBigIntegerField(verbose_name=_lazy("Время события"))
    payload = models.JSONField(default=dict, blank=True, verbose_name=_lazy("Данные"))
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.RECEIVED,
        verbose_name=_lazy("Статус"),
    )
    processed_at = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Обработан"))
    error = models.TextField(blank=True, verbose_name=_lazy("Ошибка"))

    class Meta:
        verbose_name = _lazy("вебхук Poster")
        verbose_name_plural = _lazy("Вебхуки Poster")
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "created_at"], name="poster_webhook_status_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.account} {self.entity} {self.action} {self.entity_id}"

    @staticmethod
    def dedupe_key_for(body: dict) -> str:
        """The same event gives the same key; ``data`` is part of it: Poster
        sends several events of one object in the same second (step 0).
        The signature is not: it does not tell events apart."""

        data = body.get("data")
        if data is not None and not isinstance(data, str):
            data = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        parts = [
            str(body.get(name, "")) for name in ("account", "object", "object_id", "action", "time")
        ]
        parts.append(data or "")
        return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
