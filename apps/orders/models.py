import secrets

from django.db import models
from django.db.models import Q

from core.database.models import PartnerBoundModel
from core.i18n import LANGUAGE_NAMES, LANGUAGES, _
from core.i18n import gettext_lazy as _lazy
from core.labels import venue_label, within_one_venue


class Order(PartnerBoundModel):
    """Confirmed guest order tied to a table session and tracked by status."""

    class Status(models.TextChoices):
        # Labels are what guests and staff read («Новый статус: В пути»).
        NEW = "new", _lazy("Новый")
        ACCEPTED = "accepted", _lazy("Принят")
        PREPARING = "preparing", _lazy("Готовится")
        READY = "ready", _lazy("Готов")
        DELIVERING = "delivering", _lazy("В пути")
        COMPLETED = "completed", _lazy("Завершён")
        CANCELED = "canceled", _lazy("Отменён")

    class PaymentMethod(models.TextChoices):
        CASH = "cash", _lazy("Наличные")
        TERMINAL = "terminal", _lazy("Карта (терминал)")
        TRANSFER = "transfer", _lazy("Перевод")
        MIXED = "mixed", _lazy("Смешанная")
        BONUSES = "bonuses", _lazy("Бонусы")
        COD = "cod", _lazy("Наложенный платёж")

    class Channel(models.TextChoices):
        # How the guest receives the order (ECOSYSTEM_DIRECTION.md): a table
        # is one channel among others.
        TABLE = "table", _lazy("За столом")
        PICKUP = "pickup", _lazy("Самовывоз")
        DELIVERY = "delivery", _lazy("Доставка")
        SHIPPING = "shipping", _lazy("Отправка почтой")
        # A sale at the counter (PQ-054): made by the seller, handed over and
        # paid at once (apps/billing/counter_sales.py); never picked by a guest.
        COUNTER = "counter", _lazy("На кассе")

    class Carrier(models.TextChoices):
        # Shipping by post (PQ-034); no carrier API, staff enter the ТТН.
        NOVA_POSHTA = "nova_poshta", _lazy("Нова Пошта")
        UKRPOSHTA = "ukrposhta", _lazy("Укрпошта")
        MEEST = "meest", "Meest"

    class ShippingCost(models.TextChoices):
        # Who pays the postage, chosen by the guest from the owner's options.
        CARRIER = "carrier", _lazy("По тарифу перевозчика, платит получатель")
        FIXED = "fixed", _lazy("В заказе")

    class PaymentTiming(models.TextChoices):
        # Remote orders (PQ-033): the guest pays in advance by transfer, which
        # staff confirm, or on receipt. Empty for table orders (paid by bill).
        PREPAID = "prepaid", _lazy("Переводом заранее")
        ON_RECEIPT = "on_receipt", _lazy("При получении")

    # Channels where the guest is not at a table (ADR-0009): they go through
    # apps/billing/remote_orders.py. How each order is paid is
    # ``payment_timing``, chosen at checkout from the module's options.
    REMOTE_CHANNELS = frozenset({Channel.PICKUP, Channel.DELIVERY, Channel.SHIPPING})
    # Old name, kept for existing imports: these channels are no longer
    # always prepaid.
    PREPAID_CHANNELS = REMOTE_CHANNELS

    public_id = models.CharField(max_length=12, editable=False, verbose_name=_lazy("Номер"))
    guest = models.ForeignKey(
        "users.GuestProfile",
        on_delete=models.PROTECT,
        related_name="orders",
        verbose_name=_lazy("Гость"),
    )
    table = models.ForeignKey(
        "tables.Table",
        on_delete=models.PROTECT,
        related_name="orders",
        null=True,
        blank=True,
        verbose_name=_lazy("Стол"),
    )
    table_session = models.ForeignKey(
        "tables.TableSession",
        on_delete=models.PROTECT,
        related_name="orders",
        null=True,
        blank=True,
        verbose_name=_lazy("Сессия стола"),
    )
    assigned_employee = models.ForeignKey(
        "employees.EmployeeProfile",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_orders",
        verbose_name=_lazy("Ответственный"),
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.NEW,
        verbose_name=_lazy("Статус"),
    )
    channel = models.CharField(
        max_length=16,
        choices=Channel.choices,
        default=Channel.TABLE,
        verbose_name=_lazy("Способ заказа"),
    )
    requested_for = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            _lazy("Самовывоз и доставка: к какому времени; пусто — как можно скорее.")
        ),
        verbose_name=_lazy("Ко времени"),
    )
    # Delivery (PQ-032): where to bring the order, a snapshot taken at checkout.
    delivery_address = models.TextField(blank=True, verbose_name=_lazy("Адрес доставки"))
    delivery_latitude = models.DecimalField(
        max_digits=9, decimal_places=6, null=True, blank=True, verbose_name=_lazy("Широта")
    )
    delivery_longitude = models.DecimalField(
        max_digits=9, decimal_places=6, null=True, blank=True, verbose_name=_lazy("Долгота")
    )
    # Shipping by post (PQ-034): a snapshot taken at checkout, then the ТТН.
    shipping_carrier = models.CharField(
        max_length=16, choices=Carrier.choices, blank=True, verbose_name=_lazy("Служба")
    )
    shipping_destination = models.TextField(blank=True, verbose_name=_lazy("Куда отправить"))
    shipping_cost = models.CharField(
        max_length=16, choices=ShippingCost.choices, blank=True, verbose_name=_lazy("Пересылка")
    )
    tracking_number = models.CharField(max_length=40, blank=True, verbose_name=_lazy("ТТН"))
    payment_timing = models.CharField(
        max_length=16,
        choices=PaymentTiming.choices,
        blank=True,
        default="",
        verbose_name=_lazy("Когда оплата"),
    )
    payment_method = models.CharField(
        max_length=16,
        choices=PaymentMethod.choices,
        default=PaymentMethod.CASH,
        verbose_name=_lazy("Способ оплаты"),
    )
    comment = models.TextField(blank=True, verbose_name=_lazy("Комментарий"))
    subtotal_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_lazy("Сумма позиций"),
    )
    bonus_spent = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_lazy("Оплачено бонусами"),
    )
    discount_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_lazy("Скидка"),
    )
    total_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_lazy("Итого"),
    )
    # A staff order from the tablet (PQ-052, step 2): the screen's key, so a
    # retry after a slow answer does not make a second order.
    request_key = models.CharField(max_length=64, blank=True, default="",
                                   verbose_name=_lazy("Ключ отправки"))
    accepted_at = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Принят"))
    received_at = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Получен"))
    paid_at = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Оплачен"))

    class Meta:
        verbose_name = _lazy("заказ")
        verbose_name_plural = _lazy("Заказы")
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["partner", "public_id"],
                name="unique_order_public_id_per_partner",
            ),
            models.UniqueConstraint(
                fields=["partner", "request_key"],
                condition=~Q(request_key=""),
                name="unique_order_request_key_per_partner",
            ),
        ]
        indexes = [
            # Staff screens list open orders by partner; without this index
            # PostgreSQL walked the partner's whole history (AA-045). The
            # condition mirrors the open-order filters so it can be used.
            models.Index(
                fields=["partner", "created_at"],
                name="order_open_partner_idx",
                condition=~Q(status="canceled") & ~Q(status="completed", paid_at__isnull=False),
            ),
        ]

    def __str__(self) -> str:
        if within_one_venue():
            return _("Заказ #{public_id}", public_id=self.public_id)
        return f"{self.partner.name} / order {self.public_id}"

    def save(self, *args, **kwargs):
        if not self.public_id:
            self.public_id = self._new_public_id()
        return super().save(*args, **kwargs)

    def _new_public_id(self) -> str:
        """8 random hex characters, drawn again if the partner already has them.

        A repeat would abort the save on ``unique_order_public_id_per_partner``
        (load test 2026-10-25, AA-042).
        """

        while True:
            candidate = secrets.token_hex(4)
            if not self.partner_id:
                return candidate
            if not type(self).objects.filter(
                partner_id=self.partner_id, public_id=candidate
            ).exists():
                return candidate


class OrderStatusHistory(PartnerBoundModel):
    """Audit trail entry that records who changed an order status and when."""

    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name="status_history",
        verbose_name=_lazy("Заказ"),
    )
    from_status = models.CharField(max_length=16, blank=True, verbose_name=_lazy("Из статуса"))
    to_status = models.CharField(
        max_length=16,
        choices=Order.Status.choices,
        verbose_name=_lazy("В статус"),
    )
    changed_by = models.ForeignKey(
        "users.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="changed_order_statuses",
        verbose_name=_lazy("Кто изменил"),
    )
    note = models.CharField(max_length=255, blank=True, verbose_name=_lazy("Примечание"))

    class Meta:
        verbose_name = _lazy("смена статуса")
        verbose_name_plural = _lazy("История статусов")
        ordering = ["created_at"]

    def __str__(self) -> str:
        return f"{self.order.public_id}: {self.from_status or '-'} -> {self.to_status}"


class Cart(PartnerBoundModel):
    """Draft basket for a guest before checkout into a final order."""

    class Status(models.TextChoices):
        ACTIVE = "active", _lazy("Активна")
        CHECKED_OUT = "checked_out", _lazy("Оформлена")
        ABANDONED = "abandoned", _lazy("Брошена")

    guest = models.ForeignKey(
        "users.GuestProfile",
        on_delete=models.CASCADE,
        related_name="carts",
        verbose_name=_lazy("Гость"),
    )
    table_session = models.ForeignKey(
        "tables.TableSession",
        on_delete=models.CASCADE,
        related_name="carts",
        null=True,
        blank=True,
        verbose_name=_lazy("Сессия стола"),
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.ACTIVE,
        verbose_name=_lazy("Статус"),
    )
    # The flow the guest chose: at the table or pickup. Checkout follows it.
    channel = models.CharField(
        max_length=16,
        choices=Order.Channel.choices,
        default=Order.Channel.TABLE,
        verbose_name=_lazy("Способ заказа"),
    )
    comment = models.TextField(blank=True, verbose_name=_lazy("Комментарий"))
    subtotal_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_lazy("Сумма позиций"),
    )
    total_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_lazy("Итого"),
    )
    checked_out_at = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Оформлена"))

    class Meta:
        verbose_name = _lazy("корзина")
        verbose_name_plural = _lazy("Корзины")
        ordering = ["-updated_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["partner", "guest"],
                condition=Q(status="active"),
                name="unique_active_cart_per_partner_guest",
            )
        ]

    def __str__(self) -> str:
        return venue_label(self, f"cart / {self.guest_id} / {self.status}")


class OrderItem(PartnerBoundModel):
    """A line of a confirmed order: a menu item snapshot, or a service charge.

    Service lines (the delivery fee, PQ-032) have no menu item; they are
    ordinary order lines for totals, bills, bonuses and reports.
    """

    class Kind(models.TextChoices):
        ITEM = "item", _lazy("Позиция меню")
        DELIVERY_FEE = "delivery_fee", _lazy("Доставка")

    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name="items",
        verbose_name=_lazy("Заказ"),
    )
    kind = models.CharField(
        max_length=16,
        choices=Kind.choices,
        default=Kind.ITEM,
        verbose_name=_lazy("Вид строки"),
    )
    menu_item = models.ForeignKey(
        "menu.MenuItem",
        on_delete=models.PROTECT,
        related_name="order_items",
        null=True,
        blank=True,
        verbose_name=_lazy("Позиция меню"),
    )
    item_name = models.CharField(max_length=255, verbose_name=_lazy("Позиция"))
    unit_price = models.DecimalField(max_digits=10, decimal_places=2, verbose_name=_lazy("Цена"))
    quantity = models.PositiveIntegerField(default=1, verbose_name=_lazy("Количество"))
    comment = models.CharField(max_length=255, blank=True, verbose_name=_lazy("Комментарий"))
    # What was chosen (catalog step 2): the name and price above already
    # include it; these keep it for reports and the stock of a variant.
    variant = models.ForeignKey(
        "menu.MenuItemVariant", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="order_items", verbose_name=_lazy("Вариант"),
    )
    modifiers = models.JSONField(default=list, blank=True, verbose_name=_lazy("Добавки"))
    # The register's client discount on the whole line (Poster, PQ-061, owner
    # 2026-12-08): the order's ``discount_amount`` is their sum; paid in
    # advance, the line goes to the register at its price less this.
    discount_amount = models.DecimalField(
        max_digits=10, decimal_places=2, default=0, verbose_name=_lazy("Скидка строки"),
    )

    class Meta:
        verbose_name = _lazy("строка заказа")
        verbose_name_plural = _lazy("Строки заказов")
        ordering = ["created_at"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(kind="item", menu_item__isnull=False)
                    | models.Q(kind="delivery_fee", menu_item__isnull=True)
                ),
                name="order_item_menu_item_matches_kind",
            )
        ]

    def __str__(self) -> str:
        return f"{self.item_name} x{self.quantity}"


class CartItem(PartnerBoundModel):
    """Draft basket line for a menu item before the order is created."""

    cart = models.ForeignKey(
        Cart,
        on_delete=models.CASCADE,
        related_name="items",
        verbose_name=_lazy("Корзина"),
    )
    menu_item = models.ForeignKey(
        "menu.MenuItem",
        on_delete=models.PROTECT,
        related_name="cart_items",
        verbose_name=_lazy("Позиция меню"),
    )
    item_name = models.CharField(max_length=255, verbose_name=_lazy("Позиция"))
    unit_price = models.DecimalField(max_digits=10, decimal_places=2, verbose_name=_lazy("Цена"))
    quantity = models.PositiveIntegerField(default=1, verbose_name=_lazy("Количество"))
    comment = models.CharField(max_length=255, blank=True, verbose_name=_lazy("Комментарий"))
    # What was chosen (catalog step 2, apps/menu/options.py): the same item
    # with another variant or add-ons is another line.
    variant = models.ForeignKey(
        "menu.MenuItemVariant", on_delete=models.CASCADE, null=True, blank=True,
        related_name="cart_items", verbose_name=_lazy("Вариант"),
    )
    modifiers = models.JSONField(default=list, blank=True, verbose_name=_lazy("Добавки"))
    choice_key = models.CharField(
        max_length=32, blank=True, default="", verbose_name=_lazy("Ключ выбора"),
    )

    class Meta:
        verbose_name = _lazy("строка корзины")
        verbose_name_plural = _lazy("Строки корзин")
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["cart", "menu_item", "choice_key"],
                name="unique_choice_per_cart",
            )
        ]

    def __str__(self) -> str:
        return f"{self.item_name} x{self.quantity}"


class KitchenScreen(PartnerBoundModel):
    """A shared tablet at the bar or in the kitchen (PQ-048, stage 3).

    It opens by a link from Admin without Telegram; the link works like a
    password, so only its hash is kept (``apps/orders/kitchen.py``)."""

    class Shows(models.TextChoices):
        ALL = "all", _lazy("Всё")
        BAR = "bar", _lazy("Только бар")
        KITCHEN = "kitchen", _lazy("Только кухня")

    name = models.CharField(
        max_length=80,
        verbose_name=_lazy("Название"),
        help_text=_lazy("Например: «Бар» или «Кухня»."),
    )
    shows = models.CharField(
        max_length=16,
        choices=Shows.choices,
        default=Shows.ALL,
        verbose_name=_lazy("Что показывает"),
        help_text=_lazy(
            "«Всё» — один экран на всё. Бар и кухня — по отметке «Где готовят» у "
            "категорий меню; заказ готов, когда свою часть отметили все.",
        ),
    )
    language = models.CharField(
        max_length=8,
        choices=[(code, LANGUAGE_NAMES[code]) for code in LANGUAGES],
        default="uk",  # the platform's language (PQ-040)
        verbose_name=_lazy("Язык экрана"),
    )
    is_active = models.BooleanField(default=True, verbose_name=_lazy("Работает"))
    token_hash = models.CharField(
        max_length=64, blank=True, editable=False, db_index=True,
        verbose_name=_lazy("Отпечаток ссылки"),
    )
    link_issued_at = models.DateTimeField(
        null=True, blank=True, editable=False, verbose_name=_lazy("Ссылка выдана")
    )
    last_seen_at = models.DateTimeField(
        null=True, blank=True, editable=False, verbose_name=_lazy("Последний раз на связи")
    )

    class Meta:
        verbose_name = _lazy("экран кухни и бара")
        verbose_name_plural = _lazy("Экраны кухни и бара")
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class OrderStationReady(PartnerBoundModel):
    """One screen's part of an order is done; the order is «Готов» when every
    part is (``apps/orders/kitchen.py:mark_ready``)."""

    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name="station_marks",
        verbose_name=_lazy("Заказ"),
    )
    station = models.CharField(
        max_length=16, choices=KitchenScreen.Shows.choices, verbose_name=_lazy("Где готовили")
    )
    screen = models.ForeignKey(
        KitchenScreen,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_lazy("Экран"),
    )

    class Meta:
        verbose_name = _lazy("готовность части заказа")
        verbose_name_plural = _lazy("Готовность частей заказов")
        constraints = [
            models.UniqueConstraint(
                fields=["order", "station"], name="unique_order_station_ready"
            )
        ]
