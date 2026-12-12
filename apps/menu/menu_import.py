"""The menu from a file and back (PQ-065, owner 2026-12-11).

An Excel or CSV file by Botera's template (``apps/menu/menu_files.py``) adds
and changes the venue's own catalog: categories (two levels), items with
their prices, descriptions, articles, photo links and ways to order,
variants with their prices and translations into the venue's guest
languages. The same template is what «Выгрузить меню» gives.

The owner's decisions:

- an item of the file that is already in the menu is changed, a new one is
  added; it is the same item by its article, without one — by its category
  and name; what is not in the file is not touched, and an empty cell
  changes nothing;
- Poster's items are never touched; with «Только меню Poster» there is no
  import (the menu is Poster's);
- first the preview: what is added, what changes, which rows are wrong;
  nothing is written while a row is wrong; «Загрузить» writes it once.

Who: the venue's people with the right «Меню» to add and to change
(``may_import_menu``), checked by the service itself. Locks: ``MenuImport``
→ the venue's ``Partner`` (``no_key``: one import of a venue at a time); the
plan is built again under them, from what is there then. Menu rows are not
locked: only the fields that change are written, with the file's values.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from apps.menu.menu_files import CSV, XLSX, MenuFileError, as_text, read_rows, write_rows
from apps.menu.translations import TRANSLATED_FIELDS, translation_languages
from core.i18n import LANGUAGES, N_, _, gettext, variants

# --- the template's columns ----------------------------------------------------------

CATEGORY, SUBCATEGORY, NAME, VARIANT, PRICE = (
    "category", "subcategory", "name", "variant", "price",
)
DESCRIPTION, SKU, PHOTO = "description", "sku", "photo"
CHANNELS = ("table", "pickup", "delivery", "shipping")
HEADERS = {
    CATEGORY: N_("Категория"),
    SUBCATEGORY: N_("Подкатегория"),
    NAME: N_("Название"),
    VARIANT: N_("Вариант"),
    PRICE: N_("Цена"),
    DESCRIPTION: N_("Описание"),
    SKU: N_("Артикул"),
    PHOTO: N_("Фото (ссылка)"),
    "table": N_("За столом"),
    "pickup": N_("Самовывоз"),
    "delivery": N_("Доставка"),
    "shipping": N_("Отправка почтой"),
}
# A way to order the venue has not switched on is not asked about (as on the
# item's page): its column is left out of the file and skipped in it.
CHANNEL_MODULES = {
    "table": "module_tables_enabled",
    "pickup": "module_pickup_enabled",
    "delivery": "module_delivery_enabled",
    "shipping": "module_shipping_enabled",
}
TRANSLATED = (NAME, DESCRIPTION)  # «Название (en)», «Описание (en)»
YES_WORDS = {"да", "так", "yes", "y", "1", "+", "true", "x", "х", "✓", "v"}
NO_WORDS = {"нет", "ні", "no", "n", "0", "-", "false"}
YES, NO = N_("да"), N_("нет")
MAX_PRICE = Decimal("99999999.99")
CENT = Decimal("0.01")
SORT_STEP = 10
SHOWN_ROWS = 300  # a preview lists this many rows of each kind


class MenuImportError(Exception):
    """Nothing was written; ``problems`` — the rows to fix, if any."""

    def __init__(self, message: str, problems: list | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.problems = problems or []


def _clean_header(text: str) -> str:
    return re.sub(r"\s+", " ", as_text(text)).strip().rstrip("*").strip().lower()


def translation_key(field_key: str, language: str) -> str:
    return f"{field_key}:{language}"


def header_of(key: str) -> str:
    """A column's title in the reader's language."""

    if ":" in key:
        field_key, language = key.split(":", 1)
        return f"{gettext(HEADERS[field_key])} ({language})"
    return gettext(HEADERS[key])


def _known_headers() -> dict[str, str]:
    known = {}
    for key, message in HEADERS.items():
        for text in variants(message):
            known[_clean_header(text)] = key
    return known


TRANSLATION_HEADER = re.compile(r"^(.*)\(\s*([a-z]{2})\s*\)$")


def read_header(row: list) -> tuple[dict[int, str], list[str]]:
    """Which column is what, and the titles of columns not of the template."""

    known = _known_headers()
    columns: dict[int, str] = {}
    strange: list[str] = []
    for index, cell in enumerate(row):
        title = _clean_header(cell)
        if not title:
            continue
        key = known.get(title)
        if key is None:
            match = TRANSLATION_HEADER.match(title)
            base = known.get(match.group(1).strip()) if match else None
            if base in TRANSLATED:
                key = translation_key(base, match.group(2))
        if key is None or key in columns.values():
            strange.append(as_text(cell))
            continue
        columns[index] = key
    return columns, strange


# --- the venue -------------------------------------------------------------------------


def _venue_settings(partner_id) -> dict:
    from apps.partners.models import PartnerBotSettings

    return PartnerBotSettings.objects.filter(partner_id=partner_id).values().first() or {}


def poster_only(partner_id) -> bool:
    """«Только меню Poster»: the menu is Poster's, there is no import."""

    from apps.integrations.poster.models import PosterConnection

    return PosterConnection.objects.filter(
        partner_id=partner_id, status=PosterConnection.Status.ACTIVE,
        menu_mode=PosterConnection.MenuMode.POSTER,
    ).exists()


def may_import_menu(user, partner_id) -> bool:
    """An active platform admin, or someone of this venue with the right
    «Меню» to add and to change."""

    from apps.partners.networks import acts_for_partner
    from apps.users.constants import AdminSection

    if user is None or not getattr(user, "is_active", False):
        return False
    if user.is_superuser:
        return True
    if not acts_for_partner(user, partner_id):
        return False
    profile = getattr(user, "admin_access_profile", None)
    return profile is not None and all(
        profile.has_section_permission(AdminSection.MENU, action) for action in ("add", "change")
    )


def _poster_linked(partner_id, model, ids) -> set:
    """The rows that came from the venue's working Poster: never touched."""

    from apps.integrations.poster.selectors import linked_ids, poster_menu_on

    if not poster_menu_on(partner_id):
        return set()
    return linked_ids(partner_id, model, ids)


def _channels_on(settings: dict) -> tuple[str, ...]:
    return tuple(channel for channel in CHANNELS if settings.get(CHANNEL_MODULES[channel]))


# --- the plan --------------------------------------------------------------------------


@dataclass
class Problem:
    row: int  # the file's row number; 0 — the whole file
    text: str


@dataclass
class VariantPlan:
    row: int
    name: str
    variant: object = None  # the existing one
    values: dict = field(default_factory=dict)
    translations: dict = field(default_factory=dict)
    changes: list = field(default_factory=list)


@dataclass
class ItemPlan:
    row: int
    name: str
    category: tuple  # (top, sub or "") as written
    item: object = None  # the existing one
    values: dict = field(default_factory=dict)
    translations: dict = field(default_factory=dict)
    changes: list = field(default_factory=list)
    variants: list = field(default_factory=list)
    skipped: bool = False  # Poster's item


@dataclass
class Plan:
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    new_categories: list = field(default_factory=list)  # (name, parent name or "")
    items: list = field(default_factory=list)

    @property
    def added(self) -> list:
        return [plan for plan in self.items if plan.item is None and not plan.skipped]

    @property
    def changed(self) -> list:
        return [plan for plan in self.items if plan.item is not None and not plan.skipped
                and (plan.changes or any(v.variant is None or v.changes for v in plan.variants))]

    @property
    def unchanged(self) -> int:
        return sum(1 for plan in self.items if plan.item is not None and not plan.skipped
                   and not plan.changes
                   and not any(v.variant is None or v.changes for v in plan.variants))

    @property
    def new_variants(self) -> int:
        return sum(1 for plan in self.items if not plan.skipped
                   for variant in plan.variants if variant.variant is None)

    def summary(self) -> dict:
        return {
            "categories": len(self.new_categories),
            "added": len(self.added),
            "changed": len(self.changed),
            "unchanged": self.unchanged,
            "variants": self.new_variants,
            "skipped": sum(1 for plan in self.items if plan.skipped),
        }


def _price(text: str) -> Decimal | None:
    cleaned = text.replace(" ", "").replace(" ", "").replace(",", ".")
    cleaned = re.sub(r"(грн|uah|₴)$", "", cleaned.lower())
    # Kopiyky are two digits: «1,200» is a thousand written with a comma,
    # not 1.20 (review 2026-12-11) — refused, the row says why.
    if not re.fullmatch(r"\d+(\.\d{1,2})?", cleaned):
        return None
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not value.is_finite() or value <= 0 or value > MAX_PRICE:
        return None
    return value.quantize(CENT)


def _flag(text: str) -> bool | None:
    lowered = text.strip().lower()
    if lowered in YES_WORDS or lowered in {word.lower() for word in variants(YES)}:
        return True
    if lowered in NO_WORDS or lowered in {word.lower() for word in variants(NO)}:
        return False
    return None


def _url(text: str) -> bool:
    if len(text) > 200:
        return False
    try:
        URLValidator(schemes=("http", "https"))(text)
    except ValidationError:
        return False
    return True


def _money(value) -> str:
    return f"{value:.2f}"


def _sentence(parts: list) -> str:
    text = "; ".join(parts)
    return text[:1].upper() + text[1:] + "."


# A row whose item is wrong: the variant rows under it are not read.
BROKEN = object()


class _Builder:
    """Reads the rows against the venue's menu as it is now."""

    def __init__(self, partner_id, rows: list[list]) -> None:
        self.partner_id = partner_id
        self.rows = rows
        self.plan = Plan()
        self.settings = _venue_settings(partner_id)
        self.options = bool(self.settings.get("module_options_enabled"))
        self.channels = _channels_on(self.settings)
        self.languages = translation_languages(partner_id)

    # -- problems --

    def error(self, row: int, text: str) -> None:
        self.plan.errors.append(Problem(row, text))

    def warn(self, row: int, text: str) -> None:
        self.plan.warnings.append(Problem(row, text))

    # -- the menu now --

    def _load(self) -> None:
        from apps.menu.models import MenuCategory, MenuItem, MenuItemVariant

        categories = list(MenuCategory.objects.filter(partner_id=self.partner_id))
        self.categories = {category.name.strip().lower(): category for category in categories}
        items = MenuItem.objects.filter(partner_id=self.partner_id).select_related("category")
        all_items = list(items.order_by("id"))
        self.poster_items = _poster_linked(self.partner_id, MenuItem,
                                           [item.pk for item in all_items])
        own_ids = [item.pk for item in all_items if item.pk not in self.poster_items]
        variant_rows = MenuItemVariant.objects.filter(
            partner_id=self.partner_id, item_id__in=own_ids,
        ).order_by("id")
        self.variants: dict = {}
        for variant in variant_rows:
            self.variants.setdefault(variant.item_id, []).append(variant)
        self.by_sku = {item.sku.strip(): item for item in all_items if item.sku.strip()}
        self.by_name: dict = {}
        for item in all_items:
            self.by_name.setdefault((item.category_id, item.name.strip().lower()), []).append(item)

    # -- reading --

    def build(self) -> Plan:
        rows = [row for row in self.rows]
        start = next((index for index, row in enumerate(rows)
                      if any(as_text(cell) for cell in row)), None)
        if start is None:
            self.error(0, _("Файл пустой."))
            return self.plan
        columns, strange = read_header(rows[start])
        if NAME not in columns.values():
            self.error(start + 1, _("Нет колонки «{name}» — возьмите шаблон: «Скачать меню».",
                                    name=gettext(HEADERS[NAME])))
            return self.plan
        if strange:
            self.warn(start + 1, _("Колонки не из шаблона пропущены: {names}.",
                                   names=", ".join(strange)))
        self._skip_columns(start + 1, columns)
        self._load()
        current = None
        for index in range(start + 1, len(rows)):
            cells = {key: as_text(rows[index][column]) if column < len(rows[index]) else ""
                     for column, key in columns.items()}
            if not any(cells.values()):
                continue
            number = index + 1
            if cells.get(VARIANT) and (not cells.get(NAME) or (
                    isinstance(current, ItemPlan)
                    and cells[NAME].lower() == current.name.lower())):
                if current is BROKEN:
                    continue
                if current is None:
                    self.error(number, _("Вариант без позиции: над ним нет строки с названием."))
                    continue
                self._variant_row(number, current, cells)
                continue
            current = self._item_row(number, cells)
        self._check_repeats()
        return self.plan

    def _skip_columns(self, number: int, columns: dict) -> None:
        keys = set(columns.values())
        off = [header_of(channel) for channel in CHANNELS
               if channel in keys and channel not in self.channels]
        if off:
            self.warn(number, _("Способ заказа выключен в заведении — колонки пропущены: {names}.",
                                names=", ".join(off)))
        if VARIANT in keys and not self.options:
            self.warn(number, _("Модуль «Варианты и добавки» выключен — строки вариантов "
                                "пропущены."))
        for key in sorted(keys):
            if ":" not in key:
                continue
            language = key.split(":", 1)[1]
            if language not in LANGUAGES:
                self.warn(number, _("Неизвестный язык «{language}» — колонка пропущена.",
                                    language=language))
            elif language not in self.languages:
                self.warn(number, _("Язык «{language}» не включён для гостей (или основной) — "
                                    "колонка «{name}» пропущена.",
                                    language=language, name=header_of(key)))
        self.used = {key for key in keys if self._used(key)}

    def _used(self, key: str) -> bool:
        if key in CHANNELS:
            return key in self.channels
        if key == VARIANT:
            return self.options
        if ":" in key:
            return key.split(":", 1)[1] in self.languages
        return True

    def _translations(self, cells: dict, fields: tuple, limits: dict) -> tuple[dict, list]:
        found: dict = {}
        bad: list = []
        for language in self.languages:
            for name in fields:
                key = translation_key(name, language)
                text = cells.get(key, "") if key in self.used else ""
                if not text:
                    continue
                limit = limits.get(name)
                if limit and len(text) > limit:
                    bad.append(_("перевод «{name}» длиннее {limit} символов",
                                 name=header_of(key), limit=limit))
                    continue
                found.setdefault(language, {})[name] = text
        return found, bad

    # -- categories --

    def _category(self, number: int, top: str, sub: str):
        """The category the row's item goes to: an existing one, a new one
        (its name, lowered), or None when the row is wrong."""

        if not top:
            if sub:
                self.error(number, _("Подкатегория «{sub}» без категории.", sub=sub))
            else:
                self.error(number, _("Не указана категория."))
            return None
        for name in (top, sub):
            if len(name) > 255:
                self.error(number, _("Название категории длиннее 255 символов."))
                return None
        parent = self.categories.get(top.lower())
        if parent is not None and parent.parent_id:
            self.error(number, _("«{name}» — подкатегория в «{parent}», а не верхняя категория.",
                                 name=parent.name, parent=parent.parent.name))
            return None
        if parent is None:
            if any(entry[0].lower() == top.lower() and entry[1]
                   for entry in self.plan.new_categories):
                self.error(number, _("«{name}» в файле — и категория, и подкатегория.", name=top))
                return None
            self._new_category(top, "")
        if not sub:
            return parent if parent is not None else ("new", top.lower())
        if sub.lower() == top.lower():
            self.error(number, _("Подкатегория называется так же, как категория."))
            return None
        child = self.categories.get(sub.lower())
        if child is not None:
            if child.parent_id is None:
                self.error(number, _("«{name}» уже есть как верхняя категория — подкатегорией "
                                     "она не станет.", name=child.name))
                return None
            if parent is None or child.parent_id != parent.pk:
                self.error(number, _("Подкатегория «{name}» уже есть в «{parent}».",
                                     name=child.name, parent=child.parent.name))
                return None
            return child
        known = next((entry for entry in self.plan.new_categories
                      if entry[0].lower() == sub.lower()), None)
        if known is not None and known[1].lower() != top.lower():
            self.error(number, _("Подкатегория «{name}» в файле — в двух разных категориях.",
                                 name=sub))
            return None
        if known is None and any(entry[0].lower() == sub.lower() and not entry[1]
                                 for entry in self.plan.new_categories):
            self.error(number, _("«{name}» в файле — и категория, и подкатегория.", name=sub))
            return None
        self._new_category(sub, top)
        return ("new", sub.lower())

    def _new_category(self, name: str, parent: str) -> None:
        if not any(entry[0].lower() == name.lower() for entry in self.plan.new_categories):
            self.plan.new_categories.append((name, parent))

    # -- items --

    def _match(self, number: int, name: str, sku: str, category):
        if sku and sku in self.by_sku:
            return self.by_sku[sku]
        if isinstance(category, tuple) or category is None:
            return None
        found = [item for item in self.by_name.get((category.pk, name.lower()), [])
                 if not (sku and item.sku.strip() and item.sku.strip() != sku)]
        if len(found) > 1:
            self.error(number, _("В «{category}» несколько позиций «{name}» — укажите артикул.",
                                 category=category.name, name=name))
            return False
        return found[0] if found else None

    def _item_row(self, number: int, cells: dict):
        name = cells.get(NAME, "")
        if not name:
            self.error(number, _("Нет названия позиции."))
            return BROKEN
        if len(name) > 255:
            self.error(number, _("Название длиннее 255 символов."))
            return BROKEN
        sku = cells.get(SKU, "")
        if len(sku) > 64:
            self.error(number, _("Артикул длиннее 64 символов."))
            return BROKEN
        top, sub = cells.get(CATEGORY, ""), cells.get(SUBCATEGORY, "")
        category = None
        if top or sub or not (sku and sku in self.by_sku):
            category = self._category(number, top, sub)
            if category is None:
                return BROKEN
        item = self._match(number, name, sku, category)
        if item is False:
            return BROKEN
        plan = ItemPlan(row=number, name=name, category=(top, sub), item=item)
        self.plan.items.append(plan)
        if item is not None and item.pk in self.poster_items:
            plan.skipped = True
            self.warn(number, _("«{name}» — позиция из Poster: её меняют в Poster, строка "
                                "пропущена.", name=item.name))
            return plan
        self._item_values(number, plan, cells, category, sku)
        return plan

    def _item_values(self, number: int, plan: ItemPlan, cells: dict, category, sku: str) -> None:
        from apps.menu.models import MenuItem

        item = plan.item
        values: dict = {}
        problems: list = []
        if item is not None and plan.name != item.name:
            values["name"] = plan.name
        elif item is None:
            values["name"] = plan.name
        if category is not None:
            if isinstance(category, tuple):
                values["category"] = category
            elif item is None or item.category_id != category.pk:
                values["category"] = category
        if sku and (item is None or item.sku.strip() != sku):
            values["sku"] = sku
        price_text = cells.get(PRICE, "")
        if price_text:
            price = _price(price_text)
            if price is None:
                problems.append(_("цена «{price}» — нужна сумма больше нуля, до копеек",
                                  price=price_text))
            elif item is None or item.price != price:
                values["price"] = price
        description = cells.get(DESCRIPTION, "")
        if description and (item is None or item.description != description):
            values["description"] = description
        photo = cells.get(PHOTO, "")
        if photo:
            if not _url(photo):
                problems.append(_("фото — нужна ссылка http(s), до 200 символов"))
            elif item is None or item.image_url != photo:
                values["image_url"] = photo
        for channel in self.channels:
            text = cells.get(channel, "") if channel in self.used else ""
            if not text:
                continue
            flag = _flag(text)
            if flag is None:
                problems.append(_("«{column}»: «{text}» — пишите «да» или «нет»",
                                  column=header_of(channel), text=text))
                continue
            field_name = MenuItem.CHANNEL_FIELDS[channel]
            if item is None or getattr(item, field_name) != flag:
                values[field_name] = flag
        translations, bad = self._translations(
            cells, TRANSLATED_FIELDS["MenuItem"], {"name": 255},
        )
        problems.extend(bad)
        if problems:
            self.error(number, _sentence(problems))
        plan.values = values
        plan.translations = self._changed_translations(item, translations)
        plan.changes = self._describe(item, values, plan.translations)

    def _changed_translations(self, obj, found: dict) -> dict:
        own = (getattr(obj, "translations", None) or {}) if obj is not None else {}
        changed = {}
        for language, entry in found.items():
            mine = own.get(language) if isinstance(own.get(language), dict) else {}
            fresh = {name: text for name, text in entry.items() if mine.get(name) != text}
            if fresh:
                changed[language] = fresh
        return changed

    def _describe(self, obj, values: dict, translations: dict) -> list:
        if obj is None:
            return []
        changes = []
        labels = {
            "name": _("Название"), "price": _("Цена"), "description": _("Описание"),
            "sku": _("Артикул"), "image_url": _("Фото"), "category": _("Категория"),
        }
        for name, value in values.items():
            if name == "category":
                before = obj.category.full_name
                after = (value.full_name if not isinstance(value, tuple)
                         else next((f"{parent} › {cat}" if parent else cat
                                    for cat, parent in self.plan.new_categories
                                    if cat.lower() == value[1]), value[1]))
                changes.append(f"{labels['category']}: {before} → {after}")
            elif name == "price":
                changes.append(f"{labels['price']}: {_money(obj.price)} → {_money(value)}")
            elif name in labels:
                changes.append(labels[name])
            else:
                changes.append(header_of(next(channel for channel in CHANNELS
                                              if obj.CHANNEL_FIELDS[channel] == name))
                               + ": " + gettext(YES if value else NO))
        for language in translations:
            changes.append(_("Перевод ({language})", language=language))
        return changes

    # -- variants --

    def _variant_row(self, number: int, plan, cells: dict) -> None:
        if VARIANT not in self.used or plan.skipped:
            return
        name = cells.get(VARIANT, "")
        if len(name) > 80:
            self.error(number, _("Вариант длиннее 80 символов."))
            return
        if any(variant.name.lower() == name.lower() for variant in plan.variants):
            self.error(number, _("Вариант «{name}» у «{item}» в файле дважды.",
                                 name=name, item=plan.name))
            return
        existing = None
        if plan.item is not None:
            existing = next((variant for variant in self.variants.get(plan.item.pk, [])
                             if variant.name.strip().lower() == name.lower()), None)
        variant = VariantPlan(row=number, name=name, variant=existing)
        problems = []
        price_text = cells.get(PRICE, "")
        if price_text:
            price = _price(price_text)
            if price is None:
                problems.append(_("цена «{price}» — нужна сумма больше нуля, до копеек",
                                  price=price_text))
            elif existing is None or existing.price != price:
                variant.values["price"] = price
        elif existing is None:
            problems.append(_("у нового варианта нет цены"))
        if existing is None:
            variant.values["name"] = name
        translations, bad = self._translations(cells, ("name",), {"name": 80})
        problems.extend(bad)
        if problems:
            self.error(number, _sentence(problems))
        variant.translations = self._changed_translations(existing, translations)
        if existing is not None:
            if "price" in variant.values:
                variant.changes.append(f"{_('Цена')}: {_money(existing.price)} → "
                                       f"{_money(variant.values['price'])}")
            for language in variant.translations:
                variant.changes.append(_("Перевод ({language})", language=language))
        plan.variants.append(variant)

    # -- the file as a whole --

    def _check_repeats(self) -> None:
        seen_items: dict = {}
        seen_new: dict = {}
        seen_sku: dict = {}
        for plan in self.plan.items:
            if plan.item is not None:
                first = seen_items.setdefault(plan.item.pk, plan.row)
                if first != plan.row:
                    self.error(plan.row, _("«{name}» уже есть в файле в строке {row}.",
                                           name=plan.name, row=first))
            elif not plan.skipped:
                key = (plan.category[0].lower(), plan.category[1].lower(), plan.name.lower())
                first = seen_new.setdefault(key, plan.row)
                if first != plan.row:
                    self.error(plan.row, _("«{name}» уже есть в файле в строке {row}.",
                                           name=plan.name, row=first))
            sku = plan.values.get("sku")
            if sku:
                first = seen_sku.setdefault(sku, plan.row)
                if first != plan.row:
                    self.error(plan.row, _("Артикул «{sku}» уже есть в файле в строке {row}.",
                                           sku=sku, row=first))
            if plan.item is None and not plan.skipped and "price" not in plan.values:
                prices = [variant.values.get("price") for variant in plan.variants
                          if variant.values.get("price")]
                if prices:
                    plan.values["price"] = min(prices)
                elif not any(problem.row == plan.row for problem in self.plan.errors):
                    self.error(plan.row, _("У новой позиции «{name}» нет цены.", name=plan.name))


def build_plan(partner_id, rows: list[list]) -> Plan:
    return _Builder(partner_id, rows).build()


# --- preview and writing ---------------------------------------------------------------


def _check(user, partner_id) -> None:
    if not may_import_menu(user, partner_id):
        raise MenuImportError(_("Загружать меню может сотрудник с правом «Меню» — добавлять "
                                "и изменять."))
    if poster_only(partner_id):
        raise MenuImportError(_("Меню ведёт Poster («Только меню Poster») — загрузка из файла "
                                "выключена."))


def upload(*, partner_id, user, file_name: str, content: bytes):
    """Keep the file for its preview; nothing in the menu changes."""

    from apps.menu.models import MenuImport

    _check(user, partner_id)
    try:
        read_rows(file_name, content)
    except MenuFileError as exc:
        raise MenuImportError(str(exc)) from exc
    # Old previews nobody loaded are not kept.
    MenuImport.objects.filter(
        partner_id=partner_id, status=MenuImport.Status.PREVIEW,
        created_at__lt=timezone.now() - timedelta(days=1),
    ).delete()
    return MenuImport.objects.create(
        partner_id=partner_id, created_by=user if getattr(user, "pk", None) else None,
        file_name=file_name[:255], content=content,
    )


def preview(menu_import) -> Plan:
    """What «Загрузить» would do now (read only)."""

    rows = read_rows(menu_import.file_name, bytes(menu_import.content))
    return build_plan(menu_import.partner_id, rows)


def apply_import(*, import_id, user) -> dict:
    """Write the file into the menu, once; the second press gives the same
    report. Nothing is written while a row is wrong."""

    from apps.menu.models import MenuImport
    from apps.partners.models import Partner

    try:
        with transaction.atomic():
            menu_import = MenuImport.objects.select_for_update().get(pk=import_id)
            if menu_import.status == MenuImport.Status.APPLIED:
                return dict(menu_import.report)
            _check(user, menu_import.partner_id)
            Partner.objects.select_for_update(no_key=True).filter(
                pk=menu_import.partner_id,
            ).first()
            try:
                rows = read_rows(menu_import.file_name, bytes(menu_import.content))
            except MenuFileError as exc:
                raise MenuImportError(str(exc)) from exc
            plan = build_plan(menu_import.partner_id, rows)
            if plan.errors:
                raise MenuImportError(_("В файле есть ошибки — ничего не записано."),
                                      plan.errors)
            _write(menu_import.partner_id, plan)
            report = plan.summary()
            menu_import.status = MenuImport.Status.APPLIED
            menu_import.applied_at = timezone.now()
            menu_import.report = report
            menu_import.content = b""
            menu_import.save(update_fields=["status", "applied_at", "report", "content",
                                            "updated_at"])
            return report
    except IntegrityError as exc:
        raise MenuImportError(_("Меню изменилось во время загрузки — загрузите файл ещё раз.")
                              ) from exc


def _next_order(model, **where) -> int:
    top = model.objects.filter(**where).aggregate(top=Max("sort_order"))["top"]
    return (top or 0) + SORT_STEP


def _merged(obj, changed: dict) -> dict:
    merged = {language: dict(entry) for language, entry in (obj.translations or {}).items()
              if isinstance(entry, dict)} if obj is not None else {}
    for language, entry in changed.items():
        merged.setdefault(language, {}).update(entry)
    return merged


def _write(partner_id, plan: Plan) -> None:
    from apps.menu.models import MenuCategory, MenuItem, MenuItemVariant
    from apps.menu.translations import clean_translations

    made: dict = {}
    order = _next_order(MenuCategory, partner_id=partner_id, parent__isnull=True)
    for name, parent in plan.new_categories:
        if parent:
            continue
        made[name.lower()] = MenuCategory.objects.create(partner_id=partner_id, name=name,
                                                         sort_order=order)
        order += SORT_STEP
    existing = {category.name.strip().lower(): category
                for category in MenuCategory.objects.filter(partner_id=partner_id)}
    for name, parent in plan.new_categories:
        if not parent:
            continue
        top = made.get(parent.lower()) or existing[parent.lower()]
        made[name.lower()] = MenuCategory.objects.create(
            partner_id=partner_id, name=name, parent=top,
            sort_order=_next_order(MenuCategory, partner_id=partner_id, parent=top),
        )

    def category_of(value):
        return made[value[1]] if isinstance(value, tuple) else value

    orders: dict = {}
    for item_plan in plan.items:
        if item_plan.skipped:
            continue
        values = dict(item_plan.values)
        if "category" in values:
            values["category"] = category_of(values["category"])
        item = item_plan.item
        if item is None:
            category = values["category"]
            if category.pk not in orders:
                orders[category.pk] = _next_order(MenuItem, partner_id=partner_id,
                                                  category=category)
            item = MenuItem(partner_id=partner_id, sort_order=orders[category.pk], **values)
            orders[category.pk] += SORT_STEP
            item.translations = _merged(None, item_plan.translations)
            clean_translations(item)
            item.save()
        elif values or item_plan.translations:
            for name, value in values.items():
                setattr(item, name, value)
            fields = list(values)
            if item_plan.translations:
                item.translations = _merged(item, item_plan.translations)
                clean_translations(item)
                fields.append("translations")
            item.save(update_fields=[*fields, "updated_at"])
        variant_order = None
        for variant_plan in item_plan.variants:
            variant = variant_plan.variant
            if variant is None:
                if variant_order is None:
                    variant_order = _next_order(MenuItemVariant, item=item)
                variant = MenuItemVariant(partner_id=partner_id, item=item,
                                          sort_order=variant_order, **variant_plan.values)
                variant_order += SORT_STEP
                variant.translations = _merged(None, variant_plan.translations)
                clean_translations(variant)
                variant.save()
            elif variant_plan.values or variant_plan.translations:
                fields = list(variant_plan.values)
                for name, value in variant_plan.values.items():
                    setattr(variant, name, value)
                if variant_plan.translations:
                    variant.translations = _merged(variant, variant_plan.translations)
                    clean_translations(variant)
                    fields.append("translations")
                variant.save(update_fields=[*fields, "updated_at"])


# --- the file of the menu --------------------------------------------------------------


def export_columns(partner_id) -> list[str]:
    settings = _venue_settings(partner_id)
    keys = [CATEGORY, SUBCATEGORY, NAME]
    if settings.get("module_options_enabled"):
        keys.append(VARIANT)
    keys += [PRICE, DESCRIPTION, SKU, PHOTO, *_channels_on(settings)]
    for language in translation_languages(partner_id):
        keys += [translation_key(name, language) for name in TRANSLATED]
    return keys


def _menu_order(item) -> tuple:
    category = item.category
    top = category.parent if category.parent_id else category
    sub = category if category.parent_id else None
    return (
        top.sort_order, top.name.lower(), sub is not None,
        sub.sort_order if sub else 0, sub.name.lower() if sub else "",
        item.sort_order, item.name.lower(),
    )


def export_menu(partner_id, kind: str) -> bytes:
    """The venue's own menu in the template (Poster's items stay in Poster)."""

    from apps.menu.models import MenuItem, MenuItemVariant

    if kind not in (XLSX, CSV):
        raise MenuImportError(_("Нужен файл Excel (.xlsx) или CSV (.csv)."))
    keys = export_columns(partner_id)
    items = sorted(
        MenuItem.objects.filter(partner_id=partner_id).select_related(
            "category", "category__parent",
        ),
        key=_menu_order,
    )
    poster = _poster_linked(partner_id, MenuItem, [item.pk for item in items])
    items = [item for item in items if item.pk not in poster]
    by_item: dict = {}
    if VARIANT in keys:
        for variant in MenuItemVariant.objects.filter(
                partner_id=partner_id, item_id__in=[item.pk for item in items]):
            by_item.setdefault(variant.item_id, []).append(variant)
    rows = []
    for item in items:
        category = item.category
        top, sub = ((category.parent.name, category.name) if category.parent_id
                    else (category.name, ""))
        values = {
            CATEGORY: top, SUBCATEGORY: sub, NAME: item.name, PRICE: item.price,
            DESCRIPTION: item.description, SKU: item.sku, PHOTO: item.image_url,
        }
        for channel in CHANNELS:
            values[channel] = gettext(YES if item.is_sold_in(channel) else NO)
        for language, entry in (item.translations or {}).items():
            for name in TRANSLATED:
                if isinstance(entry, dict) and entry.get(name):
                    values[translation_key(name, language)] = entry[name]
        rows.append([values.get(key, "") for key in keys])
        for variant in sorted(by_item.get(item.pk, []),
                              key=lambda row: (row.sort_order, row.price, row.name)):
            line = {VARIANT: variant.name, PRICE: variant.price}
            for language, entry in (variant.translations or {}).items():
                if isinstance(entry, dict) and entry.get("name"):
                    line[translation_key(NAME, language)] = entry["name"]
            rows.append([line.get(key, "") for key in keys])
    return write_rows(kind, [header_of(key) for key in keys], rows)
