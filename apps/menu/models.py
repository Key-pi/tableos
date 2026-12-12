import secrets
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator, MinValueValidator
from django.db import models
from django.db.models import Q

from core.database.models import PartnerBoundModel
from core.i18n import _
from core.i18n import gettext_lazy as _lazy
from core.labels import venue_label

MENU_PHOTO_EXTENSIONS = ("jpg", "jpeg", "png", "webp")


def menu_photo_path(item: "MenuItem", filename: str) -> str:
    # A new name on every upload: the old link may stay in a guest's cache.
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else "jpg"
    return f"menu/{item.partner_id.hex}/{secrets.token_hex(8)}.{extension}"


def validate_menu_photo_size(photo) -> None:
    limit = settings.MENU_PHOTO_MAX_BYTES
    if photo.size > limit:
        raise ValidationError(
            _("Фото больше {size} МБ — уменьшите его.", size=limit // (1024 * 1024) or 1)
        )


def store_compressed_photo(instance, model, field: str = "image") -> str:
    """Before ``save``: a new upload is kept as a small WebP only
    (apps/menu/photos.py). Returns the name of a photo it replaces or that
    was cleared, to delete once the new one is saved."""

    photo = getattr(instance, field)
    previous = ""
    if instance.pk:
        previous = model.objects.filter(pk=instance.pk).values_list(field, flat=True).first() or ""
    if photo and not getattr(photo, "_committed", True):
        from apps.menu.photos import compress_menu_photo

        photo.save("photo.webp", compress_menu_photo(photo.file), save=False)
        return previous
    if not photo:
        return previous
    return ""


def delete_replaced_photo(instance, replaced: str, field: str = "image") -> None:
    photo = getattr(instance, field)
    if replaced and replaced != photo.name:
        # The old photo goes once the new one is saved.
        from django.db import transaction

        storage = photo.storage
        transaction.on_commit(lambda: storage.delete(replaced))


class TranslatableMixin:
    """Texts for guests in other languages (catalog step 4,
    ``apps/menu/translations.py``); the model's fields are the original, in
    the venue's main language."""

    def clean(self):
        super().clean()
        from apps.menu.translations import clean_translations

        clean_translations(self)


def translations_field():
    return models.JSONField(
        default=dict, blank=True, verbose_name=_lazy("Переводы"),
        help_text=_lazy("Тексты для гостей на других языках; заполняются в Admin."),
    )


class MenuCategory(TranslatableMixin, PartnerBoundModel):
    """Logical menu section used to group items inside a partner catalog.

    Two levels at most (owner, 2026-11-07): a category may sit inside a top
    category, never deeper. A schedule (from–until, on weekdays) shows the
    category all day but sells it only in its time (``apps/menu/catalog.py``).
    """

    class Station(models.TextChoices):
        # Where the category is made, for the kitchen/bar screens (PQ-048).
        ANY = "", _lazy("Не указано (на всех экранах)")
        BAR = "bar", _lazy("Бар")
        KITCHEN = "kitchen", _lazy("Кухня")

    name = models.CharField(max_length=255, verbose_name=_lazy("Название"))
    sort_order = models.PositiveIntegerField(default=100, verbose_name=_lazy("Порядок"))
    is_active = models.BooleanField(default=True, verbose_name=_lazy("Показывать"))
    station = models.CharField(
        max_length=16,
        choices=Station.choices,
        blank=True,
        default=Station.ANY,
        verbose_name=_lazy("Где готовят"),
        help_text=_lazy(
            "Для экранов кухни и бара: позиции категории видит экран этого места. "
            "Не указано — все экраны.",
        ),
    )

    parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="children",
        verbose_name=_lazy("Внутри категории"),
        help_text=_lazy("Подкатегория: например, «Футболки» внутри «Одежды». Два уровня."),
    )
    description = models.TextField(blank=True, verbose_name=_lazy("Описание"))
    available_from = models.TimeField(
        null=True, blank=True, verbose_name=_lazy("Продаётся с"),
        help_text=_lazy("Например, завтраки с 08:00 до 12:00. Пусто — весь день."),
    )
    available_until = models.TimeField(null=True, blank=True, verbose_name=_lazy("Продаётся до"))
    available_weekdays = models.JSONField(
        default=list, blank=True, verbose_name=_lazy("Дни продажи"),
        help_text=_lazy("Пусто — каждый день."),
    )
    translations = translations_field()

    class Meta:
        verbose_name = _lazy("категория меню")
        verbose_name_plural = _lazy("Категории меню")
        ordering = ["sort_order", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["partner", "name"],
                name="unique_menu_category_name_per_partner",
            )
        ]

    def __str__(self) -> str:
        return venue_label(self, f"{self.full_name}")

    @property
    def full_name(self) -> str:
        return f"{self.parent.name} › {self.name}" if self.parent_id else self.name

    @property
    def effective_station(self) -> str:
        """Where the category is made; a subcategory without its own place
        takes its parent's."""

        if self.station or not self.parent_id:
            return self.station
        return self.parent.station

    def clean(self):
        super().clean()
        if self.parent_id:
            parent = self.parent
            if parent.pk == self.pk:
                raise ValidationError({"parent": _("Категория не может быть внутри себя.")})
            if parent.partner_id != self.partner_id:
                raise ValidationError({"parent": _("Это категория другого заведения.")})
            if parent.parent_id:
                raise ValidationError(
                    {"parent": _("Подкатегории — только два уровня: выберите верхнюю категорию.")}
                )
            if self.pk and MenuCategory.objects.filter(parent_id=self.pk).exists():
                raise ValidationError(
                    {"parent": _("У этой категории есть свои подкатегории — её нельзя вложить.")}
                )
        if (self.available_from is None) != (self.available_until is None):
            raise ValidationError(
                {"available_until": _("Укажите и «с», и «до» — или оставьте оба пустыми.")}
            )
        if self.available_from is not None and self.available_from == self.available_until:
            raise ValidationError({"available_until": _("«С» и «до» не могут совпадать.")})
        days = self.available_weekdays or []
        if not isinstance(days, list) or any(day not in range(7) for day in days):
            raise ValidationError({"available_weekdays": _("Дни недели — числа от 0 до 6.")})


class MenuBadge(TranslatableMixin, PartnerBoundModel):
    """An owner's own label for items, next to the ready ones
    (``apps/menu/catalog.py:BUILTIN_BADGES``)."""

    name = models.CharField(max_length=40, verbose_name=_lazy("Название"))
    emoji = models.CharField(max_length=8, blank=True, verbose_name=_lazy("Значок"))
    sort_order = models.PositiveIntegerField(default=100, verbose_name=_lazy("Порядок"))
    translations = translations_field()

    class Meta:
        verbose_name = _lazy("метка позиций")
        verbose_name_plural = _lazy("Метки позиций")
        ordering = ["sort_order", "name"]
        constraints = [
            models.UniqueConstraint(fields=["partner", "name"], name="unique_menu_badge_name")
        ]

    def __str__(self) -> str:
        return f"{self.emoji} {self.name}".strip()


class MenuItem(TranslatableMixin, PartnerBoundModel):
    """Sellable menu position shown to guests and reused in carts and orders."""

    class ItemType(models.TextChoices):
        INTERNAL = "internal", _lazy("Своя позиция")
        PARTNER = "partner", _lazy("Позиция партнёра")

    category = models.ForeignKey(
        MenuCategory,
        on_delete=models.CASCADE,
        related_name="items",
        verbose_name=_lazy("Категория"),
    )
    public_id = models.CharField(max_length=12, editable=False, verbose_name=_lazy("Код позиции"))
    name = models.CharField(max_length=255, verbose_name=_lazy("Название"))
    description = models.TextField(blank=True, verbose_name=_lazy("Описание"))
    translations = translations_field()
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
        verbose_name=_lazy("Цена"),
    )
    image = models.ImageField(
        upload_to=menu_photo_path,
        blank=True,
        validators=[
            FileExtensionValidator(MENU_PHOTO_EXTENSIONS),
            validate_menu_photo_size,
        ],
        verbose_name=_lazy("Фото"),
        help_text=_lazy(
            "JPG, PNG или WebP до 5 МБ; сохраняется уменьшенным (WebP, до 1200 px). "
            "Без фото берётся ссылка ниже.",
        ),
    )
    image_url = models.URLField(blank=True, verbose_name=_lazy("Ссылка на фото"))
    item_type = models.CharField(
        max_length=16,
        choices=ItemType.choices,
        default=ItemType.INTERNAL,
        verbose_name=_lazy("Тип"),
    )
    is_available = models.BooleanField(default=True, verbose_name=_lazy("В наличии"))
    # Ordering channels the item is sold in (ECOSYSTEM_DIRECTION.md): a hookah
    # may be table-only, a bottled drink pickup-only.
    available_at_table = models.BooleanField(default=True, verbose_name=_lazy("За столом"))
    available_for_pickup = models.BooleanField(default=True, verbose_name=_lazy("Самовывоз"))
    available_for_delivery = models.BooleanField(default=True, verbose_name=_lazy("Доставка"))
    available_for_shipping = models.BooleanField(default=True, verbose_name=_lazy(
        "Отправка почтой",
    ))
    sort_order = models.PositiveIntegerField(default=100, verbose_name=_lazy("Порядок"))

    # The showcase (module_showcase_enabled, owner 2026-11-07): shown to
    # guests only while the module is on.
    class PortionUnit(models.TextChoices):
        GRAM = "g", _lazy("г")
        KILOGRAM = "kg", _lazy("кг")
        MILLILITRE = "ml", _lazy("мл")
        LITRE = "l", _lazy("л")
        PIECE = "pcs", _lazy("шт")
        CENTIMETRE = "cm", _lazy("см")
        MINUTE = "min", _lazy("мин")

    portion = models.DecimalField(
        max_digits=10, decimal_places=3, null=True, blank=True,
        validators=[MinValueValidator(Decimal("0.001"))],
        verbose_name=_lazy("Порция"),
        help_text=_lazy("Объём, вес или размер: 300 мл, 250 г, 60 мин."),
    )
    portion_unit = models.CharField(
        max_length=8, choices=PortionUnit.choices, blank=True, verbose_name=_lazy("Единица"),
    )
    old_price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True,
        verbose_name=_lazy("Старая цена"),
        help_text=_lazy("Показывается зачёркнутой рядом с ценой; должна быть выше цены."),
    )
    badges = models.JSONField(default=list, blank=True, verbose_name=_lazy("Метки"))
    custom_badges = models.ManyToManyField(
        MenuBadge, blank=True, related_name="items", verbose_name=_lazy("Свои метки"),
    )
    sku = models.CharField(max_length=64, blank=True, verbose_name=_lazy("Артикул"))
    barcode = models.CharField(max_length=64, blank=True, verbose_name=_lazy("Штрихкод"))
    # Stock (catalog step 3, module «Остатки»): counted only with the tick;
    # an item with variants counts each variant. What is left is the item's
    # stock item (warehouse step 1, PQ-064), linked by ``apps/menu/stock.py``.
    track_stock = models.BooleanField(
        default=False, verbose_name=_lazy("Учитывать остаток"),
        help_text=_lazy("Заказ списывает при оформлении, отмена возвращает. У позиции с "
                        "вариантами остаток — у каждого варианта."),
    )
    stock_item = models.ForeignKey(
        "StockItem", on_delete=models.RESTRICT, null=True, blank=True, editable=False,
        related_name="menu_items", verbose_name=_lazy("Товар склада"),
    )

    CHANNEL_FIELDS = {
        "table": "available_at_table",
        "pickup": "available_for_pickup",
        "delivery": "available_for_delivery",
        "shipping": "available_for_shipping",
    }

    class Meta:
        verbose_name = _lazy("позиция меню")
        verbose_name_plural = _lazy("Позиции меню")
        ordering = ["category__sort_order", "sort_order", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["partner", "public_id"],
                name="unique_menu_item_public_id_per_partner",
            ),
            models.CheckConstraint(
                condition=Q(price__gt=0),
                name="menu_item_price_positive",
            ),
            models.UniqueConstraint(
                fields=["partner", "sku"], condition=~Q(sku=""), name="unique_menu_item_sku",
                violation_error_message=_lazy("Такой артикул уже есть у другой позиции."),
            ),
            models.UniqueConstraint(
                fields=["partner", "barcode"], condition=~Q(barcode=""),
                name="unique_menu_item_barcode",
                violation_error_message=_lazy("Такой штрихкод уже есть у другой позиции."),
            ),
        ]

    def __str__(self) -> str:
        return venue_label(self, f"{self.name}")

    @property
    def photo_url(self) -> str:
        """The uploaded photo, else the link (PQ-048)."""

        if self.image:
            return self.image.url
        return self.image_url

    def is_sold_in(self, channel: str) -> bool:
        return bool(getattr(self, self.CHANNEL_FIELDS[channel]))

    def clean(self):
        super().clean()
        if self.old_price is not None and self.price is not None and self.old_price <= self.price:
            raise ValidationError({"old_price": _("Старая цена должна быть выше цены.")})
        if (self.portion is None) != (not self.portion_unit):
            raise ValidationError(
                {"portion_unit": _("Укажите и порцию, и единицу — или оставьте оба пустыми.")}
            )
        from apps.menu.catalog import BUILTIN_BADGES

        badges = self.badges or []
        if not isinstance(badges, list) or any(code not in BUILTIN_BADGES for code in badges):
            raise ValidationError({"badges": _("Неизвестная метка.")})

    def save(self, *args, **kwargs):
        if not self.public_id:
            self.public_id = secrets.token_hex(4)
        replaced = store_compressed_photo(self, MenuItem)
        result = super().save(*args, **kwargs)
        delete_replaced_photo(self, replaced)
        return result


class MenuItemPhoto(PartnerBoundModel):
    """More photos of an item (showcase): the gallery after the main one."""

    item = models.ForeignKey(
        MenuItem, on_delete=models.CASCADE, related_name="photos", verbose_name=_lazy("Позиция"),
    )
    image = models.ImageField(
        upload_to=menu_photo_path,
        validators=[FileExtensionValidator(MENU_PHOTO_EXTENSIONS), validate_menu_photo_size],
        verbose_name=_lazy("Фото"),
        help_text=_lazy("JPG, PNG или WebP до 5 МБ; сохраняется уменьшенным."),
    )
    sort_order = models.PositiveIntegerField(default=100, verbose_name=_lazy("Порядок"))

    class Meta:
        verbose_name = _lazy("фото позиции")
        verbose_name_plural = _lazy("Ещё фото")
        ordering = ["sort_order", "created_at"]

    def __str__(self) -> str:
        return self.image.name

    def save(self, *args, **kwargs):
        if self.item_id and not self.partner_id:
            self.partner_id = self.item.partner_id
        replaced = store_compressed_photo(self, MenuItemPhoto)
        result = super().save(*args, **kwargs)
        delete_replaced_photo(self, replaced)
        return result


class MenuItemAttribute(TranslatableMixin, PartnerBoundModel):
    """A characteristic of an item (showcase): brand, material, composition,
    allergens, calories — name and value as the owner writes them."""

    item = models.ForeignKey(
        MenuItem, on_delete=models.CASCADE, related_name="attributes",
        verbose_name=_lazy("Позиция"),
    )
    name = models.CharField(max_length=80, verbose_name=_lazy("Характеристика"))
    value = models.CharField(max_length=255, verbose_name=_lazy("Значение"))
    translations = translations_field()
    sort_order = models.PositiveIntegerField(default=100, verbose_name=_lazy("Порядок"))

    class Meta:
        verbose_name = _lazy("характеристика")
        verbose_name_plural = _lazy("Характеристики")
        ordering = ["sort_order", "name"]

    def __str__(self) -> str:
        return f"{self.name}: {self.value}"

    def save(self, *args, **kwargs):
        if self.item_id and not self.partner_id:
            self.partner_id = self.item.partner_id
        return super().save(*args, **kwargs)


# --- variants and add-ons (catalog step 2, module_options_enabled) ---------------


class MenuItemVariant(TranslatableMixin, PartnerBoundModel):
    """A variant of an item with its own price: a size, colour or pack
    («250 мл», «M, червона», «500 г»). One list per item (owner, 2026-11-07);
    while the item has variants on sale the guest picks one."""

    item = models.ForeignKey(
        MenuItem, on_delete=models.CASCADE, related_name="variants",
        verbose_name=_lazy("Позиция"),
    )
    name = models.CharField(
        max_length=80, verbose_name=_lazy("Вариант"),
        help_text=_lazy("Как увидит гость: 250 мл, M, червона, 500 г."),
    )
    price = models.DecimalField(
        max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))],
        verbose_name=_lazy("Цена"),
    )
    is_available = models.BooleanField(default=True, verbose_name=_lazy("В наличии"))
    sort_order = models.PositiveIntegerField(default=100, verbose_name=_lazy("Порядок"))
    translations = translations_field()
    # What is left of it while the item counts stock (warehouse step 1, PQ-064).
    stock_item = models.ForeignKey(
        "StockItem", on_delete=models.RESTRICT, null=True, blank=True, editable=False,
        related_name="menu_variants", verbose_name=_lazy("Товар склада"),
    )

    class Meta:
        verbose_name = _lazy("вариант позиции")
        verbose_name_plural = _lazy("Варианты")
        ordering = ["sort_order", "price", "name"]
        constraints = [
            models.CheckConstraint(
                condition=Q(price__gt=0), name="menu_item_variant_price_positive"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.item.name}, {self.name}"

    def save(self, *args, **kwargs):
        if self.item_id and not self.partner_id:
            self.partner_id = self.item.partner_id
        return super().save(*args, **kwargs)


class ModifierGroup(TranslatableMixin, PartnerBoundModel):
    """A group of add-ons set once and attached to items or whole categories
    (owner, 2026-11-07): «Сиропы» (up to 3), «Молоко» (one, required),
    «Без…». A category's group also covers its subcategories."""

    name = models.CharField(
        max_length=80, verbose_name=_lazy("Название"),
        help_text=_lazy("Как увидит гость: Сироп, Молоко, Соус, Убрать."),
    )
    min_choices = models.PositiveSmallIntegerField(
        default=0, verbose_name=_lazy("Выбрать не меньше"),
        help_text=_lazy("0 — по желанию; 1 и больше — без выбора не добавить."),
    )
    max_choices = models.PositiveSmallIntegerField(
        default=1, verbose_name=_lazy("Выбрать не больше"),
        help_text=_lazy("1 — один из списка; 0 — сколько угодно."),
    )
    is_active = models.BooleanField(default=True, verbose_name=_lazy("Показывать"))
    translations = translations_field()
    sort_order = models.PositiveIntegerField(default=100, verbose_name=_lazy("Порядок"))
    items = models.ManyToManyField(
        MenuItem, blank=True, related_name="modifier_groups", verbose_name=_lazy("Позиции"),
    )
    categories = models.ManyToManyField(
        MenuCategory, blank=True, related_name="modifier_groups",
        verbose_name=_lazy("Категории"),
        help_text=_lazy("Группа для всех позиций категории и её подкатегорий."),
    )

    class Meta:
        verbose_name = _lazy("группа добавок")
        verbose_name_plural = _lazy("Группы добавок")
        ordering = ["sort_order", "name"]

    def __str__(self) -> str:
        return self.name

    def clean(self):
        super().clean()
        if self.max_choices and self.min_choices > self.max_choices:
            raise ValidationError(
                {"min_choices": _("«Не меньше» не может быть больше, чем «не больше».")}
            )


class Modifier(TranslatableMixin, PartnerBoundModel):
    """One add-on of a group: «Карамельний сироп» +15 грн, «Без цибулі» 0 грн."""

    group = models.ForeignKey(
        ModifierGroup, on_delete=models.CASCADE, related_name="modifiers",
        verbose_name=_lazy("Группа"),
    )
    name = models.CharField(max_length=80, verbose_name=_lazy("Добавка"))
    translations = translations_field()
    price = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        verbose_name=_lazy("Доплата"), help_text=_lazy("0 — бесплатно."),
    )
    is_available = models.BooleanField(default=True, verbose_name=_lazy("В наличии"))
    sort_order = models.PositiveIntegerField(default=100, verbose_name=_lazy("Порядок"))

    class Meta:
        verbose_name = _lazy("добавка")
        verbose_name_plural = _lazy("Добавки")
        ordering = ["sort_order", "name"]
        constraints = [
            models.CheckConstraint(
                condition=Q(price__gte=0), name="modifier_price_not_negative"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.group.name}: {self.name}"

    def save(self, *args, **kwargs):
        if self.group_id and not self.partner_id:
            self.partner_id = self.group.partner_id
        return super().save(*args, **kwargs)


class StockItem(PartnerBoundModel):
    """A thing kept in stock (warehouse step 1, PQ-064): goods sold as they
    are or, later, ingredients of tech cards. A counted item or variant
    sells its own one, in pieces; ``apps/menu/stock.py`` owns every change
    of what is left. A stock item has a menu row only through that link —
    one item or variant each (the service creates it)."""

    class Unit(models.TextChoices):
        PIECE = "pcs", _lazy("шт")
        GRAM = "g", _lazy("г")
        KILOGRAM = "kg", _lazy("кг")
        MILLILITRE = "ml", _lazy("мл")
        LITRE = "l", _lazy("л")

    name = models.CharField(max_length=255, verbose_name=_lazy("Название"))
    unit = models.CharField(
        max_length=8, choices=Unit.choices, default=Unit.PIECE, verbose_name=_lazy("Единица"),
    )
    quantity = models.DecimalField(
        max_digits=14, decimal_places=3, default=0, editable=False,
        verbose_name=_lazy("Остаток"),
        help_text=_lazy("Меньше нуля — продано на кассе больше, чем по учёту: поправьте."),
    )
    # Warehouse step 2 (owner 2026-12-10): each stock item has its own.
    low_level = models.DecimalField(
        max_digits=14, decimal_places=3, default=5, validators=[MinValueValidator(Decimal(0))],
        verbose_name=_lazy("«Осталось мало» — не больше"),
        help_text=_lazy("Гость видит «Осталось мало», когда остаток не больше этого числа."),
    )
    # Made for a menu row: its name follows the row's (``ensure_stock_items``).
    menu_named = models.BooleanField(
        default=False, editable=False, verbose_name=_lazy("Имя — как у позиции меню"),
    )
    # Tech cards without «Склад» (step 3, owner 2026-12-10): the owner's price.
    price = models.DecimalField(
        max_digits=14, decimal_places=4, null=True, blank=True,
        validators=[MinValueValidator(Decimal(0))],
        verbose_name=_lazy("Цена за единицу"),
        help_text=_lazy("Для себестоимости в техкартах, пока модуль «Склад» выключен; со "
                        "«Складом» — средняя цена приходов."),
    )
    # The average purchase price of what is left (a receipt recounts it).
    cost = models.DecimalField(
        max_digits=14, decimal_places=4, default=0, editable=False,
        verbose_name=_lazy("Себестоимость единицы"),
        help_text=_lazy("Средняя цена закупки того, что осталось; считает приход."),
    )

    class Meta:
        verbose_name = _lazy("товар склада")
        verbose_name_plural = _lazy("Товары и ингредиенты")
        ordering = ["name"]

    def __str__(self) -> str:
        return venue_label(self, f"{self.name}, {self.get_unit_display()}")


class StockMovement(PartnerBoundModel):
    """One change of a stock item (catalog step 3, warehouse step 1): who or
    what changed it and what is left. The source is named by its type and id
    (an order, a quick sale, a refund), as in the bonus journal, so the menu
    does not depend on orders and billing. ``item`` and ``variant`` — the
    menu row that sold or got back the goods, kept for the history."""

    class Reason(models.TextChoices):
        ORDER = "order", _lazy("Заказ")
        CANCEL = "cancel", _lazy("Отмена заказа")
        QUICK_SALE = "quick_sale", _lazy("Быстрая продажа")
        REFUND = "refund", _lazy("Возврат на склад")
        COUNT = "count", _lazy("Пересчёт в Admin")
        RECEIPT = "receipt", _lazy("Приход")
        WRITE_OFF = "write_off", _lazy("Списание")
        INVENTORY = "inventory", _lazy("Инвентаризация")
        PRODUCTION = "production", _lazy("Приготовление")

    stock_item = models.ForeignKey(
        StockItem, on_delete=models.RESTRICT, related_name="movements",
        verbose_name=_lazy("Товар склада"),
    )
    item = models.ForeignKey(
        MenuItem, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="stock_movements", verbose_name=_lazy("Позиция"),
    )
    variant = models.ForeignKey(
        MenuItemVariant, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="stock_movements", verbose_name=_lazy("Вариант"),
    )
    delta = models.DecimalField(max_digits=14, decimal_places=3, verbose_name=_lazy("Изменение"))
    balance_after = models.DecimalField(
        max_digits=14, decimal_places=3, verbose_name=_lazy("Остаток после"),
    )
    reason = models.CharField(max_length=16, choices=Reason.choices, verbose_name=_lazy("Причина"))
    # Warehouse step 6 (owner 2026-12-10): the cost of the moment stays with
    # the movement, so a report of the past does not follow later prices.
    unit_cost = models.DecimalField(
        max_digits=14, decimal_places=4, null=True, blank=True, editable=False,
        verbose_name=_lazy("Себестоимость единицы"),
        help_text=_lazy("У прихода — цена закупки; у остального — средняя на тот момент. "
                        "Пусто — движение до отчётов склада."),
    )
    cost_after = models.DecimalField(
        max_digits=14, decimal_places=4, null=True, blank=True, editable=False,
        verbose_name=_lazy("Себестоимость после"),
    )
    source_type = models.CharField(max_length=32, blank=True, verbose_name=_lazy("Источник"))
    source_id = models.CharField(max_length=64, blank=True, verbose_name=_lazy("Номер источника"))
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+", verbose_name=_lazy("Кто"),
    )

    class Meta:
        verbose_name = _lazy("движение остатка")
        verbose_name_plural = _lazy("Движение остатков")
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["source_type", "source_id"])]

    def __str__(self) -> str:
        return f"{self.stock_item.name}: {self.delta:+}"


class StockDocument(PartnerBoundModel):
    """A receipt, a write-off, an inventory (warehouse step 1, PQ-064) or a
    production of semi-finished goods (step 5): a draft the staff fill in,
    then «Провести» changes the stock once
    (``apps/menu/warehouse.py:post_document``). A posted one is not changed
    or deleted: a mistake is put right by a new document."""

    class Kind(models.TextChoices):
        RECEIPT = "receipt", _lazy("Приход")
        WRITE_OFF = "write_off", _lazy("Списание")
        INVENTORY = "inventory", _lazy("Инвентаризация")
        PRODUCTION = "production", _lazy("Приготовление")

    class Status(models.TextChoices):
        DRAFT = "draft", _lazy("Черновик")
        POSTED = "posted", _lazy("Проведён")

    class WriteOffReason(models.TextChoices):
        SPOILED = "spoiled", _lazy("Порча")
        DEFECT = "defect", _lazy("Брак")
        OWN_NEEDS = "own_needs", _lazy("На нужды заведения")
        OTHER = "other", _lazy("Другое")

    kind = models.CharField(
        max_length=16, choices=Kind.choices, editable=False, verbose_name=_lazy("Документ"),
    )
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.DRAFT, editable=False,
        verbose_name=_lazy("Статус"),
    )
    supplier = models.CharField(
        max_length=255, blank=True, verbose_name=_lazy("Поставщик"),
        help_text=_lazy("От кого товар — как удобно записать."),
    )
    reason = models.CharField(
        max_length=16, choices=WriteOffReason.choices, blank=True,
        verbose_name=_lazy("Причина"),
    )
    comment = models.TextField(blank=True, verbose_name=_lazy("Комментарий"))
    posted_at = models.DateTimeField(
        null=True, blank=True, editable=False, verbose_name=_lazy("Проведён"),
    )
    posted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        editable=False, related_name="+", verbose_name=_lazy("Кто провёл"),
    )

    class Meta:
        verbose_name = _lazy("документ склада")
        verbose_name_plural = _lazy("Документы склада")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        created = self.created_at.strftime("%d.%m.%Y %H:%M") if self.created_at else ""
        return venue_label(self, f"{self.get_kind_display()} {created}".strip())


class DocumentKindManager(models.Manager):
    def __init__(self, kind: str):
        super().__init__()
        self.kind = kind

    def get_queryset(self):
        return super().get_queryset().filter(kind=self.kind)


class StockReceipt(StockDocument):
    """«Приходы» in Admin: what came in, with its purchase price."""

    objects = DocumentKindManager(StockDocument.Kind.RECEIPT)

    class Meta:
        proxy = True
        verbose_name = _lazy("приход")
        verbose_name_plural = _lazy("Приходы")

    def save(self, *args, **kwargs):
        self.kind = StockDocument.Kind.RECEIPT
        return super().save(*args, **kwargs)


class StockWriteOff(StockDocument):
    """«Списания» in Admin: what was thrown away or used up, and why."""

    objects = DocumentKindManager(StockDocument.Kind.WRITE_OFF)

    class Meta:
        proxy = True
        verbose_name = _lazy("списание")
        verbose_name_plural = _lazy("Списания")

    def save(self, *args, **kwargs):
        self.kind = StockDocument.Kind.WRITE_OFF
        return super().save(*args, **kwargs)


class StockInventory(StockDocument):
    """«Инвентаризации» in Admin: what is really there."""

    objects = DocumentKindManager(StockDocument.Kind.INVENTORY)

    class Meta:
        proxy = True
        verbose_name = _lazy("инвентаризация")
        verbose_name_plural = _lazy("Инвентаризации")

    def save(self, *args, **kwargs):
        self.kind = StockDocument.Kind.INVENTORY
        return super().save(*args, **kwargs)


class StockProduction(StockDocument):
    """«Приготовления» in Admin (warehouse step 5): semi-finished goods made
    in advance — what they are made of is written off by their tech cards."""

    objects = DocumentKindManager(StockDocument.Kind.PRODUCTION)

    class Meta:
        proxy = True
        verbose_name = _lazy("приготовление")
        verbose_name_plural = _lazy("Приготовления")

    def save(self, *args, **kwargs):
        self.kind = StockDocument.Kind.PRODUCTION
        return super().save(*args, **kwargs)


class StockDocumentLine(PartnerBoundModel):
    """One line of a stock document: how much of a stock item came in, was
    written off or was counted; a receipt also has the purchase price of one
    unit. ``expected`` — what an inventory found in the books when posted."""

    document = models.ForeignKey(
        StockDocument, on_delete=models.CASCADE, related_name="lines",
        verbose_name=_lazy("Документ"),
    )
    stock_item = models.ForeignKey(
        StockItem, on_delete=models.RESTRICT, related_name="document_lines",
        verbose_name=_lazy("Товар склада"),
    )
    quantity = models.DecimalField(
        max_digits=14, decimal_places=3, validators=[MinValueValidator(Decimal(0))],
        verbose_name=_lazy("Количество"),
    )
    price = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal(0))],
        verbose_name=_lazy("Цена закупки"), help_text=_lazy("За единицу."),
    )
    expected = models.DecimalField(
        max_digits=14, decimal_places=3, null=True, blank=True, editable=False,
        verbose_name=_lazy("Было по учёту"),
    )

    class Meta:
        verbose_name = _lazy("строка документа")
        verbose_name_plural = _lazy("Строки")
        ordering = ["created_at"]

    def __str__(self) -> str:
        return f"{self.stock_item.name}: {self.quantity}"

    def clean(self):
        super().clean()
        if _of_another_venue(self, "document"):
            raise ValidationError({"stock_item": _("Товар склада другого заведения.")})

    def save(self, *args, **kwargs):
        if self.document_id and not self.partner_id:
            self.partner_id = self.document.partner_id
        return super().save(*args, **kwargs)


class TechCard(PartnerBoundModel):
    """What one portion is made of (warehouse step 3, PQ-064, module
    «Техкарты»): of an item, of a variant (its own replaces the item's) or
    of an add-on (added to the portion). ``apps/menu/tech_cards.py`` counts
    its cost; selling takes the ingredients (step 4). A semi-finished stock
    item (``product``, step 5) has a card for a batch: its lines make
    ``output`` of it; «Приготовление» makes it in advance."""

    item = models.ForeignKey(
        MenuItem, on_delete=models.CASCADE, null=True, blank=True,
        related_name="tech_cards", verbose_name=_lazy("Позиция"),
    )
    variant = models.ForeignKey(
        MenuItemVariant, on_delete=models.CASCADE, null=True, blank=True,
        related_name="tech_cards", verbose_name=_lazy("Вариант"),
        help_text=_lazy("Своя техкарта варианта; без неё вариант готовят по техкарте позиции."),
    )
    modifier = models.ForeignKey(
        Modifier, on_delete=models.CASCADE, null=True, blank=True,
        related_name="tech_cards", verbose_name=_lazy("Добавка"),
        help_text=_lazy("Прибавляется к порции, когда гость её выбрал."),
    )
    product = models.ForeignKey(
        StockItem, on_delete=models.CASCADE, null=True, blank=True,
        related_name="recipes", verbose_name=_lazy("Полуфабрикат"),
        help_text=_lazy("Товар склада, который готовят заранее: соус, тесто, смесь. Состав — "
                        "на одну партию."),
    )
    output = models.DecimalField(
        max_digits=14, decimal_places=3, null=True, blank=True,
        validators=[MinValueValidator(Decimal("0.001"))],
        verbose_name=_lazy("Выход партии"),
        help_text=_lazy("Сколько полуфабриката получается из этого состава, в его единице."),
    )
    comment = models.TextField(
        blank=True, verbose_name=_lazy("Как готовить"),
        help_text=_lazy("Для персонала: порядок, температура, подача."),
    )

    class Meta:
        verbose_name = _lazy("техкарта")
        verbose_name_plural = _lazy("Техкарты")
        ordering = ["created_at"]
        constraints = [
            # One target: an item (or its variant), an add-on or a
            # semi-finished stock item with its batch's output.
            models.CheckConstraint(
                condition=(
                    Q(item__isnull=False, modifier__isnull=True, product__isnull=True,
                      output__isnull=True)
                    | Q(item__isnull=True, variant__isnull=True, modifier__isnull=False,
                        product__isnull=True, output__isnull=True)
                    # NULL > 0 passes a CHECK: the output is named first.
                    | Q(item__isnull=True, variant__isnull=True, modifier__isnull=True,
                        product__isnull=False, output__isnull=False, output__gt=0)
                ),
                name="tech_card_one_target",
            ),
            models.UniqueConstraint(
                fields=["item"], condition=Q(variant__isnull=True, item__isnull=False),
                name="tech_card_one_per_item",
            ),
            models.UniqueConstraint(
                fields=["variant"], condition=Q(variant__isnull=False),
                name="tech_card_one_per_variant",
            ),
            models.UniqueConstraint(
                fields=["modifier"], condition=Q(modifier__isnull=False),
                name="tech_card_one_per_modifier",
            ),
            models.UniqueConstraint(
                fields=["product"], condition=Q(product__isnull=False),
                name="tech_card_one_per_product",
            ),
        ]

    def __str__(self) -> str:
        if self.product_id:
            return venue_label(self, self.product.name)
        if self.modifier_id:
            return venue_label(self, str(self.modifier))
        if self.variant_id:
            return venue_label(self, str(self.variant))
        return venue_label(self, self.item.name if self.item_id else "—")

    def clean(self):
        """What the card is for — of its venue (review 2026-12-11: the
        platform admin sees every venue's menu and goods)."""

        super().clean()
        if not self.partner_id:
            return
        messages = {
            "item": _("Позиция другого заведения."),
            "variant": _("Позиция другого заведения."),
            "modifier": _("Добавка другого заведения."),
            "product": _("Товар склада другого заведения."),
        }
        errors = {
            name: message for name, message in messages.items()
            if getattr(self, f"{name}_id") and getattr(self, name).partner_id != self.partner_id
        }
        if errors:
            raise ValidationError(errors)


def _of_another_venue(line, parent_name: str) -> bool:
    """A line's stock item is not of the venue of its card or document (both
    may be still unsaved in an Admin form)."""

    parent = line._state.fields_cache.get(parent_name)
    if parent is None and getattr(line, f"{parent_name}_id", None):
        parent = getattr(line, parent_name)
    partner_id = getattr(parent, "partner_id", None) or line.partner_id
    return bool(partner_id and line.stock_item_id
                and line.stock_item.partner_id != partner_id)


class TechCardLine(PartnerBoundModel):
    """One ingredient of a tech card: how much of a stock item one portion —
    or a semi-finished one's batch — takes, in the stock item's unit (one
    number, owner 2026-12-10). A semi-finished one may be an ingredient,
    never of itself (``tech_cards.check_ingredient``)."""

    card = models.ForeignKey(
        TechCard, on_delete=models.CASCADE, related_name="lines",
        verbose_name=_lazy("Техкарта"),
    )
    stock_item = models.ForeignKey(
        StockItem, on_delete=models.RESTRICT, related_name="tech_lines",
        verbose_name=_lazy("Ингредиент"),
    )
    amount = models.DecimalField(
        max_digits=14, decimal_places=3, validators=[MinValueValidator(Decimal("0.001"))],
        verbose_name=_lazy("Количество"),
        help_text=_lazy(
            "На порцию; у полуфабриката — на партию. В единице ингредиента: г, мл, шт."
        ),
    )
    sort_order = models.PositiveIntegerField(default=100, verbose_name=_lazy("Порядок"))

    class Meta:
        verbose_name = _lazy("ингредиент техкарты")
        verbose_name_plural = _lazy("Состав")
        ordering = ["sort_order", "created_at"]

    def __str__(self) -> str:
        return f"{self.stock_item.name}: {self.amount}"

    def clean(self):
        super().clean()
        if _of_another_venue(self, "card"):
            raise ValidationError({"stock_item": _("Товар склада другого заведения.")})

    def save(self, *args, **kwargs):
        if self.card_id and not self.partner_id:
            self.partner_id = self.card.partner_id
        return super().save(*args, **kwargs)


class MenuImport(PartnerBoundModel):
    """A menu file waiting for «Загрузить» after its preview, or loaded
    (PQ-065, ``apps/menu/menu_import.py``). The file is kept only until it is
    loaded; then its report stays."""

    class Status(models.TextChoices):
        PREVIEW = "preview", _lazy("Предпросмотр")
        APPLIED = "applied", _lazy("Загружен")

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+", verbose_name=_lazy("Кто загрузил"),
    )
    file_name = models.CharField(max_length=255, verbose_name=_lazy("Файл"))
    content = models.BinaryField(default=b"", blank=True, verbose_name=_lazy("Содержимое"))
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PREVIEW,
                              verbose_name=_lazy("Статус"))
    applied_at = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Загружен"))
    report = models.JSONField(default=dict, blank=True, verbose_name=_lazy("Итог"))

    class Meta:
        verbose_name = _lazy("загрузка меню")
        verbose_name_plural = _lazy("Загрузки меню")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.file_name
