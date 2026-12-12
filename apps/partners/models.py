import hashlib
import re
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.validators import FileExtensionValidator, MaxValueValidator, MinValueValidator
from django.db import models

from apps.partners.branding import (
    LOGO_EXTENSIONS,
    compress_logo,
    logo_path,
    validate_color,
    validate_logo,
)
from core.database.models import TimeStampedModel
from core.i18n import LANGUAGE_NAMES, LANGUAGES, _, default_language
from core.i18n import gettext_lazy as _lazy
from core.labels import venue_label, within_one_venue
from core.security.crypto import decrypt_text, encrypt_text

MIN_TRANSFER_WAIT_MINUTES = 15
LANGUAGE_CHOICES = [(code, LANGUAGE_NAMES[code]) for code in LANGUAGES]
GUEST_LANGUAGE_FIELDS = {code: f"language_{code}" for code in LANGUAGES}


class Network(TimeStampedModel):
    """Several venues of one business (PQ-047). A venue stays a partner with
    its own menu, tables, orders and staff; the network only shares what
    the owner's decisions say (one Admin login now; one bot and bonuses in
    later stages). A venue without a network is a network of one."""

    name = models.CharField(max_length=255, verbose_name=_lazy("Название сети"))
    # PQ-047, stage 2: one bot for every venue; the guest picks the venue
    # after /start (apps/partners/networks.py). Venues need no bots of their own.
    bot = models.OneToOneField(
        "partners.BotInstance",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="network_of",
        verbose_name=_lazy("Бот сети"),
        help_text=_lazy(
            "Один бот на все точки: гость выбирает заведение после /start, QR стола "
            "выбирает его сам. Своих ботов точкам не нужно.",
        ),
    )

    class BonusMode(models.TextChoices):
        SEPARATE = "separate", _lazy("Раздельные: свой баланс в каждой точке")
        SHARED = "shared", _lazy("Общие: один баланс во всех точках")

    # PQ-047, stage 3: each venue accrues by its own programs; with a shared
    # balance the guest spends it at any venue (apps/bonuses/services.py).
    bonus_mode = models.CharField(
        max_length=16,
        choices=BonusMode.choices,
        default=BonusMode.SEPARATE,
        verbose_name=_lazy("Бонусы в сети"),
        help_text=_lazy(
            "Общие: бонусы, накопленные в точках, складываются; каждая точка начисляет по "
            "своей программе, тратить можно в любой; один код гостя на сеть. Включив общие, "
            "обратно переключить нельзя.",
        ),
    )

    class Meta:
        verbose_name = _lazy("сеть заведений")
        verbose_name_plural = _lazy("Сети заведений")
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    def clean(self) -> None:
        super().clean()
        if self.bot_id is not None and (
            self.pk is None or self.bot.partner.network_id != self.pk
        ):
            raise ValidationError(
                {"bot": _("Выберите бота одной из точек этой сети.")}
            )


class Partner(TimeStampedModel):
    """Venue or business account that owns isolated data inside the platform."""

    class Status(models.TextChoices):
        DRAFT = "draft", _lazy("Черновик")
        ACTIVE = "active", _lazy("Работает")
        SUSPENDED = "suspended", _lazy("Приостановлен")

    name = models.CharField(max_length=255, verbose_name=_lazy("Название заведения"))
    slug = models.SlugField(unique=True, verbose_name=_lazy("Код (slug)"))
    timezone = models.CharField(
        max_length=64,
        default="Europe/Kyiv",
        help_text=_lazy("Часовой пояс заведения (IANA), например Europe/Kyiv."),
        verbose_name=_lazy("Часовой пояс"),
    )
    contact_phone = models.CharField(max_length=32, blank=True, verbose_name=_lazy(
        "Контактный телефон",
    ))
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.DRAFT,
        verbose_name=_lazy("Статус"),
    )
    network = models.ForeignKey(
        Network,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="points",
        verbose_name=_lazy("Сеть"),
        help_text=_lazy("Точки одной сети: один вход владельца в Admin и отчёт по сети."),
    )
    address = models.CharField(
        max_length=255,
        blank=True,
        verbose_name=_lazy("Адрес"),
        help_text=_lazy("Гость сети видит его, когда выбирает заведение."),
    )

    class Meta:
        verbose_name = _lazy("заведение")
        verbose_name_plural = _lazy("Заведения")
        ordering = ["name"]

    def clean(self) -> None:
        super().clean()
        # Reports and bonus rules build ZoneInfo(partner.timezone); an unknown
        # name would break them at runtime.
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValidationError({"timezone": "Unknown timezone name."}) from exc

    def __str__(self) -> str:
        return self.name


class BotInstance(TimeStampedModel):
    """Telegram bot configuration attached to a partner and used at runtime."""

    USERNAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,}$")
    TOKEN_PATTERN = re.compile(r"^\d+:[A-Za-z0-9_-]{20,}$")
    PLACEHOLDER_TOKEN_PREFIX = "seed-placeholder-token-"

    class Mode(models.TextChoices):
        POLLING = "polling", "Polling"
        WEBHOOK = "webhook", "Webhook"

    partner = models.ForeignKey(
        Partner,
        on_delete=models.CASCADE,
        related_name="bot_instances",
        verbose_name=_lazy("Заведение"),
    )
    display_name = models.CharField(max_length=255, verbose_name=_lazy("Название бота"))
    username = models.CharField(max_length=255, unique=True, verbose_name=_lazy("Имя бота (@)"))
    token_encrypted = models.TextField(verbose_name=_lazy("Токен (зашифрован)"))
    mode = models.CharField(
        max_length=16,
        choices=Mode.choices,
        default=Mode.POLLING,
        verbose_name=_lazy("Режим"),
    )
    webhook_url = models.URLField(blank=True, verbose_name=_lazy("Адрес webhook"))
    is_active = models.BooleanField(default=True, verbose_name=_lazy("Включён"))

    class RuntimeState(models.TextChoices):
        # Written by the bot service (bot/supervisor.py) on every check:
        # a broken bot is skipped and shown here, the others keep working
        # (PQ-041).
        UNKNOWN = "", _lazy("Ещё не проверен")
        RUNNING = "running", _lazy("Работает")
        RUNNING_SUSPENDED = "running_suspended", _lazy(
            "Работает: заведение приостановлено — бот отвечает, что работа приостановлена"
        )
        PLACEHOLDER_TOKEN = "placeholder_token", _lazy(
            "Не запущен: демо-токен — вставьте настоящий токен из @BotFather"
        )
        INVALID_TOKEN = "invalid_token", _lazy(
            "Не запущен: токен с ошибкой — скопируйте его из @BotFather целиком"
        )
        UNREADABLE_TOKEN = "unreadable_token", _lazy(
            "Не запущен: токен не расшифровывается — сохраните его заново"
        )
        DUPLICATE_TOKEN = "duplicate_token", _lazy(
            "Не запущен: этот токен уже у другого бота"
        )
        TOKEN_REJECTED = "token_rejected", _lazy(
            "Не запущен: Telegram не принимает токен — выпустите новый в @BotFather"
        )
        CONFLICT = "conflict", _lazy(
            "Сбой: этот токен опрашивает ещё одна программа — остановите её"
        )
        WEBHOOK = "webhook", _lazy("Не запущен: режим webhook пока не поддерживается")

    runtime_state = models.CharField(
        max_length=32,
        choices=RuntimeState.choices,
        default=RuntimeState.UNKNOWN,
        blank=True,
        editable=False,
        verbose_name=_lazy("Состояние"),
    )
    runtime_checked_at = models.DateTimeField(
        null=True, blank=True, editable=False, verbose_name=_lazy("Состояние с")
    )

    class Meta:
        verbose_name = _lazy("бот")
        verbose_name_plural = _lazy("Боты")
        ordering = ["partner__name", "username"]
        constraints = [
            models.UniqueConstraint(
                fields=["partner", "username"],
                name="unique_bot_username_per_partner",
            )
        ]

    def __str__(self) -> str:
        return venue_label(self, f"@{self.username}")

    @classmethod
    def normalize_username(cls, value: str) -> str:
        return value.strip().removeprefix("@")

    @classmethod
    def looks_like_valid_username(cls, value: str) -> bool:
        return bool(cls.USERNAME_PATTERN.fullmatch(cls.normalize_username(value)))

    @classmethod
    def looks_like_valid_token(cls, value: str) -> bool:
        return bool(cls.TOKEN_PATTERN.fullmatch(value.strip()))

    @classmethod
    def is_placeholder_token(cls, value: str) -> bool:
        return value.strip().startswith(cls.PLACEHOLDER_TOKEN_PREFIX)

    @property
    def token(self) -> str:
        return decrypt_text(self.token_encrypted)

    def set_token(self, raw_token: str) -> None:
        self.token_encrypted = encrypt_text(raw_token)

    @property
    def has_usable_token(self) -> bool:
        try:
            raw_token = self.token
        except ImproperlyConfigured:
            return False
        return self.looks_like_valid_token(raw_token) and not self.is_placeholder_token(raw_token)

    @property
    def runtime_state_label(self) -> str:
        """What the bot service found (PQ-041), in the reader's language."""

        if not self.is_active:
            return str(_lazy("Выключен"))
        return str(self.RuntimeState(self.runtime_state).label)

    @property
    def token_status_label(self) -> str:
        try:
            raw_token = self.token
        except ImproperlyConfigured:
            return "invalid"
        if self.is_placeholder_token(raw_token):
            return "placeholder"
        if self.looks_like_valid_token(raw_token):
            return "ready"
        return "invalid"


# The time of a pickup or delivery order (PQ-063, step 1).
TIME_STEP_CHOICES = [
    (10, _lazy("10 минут")), (15, _lazy("15 минут")), (20, _lazy("20 минут")),
    (30, _lazy("30 минут")), (60, _lazy("1 час")),
]
DAYS_AHEAD_CHOICES = [
    (0, _lazy("Только сегодня")), (1, _lazy("Сегодня и завтра")), (2, _lazy("3 дня")),
    (6, _lazy("Неделя")),
]
MAX_LEAD_MINUTES = 24 * 60


class PartnerBotSettings(TimeStampedModel):
    """Partner-level bot texts, button labels, and lightweight behavior flags."""

    partner = models.OneToOneField(
        Partner,
        on_delete=models.CASCADE,
        related_name="bot_settings",
        verbose_name=_lazy("Заведение"),
    )
    module_menu_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Меню"),
        help_text=_lazy("Категории и позиции. Нужен для заказов и быстрых продаж."),
    )
    module_showcase_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Расширенная витрина"),
        help_text=_lazy(
            "У позиций: порция (300 мл, 250 г), старая цена, метки («Хит», «Веган», свои), "
            "ещё фото, характеристики, артикул и штрихкод. Гости видят их, пока модуль "
            "включён. Требует меню.",
        ),
    )
    module_options_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Варианты и добавки"),
        help_text=_lazy(
            "Варианты позиции со своей ценой (размер, цвет, фасовка: 250 мл, M, 500 г) и "
            "группы добавок (сиропы, соусы, «без лука»). Гость выбирает их при заказе, "
            "персонал — в быстрой продаже. Требует меню.",
        ),
    )
    module_stock_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Склад"),
        help_text=_lazy(
            "Остатки позиций и вариантов с отметкой «Учитывать остаток»: заказ списывает при "
            "оформлении, отмена возвращает, продажа на кассе списывает; гость видит «нет в "
            "наличии» и «осталось мало». В разделе «Склад» — товары и ингредиенты, приходы с "
            "ценой закупки, списания и инвентаризации. Требует меню.",
        ),
    )
    # Warehouse step 3 (PQ-064, owner 2026-12-10): its own module, works
    # without «Склад» (the recipe and its cost only).
    module_tech_cards_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Техкарты"),
        help_text=_lazy(
            "Состав позиций, вариантов и добавок из ингредиентов, себестоимость и наценка. "
            "Цена ингредиента — со «Складом» средняя из приходов, без него — та, что указана "
            "у ингредиента. Требует меню.",
        ),
    )
    # Step 4 (owner 2026-12-10): off by default — a new venue's counts are
    # rough, selling may take ingredients below zero.
    tech_cards_hide_short = models.BooleanField(
        default=False,
        verbose_name=_lazy("Блюдо — «нет в наличии», когда ингредиента не хватает на порцию"),
        help_text=_lazy(
            "Гость видит «нет в наличии», онлайн-заказ не оформится; на кассе продать можно — "
            "ингредиенты уйдут в минус. Выключено — продаём всегда. Нужны «Склад» и «Техкарты».",
        ),
    )
    module_tables_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Столы и QR-сессии"),
        help_text=_lazy("Сценарий заказа за столом. Нужен для вызова персонала и запроса счёта."),
    )
    # PQ-052: halls and tables on a grid, the state of each table.
    module_floor_plan_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Схема зала"),
        help_text=_lazy(
            "Залы и столы на схеме: владелец и менеджер расставляют их в Admin, персонал "
            "видит, где свободно, где гости, где просят счёт или зовут. Требует столы.",
        ),
    )
    # PQ-052, step 2: staff order to a table from the tablet for a guest
    # without the bot.
    module_table_orders_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Заказ на стол с планшета"),
        help_text=_lazy(
            "Официант, бармен, менеджер или владелец нажимает стол на схеме и делает заказ "
            "за гостя без бота: заказ сразу принят и уходит на кухню и бар, счёт стола растёт. "
            "Требует схему зала и заказы.",
        ),
    )
    # PQ-052, step 3: tables booked by staff and in Admin.
    module_reservations_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Бронь столов"),
        help_text=_lazy(
            "Персонал на экране и в Admin бронирует столы: имя, телефон, гости, время. Стол "
            "не забронировать дважды на одно время; за час до брони он помечен на схеме. "
            "Требует схему зала.",
        ),
    )
    module_delivery_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Доставка"),
        help_text=_lazy("Сценарий заказа на доставку. Включается независимо от столов."),
    )
    module_pickup_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Самовывоз"),
        help_text=_lazy("Сценарий заказа на самовывоз. Включается независимо от столов."),
    )
    # Payment options per remote module (PQ-033): the owner turns on what the
    # bot offers; when both are on, the guest chooses at checkout.
    pickup_pay_transfer = models.BooleanField(
        default=True,
        verbose_name=_lazy("Самовывоз: оплата переводом заранее"),
        help_text=_lazy("Гость переводит деньги на реквизиты, персонал подтверждает поступление."),
    )
    pickup_pay_on_receipt = models.BooleanField(
        default=False,
        verbose_name=_lazy("Самовывоз: оплата при получении"),
        help_text=_lazy("Гость платит на месте наличными или картой, заказ сразу идёт в работу."),
    )
    # When the guest may want it (PQ-063, step 1, owner 2026-12-09):
    # ``apps/billing/order_time.py``.
    pickup_time_choice = models.BooleanField(
        default=True,
        verbose_name=_lazy("Самовывоз: гость выбирает время"),
        help_text=_lazy(
            "Кроме «Как можно скорее» — день и время в часах работы. Выключено — только "
            "«Как можно скорее».",
        ),
    )
    pickup_time_step = models.PositiveSmallIntegerField(
        default=15,
        choices=TIME_STEP_CHOICES,
        verbose_name=_lazy("Самовывоз: шаг времени"),
    )
    pickup_lead_minutes = models.PositiveSmallIntegerField(
        default=20,
        validators=[MaxValueValidator(MAX_LEAD_MINUTES)],
        verbose_name=_lazy("Самовывоз: ближайшее время — через, минут"),
        help_text=_lazy("Сколько нужно, чтобы заказ был готов. «Как можно скорее» — без этого."),
    )
    pickup_days_ahead = models.PositiveSmallIntegerField(
        default=1,
        choices=DAYS_AHEAD_CHOICES,
        verbose_name=_lazy("Самовывоз: на сколько дней вперёд"),
    )
    pickup_when_closed = models.BooleanField(
        default=False,
        verbose_name=_lazy("Самовывоз: заказ, когда закрыто"),
        help_text=_lazy(
            "Пока закрыто, гость выбирает время после открытия. Выключено — пока закрыто, "
            "заказ не принимается.",
        ),
    )
    delivery_pay_transfer = models.BooleanField(
        default=True,
        verbose_name=_lazy("Доставка: оплата переводом заранее"),
        help_text=_lazy("Гость переводит деньги на реквизиты, персонал подтверждает поступление."),
    )
    delivery_pay_on_receipt = models.BooleanField(
        default=False,
        verbose_name=_lazy("Доставка: оплата курьеру при получении"),
        help_text=_lazy("Гость платит курьеру наличными или картой, заказ сразу идёт в работу."),
    )
    # When the guest may want it (PQ-063, step 1, owner 2026-12-09):
    # ``apps/billing/order_time.py``.
    delivery_time_choice = models.BooleanField(
        default=True,
        verbose_name=_lazy("Доставка: гость выбирает время"),
        help_text=_lazy(
            "Кроме «Как можно скорее» — день и время в часах работы. Выключено — только "
            "«Как можно скорее».",
        ),
    )
    delivery_time_step = models.PositiveSmallIntegerField(
        default=15,
        choices=TIME_STEP_CHOICES,
        verbose_name=_lazy("Доставка: шаг времени"),
    )
    delivery_lead_minutes = models.PositiveSmallIntegerField(
        default=60,
        validators=[MaxValueValidator(MAX_LEAD_MINUTES)],
        verbose_name=_lazy("Доставка: ближайшее время — через, минут"),
        help_text=_lazy(
            "Сколько нужно, чтобы приготовить и довезти. «Как можно скорее» — без этого.",
        ),
    )
    delivery_days_ahead = models.PositiveSmallIntegerField(
        default=1,
        choices=DAYS_AHEAD_CHOICES,
        verbose_name=_lazy("Доставка: на сколько дней вперёд"),
    )
    delivery_when_closed = models.BooleanField(
        default=False,
        verbose_name=_lazy("Доставка: заказ, когда закрыто"),
        help_text=_lazy(
            "Пока закрыто, гость выбирает время после открытия. Выключено — пока закрыто, "
            "заказ не принимается.",
        ),
    )
    # Zones (PQ-063, step 2, owner 2026-12-09): rings around the venue's
    # point, each with its own price and time — ``DeliveryZone``.
    delivery_zones_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Доставка по зонам"),
        help_text=_lazy(
            "Цена, бесплатно от суммы, минимальный заказ и время доставки — по зоне гостя "
            "(вкладка «Зоны доставки»); гость обязательно отмечает точку на карте. Дальше "
            "последней зоны не доставляем.",
        ),
    )
    # Set on the map in Admin (the settings form's «Точка заведения»).
    delivery_origin_latitude = models.DecimalField(
        max_digits=9, decimal_places=6, null=True, blank=True, editable=False,
        verbose_name=_lazy("Точка заведения: широта"),
    )
    delivery_origin_longitude = models.DecimalField(
        max_digits=9, decimal_places=6, null=True, blank=True, editable=False,
        verbose_name=_lazy("Точка заведения: долгота"),
    )
    module_shipping_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Отправка почтой"),
        help_text=(
            _lazy(
                "Сценарий отправки заказа почтовой службой: гость выбирает службу и отделение, "
                "персонал отправляет и вводит ТТН. Без часов работы.",
            )
        ),
    )
    shipping_nova_poshta = models.BooleanField(default=True, verbose_name=_lazy(
        "Служба: Нова Пошта",
    ))
    shipping_ukrposhta = models.BooleanField(default=False, verbose_name=_lazy("Служба: Укрпошта"))
    shipping_meest = models.BooleanField(default=False, verbose_name=_lazy("Служба: Meest"))
    shipping_cost_carrier = models.BooleanField(
        default=True,
        verbose_name=_lazy("Пересылка: по тарифу перевозчика"),
        help_text=_lazy("Получатель платит за пересылку на почте; в заказе её нет."),
    )
    shipping_cost_fixed = models.BooleanField(
        default=False,
        verbose_name=_lazy("Пересылка: фиксированная цена в заказе"),
        help_text=_lazy("Цена ниже добавляется к заказу строкой «Пересылка»."),
    )
    shipping_fee = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_lazy("Цена пересылки, грн"),
        help_text=_lazy("Для варианта «фиксированная цена в заказе». 0 — бесплатно."),
    )
    shipping_free_from = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_lazy("Бесплатная пересылка от суммы, грн"),
        help_text=_lazy("Для варианта «фиксированная цена в заказе». Пусто — всегда платная."),
    )
    shipping_min_order = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_lazy("Минимальная сумма заказа на отправку, грн"),
        help_text=_lazy("0 — без минимума."),
    )
    shipping_pay_transfer = models.BooleanField(
        default=True,
        verbose_name=_lazy("Отправка: оплата переводом заранее"),
        help_text=_lazy("Гость переводит деньги на реквизиты, персонал подтверждает поступление."),
    )
    shipping_pay_on_receipt = models.BooleanField(
        default=False,
        verbose_name=_lazy("Отправка: наложенный платёж"),
        help_text=_lazy("Гость платит на почте при получении; заказ сразу идёт в работу."),
    )
    transfer_payment_details = models.TextField(
        blank=True,
        verbose_name=_lazy("Реквизиты для оплаты переводом"),
        help_text=(
            _lazy(
                "Куда гость переводит деньги за заказы с предоплатой (самовывоз, доставка, "
                "отправка): номер карты или IBAN, получатель. Гость видит этот текст перед "
                "оплатой. Меняет только владелец.",
            )
        ),
    )
    # Unpaid remote orders (AA-037, PQ-036): limits against fake orders.
    remote_unpaid_orders_limit = models.PositiveSmallIntegerField(
        default=2,
        verbose_name=_lazy("Неоплаченных заказов на гостя, не больше"),
        help_text=(
            _lazy(
                "Самовывоз, доставка, отправка: сколько открытых неоплаченных заказов может быть "
                "у одного гостя. 0 — без лимита.",
            )
        ),
    )
    transfer_wait_minutes = models.PositiveSmallIntegerField(
        default=60,
        verbose_name=_lazy("Ждать перевод, минут"),
        help_text=(
            _lazy(
                "Заказ с оплатой переводом, оплату которого никто не подтвердил за это время, "
                "отменяется автоматически, бонусы возвращаются. Не меньше 15; 0 — не отменять.",
            )
        ),
    )
    delivery_fee = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_lazy("Стоимость доставки, грн"),
        help_text=_lazy("Добавляется к заказу отдельной строкой «Доставка». 0 — бесплатно."),
    )
    delivery_free_from = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name=_lazy("Бесплатная доставка от суммы, грн"),
        help_text=_lazy(
            "Если сумма заказа не меньше этой, доставка бесплатна. Пусто — всегда платная.",
        ),
    )
    delivery_min_order = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_lazy("Минимальная сумма заказа на доставку, грн"),
        help_text=_lazy("0 — без минимума."),
    )
    module_cart_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Корзина"),
        help_text=_lazy("Сбор позиций перед заказом. Требует меню и модуль заказов."),
    )
    # PQ-048: the Telegram Mini App next to the bot; the bot keeps working.
    module_webapp_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Mini App (меню и заказ в приложении)"),
        help_text=_lazy(
            "Кнопка «📱 Меню и заказ» в боте открывает меню с фото, корзину и оформление "
            "внутри Telegram. Бот работает как прежде, гость выбирает, где удобнее. Нужен "
            "адрес сайта (WEBAPP_BASE_URL) и модуль корзины.",
        ),
    )
    # PQ-068: the venue's brand in the Mini App over the guest's Telegram theme.
    brand_color = models.CharField(
        max_length=7, blank=True, validators=[validate_color],
        verbose_name=_lazy("Цвет бренда"),
        help_text=_lazy(
            "Кнопки, выбранные вкладки и шапка Mini App и рабочего экрана. Фон и текст "
            "остаются светлыми или тёмными, как в Telegram гостя. Пусто — цвета Telegram.",
        ),
    )
    brand_logo = models.ImageField(
        upload_to=logo_path, blank=True,
        validators=[FileExtensionValidator(LOGO_EXTENSIONS), validate_logo],
        verbose_name=_lazy("Логотип"),
        help_text=_lazy("В шапке Mini App. JPG, PNG или WebP до 2 МБ; хранится уменьшенным "
                        "(до 256 px)."),
    )
    module_staff_screen_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Рабочий экран персонала (Mini App)"),
        help_text=_lazy(
            "Кнопка «Рабочий экран» в «Рабочем режиме» бота открывает в Telegram заказы, "
            "вызовы, счета, быструю продажу и отчёт — по включённым модулям. Не зависит от "
            "Mini App для гостей и корзины. Нужен адрес сайта (WEBAPP_BASE_URL).",
        ),
    )
    module_orders_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Заказы"),
        help_text=_lazy(
            "Оформление и обработку заказов. Требует меню и хотя бы один сценарий: столы, "
            "доставку или самовывоз.",
        ),
    )
    module_billing_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Счета и оплаты"),
        help_text=_lazy(
            "Счета, оплаты и списание бонусов. Требует модуль заказов. Запрос счёта гостем "
            "доступен только при включённых столах.",
        ),
    )
    module_staff_call_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Вызов персонала"),
        help_text=_lazy("Кнопка вызова официанта/бара/кальянщика. Требует столы."),
    )
    module_quick_sale_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Быстрые продажи"),
        help_text=_lazy("Продажа на кассе по коду клиента. Требует меню."),
    )
    # PQ-048, stage 3: a shared tablet at the bar or in the kitchen, without
    # Telegram (apps/orders/kitchen.py).
    module_kitchen_screen_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Экран кухни и бара"),
        help_text=_lazy(
            "Планшет на баре или кухне показывает принятые заказы: «Взять в работу» и "
            "«Готово». Без Telegram, по ссылке экрана из Admin. Требует модуль заказов.",
        ),
    )
    module_reports_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Отчёт дня"),
        help_text=_lazy("Операционный отчёт в staff-боте."),
    )
    # PQ-066: shifts of the staff (step 1), the timesheet, notifications by
    # the shift and the payroll (next steps).
    # PQ-066, step 2: «опоздал» in the timesheet, the venue's own minutes.
    late_after_minutes = models.PositiveSmallIntegerField(
        default=5,
        validators=[MaxValueValidator(240)],
        verbose_name=_lazy("Опоздание — позже начала смены больше чем на, минут"),
        help_text=_lazy("Приход позже начала смены на столько минут и меньше табель не "
                        "считает опозданием. 0 — с первой минуты."),
    )
    # PQ-067: a waiter gets the orders, calls and bills of their tables only.
    waiters_by_tables = models.BooleanField(
        default=False,
        verbose_name=_lazy("Официанты по столам"),
        help_text=_lazy(
            "В смене графика отмечаются столы или залы официанта. Заказы, вызовы и счета "
            "стола приходят официанту на смене, у которого этот стол; стол без такого "
            "официанта — всем официантам на смене.",
        ),
    )
    module_staff_schedule_enabled = models.BooleanField(
        default=False,
        verbose_name=_lazy("Графики сотрудников"),
        help_text=_lazy(
            "Владелец и менеджер ставят смены в Admin («Персонал» → «График смен»), "
            "сотрудник видит свой график в «Рабочем режиме» бота и на рабочем экране и "
            "получает напоминание накануне смены.",
        ),
    )
    auto_close_table_session_after_payment = models.BooleanField(
        default=True,
        verbose_name=_lazy("Закрывать стол после полной оплаты"),
    )
    # Messages to a guest named by code in a booking (PQ-056).
    reservation_confirm_guest = models.BooleanField(
        default=True,
        verbose_name=_lazy("Подтверждать бронь гостю в боте"),
        help_text=_lazy(
            "Если в брони указан код клиента, бот пишет гостю, на какой стол и время "
            "его ждут, и ещё раз — если время или стол изменили."
        ),
    )
    reservation_reminder_minutes = models.PositiveSmallIntegerField(
        default=120,
        validators=[MaxValueValidator(24 * 60)],
        verbose_name=_lazy("Напоминать гостю о брони за, минут"),
        help_text=_lazy(
            "Гостю с кодом клиента бот напоминает о брони за столько минут до неё "
            "(120 — за два часа). 0 — не напоминать."
        ),
    )
    table_session_idle_minutes = models.PositiveSmallIntegerField(
        default=240,
        validators=[MinValueValidator(15), MaxValueValidator(72 * 60)],
        verbose_name=_lazy("Закрывать пустую сессию стола через, минут"),
        help_text=_lazy(
            "Гость отсканировал QR-код и ушёл: сессия без заказов и долгов "
            "закрывается сама, если столько минут ничего не происходило "
            "(120 — два часа; от 15 минут до 72 часов). "
            "С неоплаченным заказом сессию закрывает персонал."
        ),
    )
    max_menu_items_per_category_message = models.PositiveSmallIntegerField(
        default=8,
        verbose_name=_lazy("Позиций меню в одном сообщении"),
    )
    duplicate_request_cooldown_seconds = models.PositiveSmallIntegerField(
        default=45,
        verbose_name=_lazy("Пауза между одинаковыми запросами, с"),
    )
    allow_menu_without_session = models.BooleanField(
        default=True,
        verbose_name=_lazy("Меню без сканирования стола"),
    )
    staff_call_waiter_enabled = models.BooleanField(default=True, verbose_name=_lazy(
        "Вызов: официант",
    ))
    staff_call_bartender_enabled = models.BooleanField(default=True, verbose_name=_lazy(
        "Вызов: бармен",
    ))
    staff_call_hookah_enabled = models.BooleanField(default=True, verbose_name=_lazy(
        "Вызов: кальянщик",
    ))
    extra_config = models.JSONField(
        default=dict,
        blank=True,
        help_text=_lazy("Резерв для будущих флагов и особых настроек бота заведения."),
        verbose_name=_lazy("Доп. настройки (JSON)"),
    )
    # Languages (PQ-040): the guest sees the language of their Telegram when
    # it is enabled here, otherwise the main one, and may switch in the profile.
    default_language = models.CharField(
        max_length=8,
        choices=LANGUAGE_CHOICES,
        default=default_language,
        verbose_name=_lazy("Основной язык бота"),
        help_text=_lazy("Для гостей, чей язык Telegram не включён ниже. Должен быть включён."),
    )
    language_uk = models.BooleanField(default=True, verbose_name=_lazy("Язык гостей: украинский"))
    language_ru = models.BooleanField(default=True, verbose_name=_lazy("Язык гостей: русский"))
    language_en = models.BooleanField(default=True, verbose_name=_lazy("Язык гостей: английский"))

    class Meta:
        verbose_name = _lazy("настройки бота")
        verbose_name_plural = _lazy("Настройки ботов")
        ordering = ["partner__name"]

    def __str__(self) -> str:
        if within_one_venue():
            return str(self._meta.verbose_name)
        return f"{self.partner.name} / bot settings"

    def save(self, *args, **kwargs):
        """The brand colour in one way of writing; a new logo kept small,
        the one it replaces removed after the commit (PQ-068)."""

        self.brand_color = (self.brand_color or "").upper()
        replaced = ""
        if self.pk:
            replaced = (PartnerBotSettings.objects.filter(pk=self.pk)
                        .values_list("brand_logo", flat=True).first() or "")
        logo = self.brand_logo
        if logo and not getattr(logo, "_committed", True):
            logo.save("logo.webp", compress_logo(logo.file), save=False)
        super().save(*args, **kwargs)
        if replaced and replaced != (self.brand_logo.name or ""):
            from django.db import transaction

            storage = self.brand_logo.storage
            transaction.on_commit(lambda: storage.delete(replaced))

    def clean(self) -> None:
        super().clean()
        errors: dict[str, list[str]] = {}

        def add_error(field: str, message: str) -> None:
            errors.setdefault(field, []).append(message)

        if self.module_cart_enabled and not self.module_orders_enabled:
            add_error("module_cart_enabled", "Cart module requires orders module.")
        if self.module_cart_enabled and not self.module_menu_enabled:
            add_error("module_cart_enabled", "Cart module requires menu module.")
        if self.module_orders_enabled and not self.module_menu_enabled:
            add_error("module_orders_enabled", "Orders module requires menu module.")
        if self.module_floor_plan_enabled and not self.module_tables_enabled:
            add_error("module_floor_plan_enabled", _("Схеме зала нужен модуль столов."))
        if self.module_table_orders_enabled and not (
            self.module_floor_plan_enabled and self.module_orders_enabled
        ):
            add_error("module_table_orders_enabled",
                      _("Заказу на стол с планшета нужны схема зала и заказы."))
        if self.module_reservations_enabled and not self.module_floor_plan_enabled:
            add_error("module_reservations_enabled", _("Брони столов нужна схема зала."))
        if self.module_orders_enabled and not (
            self.module_tables_enabled
            or self.module_delivery_enabled
            or self.module_pickup_enabled
            or self.module_shipping_enabled
        ):
            add_error(
                "module_orders_enabled",
                "Orders module requires tables, delivery, pickup or shipping module.",
            )
        for module, title, transfer_field, on_receipt_field in (
            ("module_pickup_enabled", _(
                "самовывоза",
            ), "pickup_pay_transfer", "pickup_pay_on_receipt"),
            (
                "module_delivery_enabled",
                _("доставки"),
                "delivery_pay_transfer",
                "delivery_pay_on_receipt",
            ),
            (
                "module_shipping_enabled",
                _("отправки"),
                "shipping_pay_transfer",
                "shipping_pay_on_receipt",
            ),
        ):
            if not getattr(self, module):
                continue
            if not (getattr(self, transfer_field) or getattr(self, on_receipt_field)):
                add_error(transfer_field, _(
                    "Для {title} включите хотя бы один способ оплаты.",
                    title=title,
                ))
            if getattr(self, transfer_field) and not self.transfer_payment_details.strip():
                add_error(
                    "transfer_payment_details",
                    _("Для {title} с оплатой переводом укажите реквизиты.", title=title),
                )
        if self.module_shipping_enabled:
            if not (self.shipping_nova_poshta or self.shipping_ukrposhta or self.shipping_meest):
                add_error("shipping_nova_poshta", _("Для отправки включите хотя бы одну службу."))
            if not (self.shipping_cost_carrier or self.shipping_cost_fixed):
                add_error(
                    "shipping_cost_carrier",
                    _("Для отправки включите хотя бы один вариант оплаты пересылки."),
                )
        if 0 < self.transfer_wait_minutes < MIN_TRANSFER_WAIT_MINUTES:
            add_error(
                "transfer_wait_minutes",
                _(
                    "Не меньше {min_transfer_wait_minutes} минут (или 0 — не отменять): перевод "
                    "может идти не сразу.",
                    min_transfer_wait_minutes=MIN_TRANSFER_WAIT_MINUTES,
                ),
            )
        for field in (
            "delivery_fee",
            "delivery_free_from",
            "delivery_min_order",
            "shipping_fee",
            "shipping_free_from",
            "shipping_min_order",
        ):
            value = getattr(self, field)
            if value is not None and value < 0:
                add_error(field, _("Сумма не может быть отрицательной."))
        if not getattr(self, GUEST_LANGUAGE_FIELDS.get(self.default_language, ""), False):
            add_error("default_language", _("Основной язык должен быть среди включённых языков."))
        if self.module_billing_enabled and not self.module_orders_enabled:
            add_error("module_billing_enabled", "Billing module requires orders module.")
        if self.module_staff_call_enabled and not self.module_tables_enabled:
            add_error("module_staff_call_enabled", "Staff call module requires tables module.")
        if self.module_quick_sale_enabled and not self.module_menu_enabled:
            add_error("module_quick_sale_enabled", "Quick sale module requires menu module.")
        if self.max_menu_items_per_category_message < 1:
            add_error(
                "max_menu_items_per_category_message",
                "At least one menu item must be shown per category message.",
            )

        if errors:
            raise ValidationError(errors)


class OpeningHours(TimeStampedModel):
    """One opening interval of a venue on a weekday, in the venue's timezone.

    ``closes_at`` at or before ``opens_at`` means the interval ends after
    midnight (for example 18:00–03:00). A venue without intervals is treated
    as always open.
    """

    class Weekday(models.IntegerChoices):
        MONDAY = 0, _lazy("Понедельник")
        TUESDAY = 1, _lazy("Вторник")
        WEDNESDAY = 2, _lazy("Среда")
        THURSDAY = 3, _lazy("Четверг")
        FRIDAY = 4, _lazy("Пятница")
        SATURDAY = 5, _lazy("Суббота")
        SUNDAY = 6, _lazy("Воскресенье")

    class Scope(models.TextChoices):
        # Modules with their own hours; empty = the venue's common hours,
        # used by a module that has none of its own.
        COMMON = "", _lazy("Общие (для всех модулей)")
        PICKUP = "pickup", _lazy("Самовывоз")
        DELIVERY = "delivery", _lazy("Доставка")

    partner = models.ForeignKey(
        Partner,
        on_delete=models.CASCADE,
        related_name="opening_hours",
        verbose_name=_lazy("Заведение"),
    )
    scope = models.CharField(
        max_length=16,
        choices=Scope.choices,
        default=Scope.COMMON,
        blank=True,
        verbose_name=_lazy("Для чего"),
        help_text=(
            _lazy(
                "Свои часы модуля. Если у модуля своих часов нет, действуют общие; если нет и "
                "общих — модуль работает всегда.",
            )
        ),
    )
    weekday = models.PositiveSmallIntegerField(choices=Weekday.choices, verbose_name=_lazy(
        "День недели",
    ))
    opens_at = models.TimeField(verbose_name=_lazy("Открытие"))
    closes_at = models.TimeField(verbose_name=_lazy("Закрытие"))

    class Meta:
        ordering = ["partner_id", "scope", "weekday", "opens_at"]
        verbose_name = _lazy("Часы работы")
        verbose_name_plural = _lazy("Часы работы")

    def __str__(self) -> str:
        prefix = f"{self.get_scope_display()}: " if self.scope else ""
        return (
            f"{prefix}{self.get_weekday_display()} "
            f"{self.opens_at:%H:%M}–{self.closes_at:%H:%M}"
        )

    def clean(self) -> None:
        super().clean()
        if self.opens_at is not None and self.opens_at == self.closes_at:
            raise ValidationError({"closes_at": _(
                "Время закрытия совпадает со временем открытия.",
            )})


class DeliveryZone(TimeStampedModel):
    """A ring of delivery around the venue's point (PQ-063, step 2, owner
    2026-12-09): up to ``radius_km`` in a straight line — its own fee, free
    from a sum, minimum order and delivery time. The guest's zone is the
    smallest ring holding their point; past the last one there is no
    delivery (``apps/billing/delivery_zones.py``)."""

    settings = models.ForeignKey(
        PartnerBotSettings,
        on_delete=models.CASCADE,
        related_name="delivery_zones",
        verbose_name=_lazy("Настройки бота"),
    )
    radius_km = models.DecimalField(
        max_digits=5,
        decimal_places=1,
        validators=[MinValueValidator(Decimal("0.1")), MaxValueValidator(Decimal("200"))],
        verbose_name=_lazy("До, км"),
        help_text=_lazy("По прямой от точки заведения."),
    )
    fee = models.DecimalField(
        max_digits=10, decimal_places=2, default=0, validators=[MinValueValidator(0)],
        verbose_name=_lazy("Цена доставки, грн"),
    )
    free_from = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0)],
        verbose_name=_lazy("Бесплатно от суммы, грн"),
        help_text=_lazy("Пусто — всегда платная."),
    )
    min_order = models.DecimalField(
        max_digits=10, decimal_places=2, default=0, validators=[MinValueValidator(0)],
        verbose_name=_lazy("Минимальный заказ, грн"),
    )
    delivery_minutes = models.PositiveSmallIntegerField(
        default=60,
        validators=[MinValueValidator(1), MaxValueValidator(MAX_LEAD_MINUTES)],
        verbose_name=_lazy("Время доставки, минут"),
        help_text=_lazy("Ближайшее время, которое гость может выбрать, — не раньше."),
    )

    class Meta:
        ordering = ["settings_id", "radius_km"]
        constraints = [
            models.UniqueConstraint(
                fields=["settings", "radius_km"], name="partners_delivery_zone_radius_unique"
            ),
        ]
        verbose_name = _lazy("Зона доставки")
        verbose_name_plural = _lazy("Зоны доставки")

    def __str__(self) -> str:
        return _("до {radius} км", radius=self.radius_km)


def text_key(msgid: str) -> str:
    return hashlib.sha1(msgid.encode("utf-8")).hexdigest()


class BotText(TimeStampedModel):
    """The owner's own wording of a bot text in one language (PQ-040).

    ``msgid`` is the catalog text (Russian, as in the code); the bot shows
    ``text`` instead of the catalog translation for this partner and language.
    """

    partner = models.ForeignKey(
        Partner,
        on_delete=models.CASCADE,
        related_name="bot_texts",
        verbose_name=_lazy("Заведение"),
    )
    language = models.CharField(max_length=8, choices=LANGUAGE_CHOICES, verbose_name=_lazy("Язык"))
    msgid = models.TextField(verbose_name=_lazy("Текст в каталоге"))
    key = models.CharField(max_length=40, editable=False, verbose_name=_lazy("Ключ"))
    text = models.TextField(verbose_name=_lazy("Свой текст"))

    class Meta:
        ordering = ["partner_id", "language", "msgid"]
        verbose_name = _lazy("текст бота")
        verbose_name_plural = _lazy("Тексты бота")
        constraints = [
            models.UniqueConstraint(
                fields=["partner", "language", "key"], name="uniq_bot_text_per_language"
            )
        ]

    def __str__(self) -> str:
        return f"{self.language}: {self.text[:60]}"

    def clean(self) -> None:
        super().clean()
        from apps.partners.bot_texts import BUTTON_TEXTS, editable_texts, text_problems
        from core.i18n import _, gettext_in

        if self.msgid not in editable_texts():
            raise ValidationError({"msgid": _("Такого текста нет в каталоге бота.")})
        problems = text_problems(self.msgid, self.text)
        if not problems and self.msgid in BUTTON_TEXTS.values() and self.partner_id:
            label = self.text.strip()
            own = dict(
                BotText.objects.filter(partner_id=self.partner_id, language=self.language)
                .exclude(id=self.id)
                .values_list("msgid", "text")
            )
            for other in BUTTON_TEXTS.values():
                if other == self.msgid:
                    continue
                if (own.get(other) or gettext_in(self.language, other)).strip() == label:
                    problems.append(_("Такая подпись уже у другой кнопки: бот их спутает."))
                    break
        if problems:
            raise ValidationError({"text": problems})

    def save(self, *args, **kwargs):
        self.key = text_key(self.msgid)
        super().save(*args, **kwargs)


class NetworkGuestChoice(TimeStampedModel):
    """The venue a guest chose in the network's bot (PQ-047, stage 2)."""

    network = models.ForeignKey(
        Network, on_delete=models.CASCADE, related_name="guest_choices",
        verbose_name=_lazy("Сеть"),
    )
    telegram_account = models.ForeignKey(
        "users.TelegramAccount", on_delete=models.CASCADE, related_name="network_choices",
        verbose_name="Telegram",
    )
    # Empty until the guest picks; a /start link that did not name a venue
    # waits in ``pending_start`` and is handled once they pick.
    partner = models.ForeignKey(
        Partner, on_delete=models.CASCADE, related_name="network_guest_choices",
        null=True, blank=True, verbose_name=_lazy("Заведение"),
    )
    pending_start = models.CharField(
        max_length=64, blank=True, verbose_name=_lazy("Ссылка до выбора")
    )

    class Meta:
        verbose_name = _lazy("выбор заведения гостем")
        verbose_name_plural = _lazy("Выбор заведения гостями")
        constraints = [
            models.UniqueConstraint(
                fields=["network", "telegram_account"], name="unique_network_guest_choice"
            )
        ]


class BotMessagePoint(TimeStampedModel):
    """Which venue a message of a network's bot was sent for, so a button
    pressed on it later acts for that venue (PQ-047, stage 2)."""

    bot_instance = models.ForeignKey(
        BotInstance, on_delete=models.CASCADE, related_name="+", verbose_name=_lazy("Бот")
    )
    chat_id = models.BigIntegerField(verbose_name=_lazy("Чат"))
    message_id = models.BigIntegerField(verbose_name=_lazy("Сообщение"))
    partner = models.ForeignKey(
        Partner, on_delete=models.CASCADE, related_name="+", verbose_name=_lazy("Заведение")
    )

    class Meta:
        verbose_name = _lazy("сообщение бота сети")
        verbose_name_plural = _lazy("Сообщения бота сети")
        constraints = [
            models.UniqueConstraint(
                fields=["bot_instance", "chat_id", "message_id"],
                name="unique_bot_message_point",
            )
        ]
        indexes = [models.Index(fields=["created_at"])]


class NetworkWallet(TimeStampedModel):
    """A guest's shared bonus balance in a network (PQ-047, stage 3).

    The ledger stays at each venue (``BonusTransaction``); ``balance`` is the
    sum of the person's transactions at every venue of the network. The row
    is locked after the venue's ``GuestProfile`` by every bonus change, so
    two venues cannot spend the same balance at once."""

    network = models.ForeignKey(
        Network, on_delete=models.CASCADE, related_name="wallets", verbose_name=_lazy("Сеть")
    )
    telegram_account = models.ForeignKey(
        "users.TelegramAccount", on_delete=models.CASCADE, related_name="network_wallets",
        verbose_name="Telegram",
    )
    balance = models.DecimalField(
        max_digits=12, decimal_places=2, default=0, verbose_name=_lazy("Общий баланс")
    )

    class Meta:
        verbose_name = _lazy("общий баланс гостя в сети")
        verbose_name_plural = _lazy("Общие балансы гостей в сетях")
        constraints = [
            models.UniqueConstraint(
                fields=["network", "telegram_account"], name="unique_network_wallet"
            )
        ]


class BusinessRequest(TimeStampedModel):
    """A business over the person's own limit, waiting for the platform owner
    (PQ-045, self sign-up in the platform bot; owner 2026-12-12).

    The bot's token is kept encrypted only until the decision; then it moves
    to the new ``BotInstance`` or is dropped."""

    class Status(models.TextChoices):
        PENDING = "pending", _lazy("Ждёт решения")
        APPROVED = "approved", _lazy("Разрешена")
        REJECTED = "rejected", _lazy("Отклонена")

    telegram_account = models.ForeignKey(
        "users.TelegramAccount", on_delete=models.CASCADE, related_name="business_requests",
        verbose_name="Telegram",
    )
    first_name = models.CharField(max_length=255, blank=True, verbose_name=_lazy("Имя"))
    last_name = models.CharField(max_length=255, blank=True, verbose_name=_lazy("Фамилия"))
    # The person's language in Telegram: the decision is told in it.
    language = models.CharField(max_length=8, blank=True, verbose_name=_lazy("Язык"))
    name = models.CharField(max_length=255, verbose_name=_lazy("Название бизнеса"))
    bot_username = models.CharField(max_length=255, verbose_name=_lazy("Бот"))
    token_encrypted = models.TextField(blank=True, verbose_name=_lazy("Токен (зашифрован)"))
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING,
                              verbose_name=_lazy("Статус"))
    partner = models.ForeignKey(
        Partner, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
        verbose_name=_lazy("Заведение"),
    )
    decided_at = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Решено"))

    class Meta:
        verbose_name = _lazy("заявка на бизнес")
        verbose_name_plural = _lazy("Заявки на бизнес")
        ordering = ("-created_at",)
        constraints = [
            # One pending request per bot: a second press does not ask twice.
            models.UniqueConstraint(
                fields=["bot_username"], condition=models.Q(status="pending"),
                name="business_request_one_pending_per_bot",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} (@{self.bot_username})"

    @property
    def token(self) -> str:
        return decrypt_text(self.token_encrypted) if self.token_encrypted else ""

    def set_token(self, raw_token: str) -> None:
        self.token_encrypted = encrypt_text(raw_token) if raw_token else ""
