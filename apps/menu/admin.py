from decimal import Decimal

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, F
from django.forms.models import BaseInlineFormSet
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html_join
from django.utils.safestring import mark_safe
from unfold.admin import TabularInline
from unfold.widgets import (
    UnfoldAdminCheckboxSelectMultipleWidget,
    UnfoldAdminIntegerFieldWidget,
    UnfoldAdminSelectWidget,
    UnfoldAdminTextareaWidget,
    UnfoldAdminTextInputWidget,
)

from apps.integrations.poster.selectors import (
    POSTER_FIELDS,
    poster_fields,
    poster_menu_on,
    poster_recipe,
    with_poster_mark,
)
from apps.menu import menu_import
from apps.menu import stock as stock_levels
from apps.menu.catalog import BUILTIN_BADGES, WEEKDAYS
from apps.menu.menu_files import CSV, MAX_BYTES, XLSX, MenuFileError
from apps.menu.models import (
    MenuBadge,
    MenuCategory,
    MenuImport,
    MenuItem,
    MenuItemAttribute,
    MenuItemPhoto,
    MenuItemVariant,
    Modifier,
    ModifierGroup,
    StockDocument,
    StockDocumentLine,
    StockInventory,
    StockItem,
    StockMovement,
    StockProduction,
    StockReceipt,
    StockWriteOff,
    TechCard,
    TechCardLine,
)
from apps.menu.options import options_on
from apps.menu.stock import choose_stock_item, count_stock, ensure_stock_items, left
from apps.menu.tech_cards import TechCardError, batch_costing, card_costing, check_ingredient
from apps.menu.translations import fields_of, set_translation, translation_languages
from apps.menu.warehouse import WarehouseError, post_document, shown
from apps.orders.kitchen import missing_screen_warnings
from apps.partners.models import Partner
from apps.users.constants import AdminSection
from core.admin_mixins import ObjectAction, ObjectActionsMixin, ScopedAdminMixin, SectionInlineMixin
from core.i18n import LANGUAGE_NAMES, _
from core.i18n import gettext_lazy as _lazy


class ChoiceListField(forms.TypedMultipleChoiceField):
    """A JSON list of codes edited as ticks (weekdays, ready labels)."""

    def prepare_value(self, value):
        return value or []


def venue_form(form_class, partner_id):
    """The form knows the venue before it checks. The venue field is hidden
    from venue staff and was put in only on save, so «the parent is of this
    venue» refused every subcategory and «unique in the venue» (SKU, barcode)
    was skipped until the database refused it (owner, 2026-11-07)."""

    if partner_id is None:
        return form_class

    class VenueForm(form_class):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if self.instance.partner_id is None:
                self.instance.partner_id = partner_id

        def _get_validation_exclusions(self):
            exclusions = super()._get_validation_exclusions()
            exclusions.discard("partner")
            return exclusions

    return VenueForm


def translation_field(field: str, language: str) -> str:
    return f"{field}_{language}"


class TranslationsFormMixin:
    """Form fields ``<field>_<language>`` kept in the instance's
    ``translations``; languages not on the page stay as they are."""

    translation_languages: tuple = ()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        stored = getattr(self.instance, "translations", None) or {}
        for language in self.translation_languages:
            for field in fields_of(self._meta.model):
                self.initial.setdefault(
                    translation_field(field, language),
                    (stored.get(language) or {}).get(field, ""),
                )

    def _post_clean(self):
        for language in self.translation_languages:
            for field in fields_of(self._meta.model):
                name = translation_field(field, language)
                if name in self.cleaned_data:
                    set_translation(self.instance, language, field, self.cleaned_data[name] or "")
        super()._post_clean()


def translated_form(form_class, model, languages):
    """``form_class`` with a field per text and language (catalog step 4)."""

    if not languages:
        return form_class
    attrs = {"translation_languages": tuple(languages)}
    for language in languages:
        for field in fields_of(model):
            model_field = model._meta.get_field(field)
            long_text = model_field.max_length is None
            attrs[translation_field(field, language)] = forms.CharField(
                label=f"{model_field.verbose_name} · {LANGUAGE_NAMES[language]}",
                required=False,
                max_length=model_field.max_length,
                widget=(
                    UnfoldAdminTextareaWidget(attrs={"rows": 2}) if long_text
                    else UnfoldAdminTextInputWidget
                ),
            )
    return type(form_class.__name__, (TranslationsFormMixin, form_class), attrs)


TRANSLATIONS_HELP = _lazy(
    "Гость видит перевод на своём языке; пусто — текст на основном языке. Языки — "
    "включённые для гостей в настройках бота, кроме основного. Персонал, экраны кухни и "
    "счета — на основном языке."
)


class TranslatedAdminMixin:
    """A page with the translations of its texts (catalog step 4)."""

    def translation_names(self, request, obj=None) -> list[str]:
        partner_id = obj.partner_id if obj is not None else self.get_partner_scope_id(request)
        return [
            translation_field(field, language)
            for language in translation_languages(partner_id)
            for field in fields_of(self.model)
        ]

    def get_form(self, request, obj=None, change=False, **kwargs):
        partner_id = obj.partner_id if obj is not None else self.get_partner_scope_id(request)
        kwargs.setdefault(
            "form", translated_form(self.form, self.model, translation_languages(partner_id))
        )
        return super().get_form(request, obj, change=change, **kwargs)

    def get_fieldsets(self, request, obj=None):
        fieldsets = list(super().get_fieldsets(request, obj))
        names = self.translation_names(request, obj)
        if names and self.fieldsets:
            tabbed = any("tab" in options.get("classes", ()) for _name, options in fieldsets)
            fieldsets.append((_lazy("Переводы для гостей"), {
                "description": TRANSLATIONS_HELP, "fields": names,
                **({"classes": ["tab"]} if tabbed else {}),
            }))
        return fieldsets

    def get_fields(self, request, obj=None):
        fields = list(super().get_fields(request, obj))
        if not self.fieldsets:
            fields += [name for name in self.translation_names(request, obj) if name not in fields]
        return fields


class TranslatedInlineMixin:
    """Rows with their translations: a column per text and language."""

    def _partner_id(self, request, obj):
        if obj is not None:
            return obj.partner_id
        parent = self.admin_site._registry.get(self.parent_model)
        return parent.get_partner_scope_id(request) if parent is not None else None

    def get_formset(self, request, obj=None, **kwargs):
        languages = translation_languages(self._partner_id(request, obj))
        kwargs.setdefault("form", translated_form(self.form, self.model, languages))
        return super().get_formset(request, obj, **kwargs)

    def get_fields(self, request, obj=None):
        fields = list(super().get_fields(request, obj))
        return fields + [
            translation_field(field, language)
            for language in translation_languages(self._partner_id(request, obj))
            for field in fields_of(self.model)
        ]


POSTER_NOTE = _lazy(
    "Название, цена и состав приходят из Poster — меняйте их в Poster. Здесь — переводы, "
    "описание, метки, фото и способы заказа."
)


class PosterFieldsMixin:
    """While the venue works with Poster, what Poster owns of a row that came
    from it is read only (PQ-058, step 3; ``apps/integrations/poster/selectors.py``).
    The sync writes those fields; Botera's own rows stay as they are."""

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        return [*fields, *(name for name in poster_fields(obj) if name not in fields)]

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        if object_id and request.method == "GET":
            obj = self.get_object(request, unquote(object_id))
            if poster_fields(obj):
                messages.info(request, POSTER_NOTE)
        return super().changeform_view(request, object_id, form_url, extra_context)


class PosterRowsInlineMixin:
    """The rows of a row from Poster — variants of its item, add-ons of its
    group: read only, none added or removed here."""

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        if poster_fields(obj):
            fields += [
                name for name in POSTER_FIELDS[self.model._meta.label_lower]
                if name not in fields
            ]
        return fields

    def has_add_permission(self, request, obj=None):
        return not poster_fields(obj) and super().has_add_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return not poster_fields(obj) and super().has_delete_permission(request, obj)


class VenueFormMixin:
    def get_form(self, request, obj=None, change=False, **kwargs):
        form_class = super().get_form(request, obj, change=change, **kwargs)
        return venue_form(form_class, self.get_partner_scope_id(request))


class MenuCategoryForm(forms.ModelForm):
    available_weekdays = ChoiceListField(
        choices=[(index, _lazy(day)) for index, day in enumerate(WEEKDAYS)],
        coerce=int, required=False, widget=UnfoldAdminCheckboxSelectMultipleWidget,
        label=_lazy("Дни продажи"), help_text=_lazy("Ничего не отмечено — каждый день."),
    )

    class Meta:
        model = MenuCategory
        fields = (
            "partner", "name", "parent", "description", "sort_order", "is_active", "station",
            "available_from", "available_until", "available_weekdays",
        )


@admin.register(MenuCategory)
class MenuCategoryAdmin(PosterFieldsMixin, TranslatedAdminMixin, VenueFormMixin,
                        ScopedAdminMixin):
    admin_section = AdminSection.MENU
    form = MenuCategoryForm
    list_display = ("name", "parent", "partner", "sort_order", "station", "is_active")
    list_filter = ("partner", "station", "is_active")
    search_fields = ("name", "partner__name")
    fieldsets = (
        (None, {"fields": ("partner", "name", "parent", "description", "sort_order",
                           "is_active", "station")}),
        (_lazy("Расписание"), {
            "description": _lazy(
                "Вне этого времени категория видна гостям с пометкой, но не продаётся. "
                "Подкатегория продаётся, только пока продаётся и её верхняя категория.",
            ),
            "fields": ("available_from", "available_until", "available_weekdays"),
        }),
    )

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        field = super().formfield_for_foreignkey(db_field, request, **kwargs)
        if db_field.name == "parent":
            # Two levels: only a top category can hold others.
            field.queryset = field.queryset.filter(parent__isnull=True)
            if not self.is_platform_admin(request):
                field.label_from_instance = lambda category: category.name
        return field

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if obj.station:
            # Kitchen and bar screens (PQ-048): a place nobody shows.
            for warning in missing_screen_warnings(obj.partner_id):
                messages.warning(request, warning)


@admin.register(MenuBadge)
class MenuBadgeAdmin(TranslatedAdminMixin, ScopedAdminMixin):
    """The owner's own labels for items; the ready ones are always there."""

    admin_section = AdminSection.MENU
    fields = ("partner", "name", "emoji", "sort_order")
    list_display = ("name", "emoji", "partner", "sort_order")
    list_filter = ("partner",)
    search_fields = ("name",)


class StockSeenMixin(forms.Form):
    """What is left (the row's stock item, warehouse step 1) and the level
    the page showed, so saving tells a count (a new number) from a level an
    order changed while the page was open (catalog step 3)."""

    stock_quantity = forms.IntegerField(
        required=False, label=_lazy("Остаток"), widget=UnfoldAdminIntegerFieldWidget,
        help_text=_lazy("Сколько есть сейчас. Меньше нуля — продано на кассе больше, чем "
                        "по учёту: поправьте."),
    )
    stock_seen = forms.IntegerField(required=False, widget=forms.HiddenInput)
    # Replaced per page by the venue's goods (``stock_choice_field``).
    stock_choice = forms.ModelChoiceField(queryset=StockItem.objects.none(), required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "stock_quantity" in self.fields:
            level = left(self.instance) if self.instance.pk else 0
            self.fields["stock_quantity"].initial = level
            self.fields["stock_seen"].initial = level
        if "stock_choice" in self.fields:
            self.fields["stock_choice"].initial = self.instance.stock_item_id

    def chosen_stock(self):
        """(True, stock item | None) when the owner chose what the row
        sells (warehouse step 2), else (False, None)."""

        if "stock_choice" not in self.fields:
            return False, None
        if self.add_prefix("stock_choice") not in self.data:
            return False, None
        if "stock_choice" not in self.changed_data:
            return False, None
        return True, self.cleaned_data.get("stock_choice")

    def counted_level(self) -> int | None:
        """The new level when the owner typed one, else None (also when the
        page did not show the level: the module is off)."""

        if "stock_quantity" not in self.fields:
            return None
        if self.add_prefix("stock_quantity") not in self.data:
            return None
        level = self.cleaned_data.get("stock_quantity") or 0
        seen = self.cleaned_data.get("stock_seen")
        if seen is None:
            seen = 0 if self.instance._state.adding else None
        if seen is None:
            return level if "stock_quantity" in self.changed_data else None
        return level if level != seen else None


def stock_choice_field(partner_id) -> forms.ModelChoiceField:
    """What a row sells: its own goods or the venue's goods in pieces
    (warehouse step 2, owner 2026-12-10). A new field each page: the class's
    own is shared between requests."""

    goods = StockItem.objects.filter(unit=StockItem.Unit.PIECE)
    goods = goods.filter(partner_id=partner_id) if partner_id else goods.none()
    return forms.ModelChoiceField(
        queryset=goods.order_by("name"), required=False, label=_lazy("Товар склада"),
        empty_label=_lazy("— свой товар —"), widget=UnfoldAdminSelectWidget,
        help_text=_lazy("Что продаёт позиция: свой товар или уже заведённый на складе "
                        "(в штуках, 1 шт за 1 шт). Две позиции могут продавать один товар."),
    )


class MenuItemForm(StockSeenMixin, forms.ModelForm):
    badges = ChoiceListField(
        choices=[
            (code, f"{emoji} {_lazy(name)}") for code, (emoji, name) in BUILTIN_BADGES.items()
        ],
        required=False, widget=UnfoldAdminCheckboxSelectMultipleWidget, label=_lazy("Метки"),
    )

    class Meta:
        model = MenuItem
        fields = (
            "partner", "category", "name", "description", "price", "image", "image_url",
            "item_type", "is_available", "sort_order", "available_at_table",
            "available_for_pickup", "available_for_delivery", "available_for_shipping",
            "portion", "portion_unit", "old_price", "badges", "custom_badges", "sku", "barcode",
            "track_stock", "stock_quantity", "stock_choice",
        )


def _without_stock(row) -> list[str]:
    """Every field but the stock item: an Admin page never writes back a
    link an order made while it was open (warehouse step 1)."""

    return [
        field.name for field in row._meta.concrete_fields
        if not field.primary_key and field.name != "stock_item"
    ]


class KeepStockLinkFormSet(BaseInlineFormSet):
    """A saved variant never writes its stock link (``_without_stock``)."""

    def save_instance(self, obj) -> None:
        """How ``ScopedAdminMixin.save_formset`` saves a row."""

        if obj._state.adding:
            obj.save()
        else:
            obj.save(update_fields=_without_stock(obj))


class StockVariantFormSet(KeepStockLinkFormSet):
    """Variants with their level: a new number is a count (``count_stock``,
    after the page is saved); a saved row never writes its stock link."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.counts: list = []
        self.choices: list = []

    def _remember_choice(self, form, obj) -> None:
        changed, stock = form.chosen_stock()
        if changed and self.instance.track_stock:
            self.choices.append((obj, stock))

    def save_existing(self, form, obj, commit=True):
        level = form.counted_level() if self.instance.track_stock else None
        obj = super().save_existing(form, obj, commit=commit)
        if level is not None:
            self.counts.append((obj, level))
        self._remember_choice(form, obj)
        return obj

    def save_new(self, form, commit=True):
        level = form.counted_level() if self.instance.track_stock else None
        obj = super().save_new(form, commit=commit)
        if level:
            self.counts.append((obj, level))
        self._remember_choice(form, obj)
        return obj


class StockVariantForm(StockSeenMixin, forms.ModelForm):
    class Meta:
        model = MenuItemVariant
        fields = ("name", "price", "is_available", "sort_order", "stock_quantity", "stock_choice")


class MenuItemPhotoInline(SectionInlineMixin, TabularInline):
    admin_section = AdminSection.MENU
    tab = True  # a page tab next to the item (admin step 4, PQ-050)
    model = MenuItemPhoto
    fields = ("image", "sort_order")
    extra = 0


class MenuItemAttributeInline(TranslatedInlineMixin, SectionInlineMixin, TabularInline):
    admin_section = AdminSection.MENU
    tab = True  # a page tab next to the item (admin step 4, PQ-050)
    model = MenuItemAttribute
    fields = ("name", "value", "sort_order")
    extra = 0


class MenuItemVariantInline(PosterRowsInlineMixin, TranslatedInlineMixin, SectionInlineMixin,
                            TabularInline):
    """Variants with their own price (module «Варианты и добавки»)."""

    admin_section = AdminSection.MENU
    model = MenuItemVariant
    fields = ("name", "price", "is_available", "sort_order")
    formset = KeepStockLinkFormSet
    extra = 0


class MenuItemVariantStockInline(MenuItemVariantInline):
    """The same with each variant's level (module «Остатки»)."""

    fields = ("name", "price", "is_available", "sort_order", "stock_quantity", "stock_choice",
              "stock_seen")
    form = StockVariantForm
    formset = StockVariantFormSet

    def get_formset(self, request, obj=None, **kwargs):
        formset = super().get_formset(request, obj, **kwargs)
        page = self.admin_site._registry[self.parent_model]
        partner_id = obj.partner_id if obj is not None else page.get_partner_scope_id(request)
        formset.form.base_fields["stock_choice"] = stock_choice_field(partner_id)
        return formset


SHOWCASE_FIELDS = (
    "portion", "portion_unit", "old_price", "badges", "custom_badges", "sku", "barcode",
)
STOCK_FIELDS = ("track_stock", "stock_quantity", "stock_choice", "stock_seen")


def module_on_for(admin_page, request, field: str) -> bool:
    """A module's part of a page while the venue's module is on (platform
    admins see it always)."""

    return admin_page.module_on(request, field)


class StockStateFilter(admin.SimpleListFilter):
    """«Остаток» on the item list while stock is on; the start page links
    here (admin step 2, PQ-050)."""

    title = _lazy("Остаток")
    parameter_name = "stock"

    def __init__(self, request, params, model, model_admin):
        self.model_admin = model_admin
        super().__init__(request, params, model, model_admin)

    def lookups(self, request, model_admin):
        return (
            (stock_levels.OUT, _lazy("Нет в наличии")),
            (stock_levels.LOW, _lazy("Осталось мало")),
            (stock_levels.BELOW_ZERO, _lazy("Ниже нуля")),
        )

    def queryset(self, request, queryset):
        if self.value() is None:
            return queryset
        partner_id = self.model_admin.get_partner_scope_id(request)
        variants = partner_id is None or options_on(partner_id)
        return stock_levels.items_in_stock_state(queryset, self.value(), variants=variants)


def import_report(report: dict) -> str:
    """What a loaded menu file did, in one line (PQ-065)."""

    return _(
        "Меню загружено: новых позиций — {added}, изменено — {changed}, без изменений — "
        "{unchanged}, новых категорий — {categories}, новых вариантов — {variants}, "
        "пропущено позиций Poster — {skipped}.",
        added=report.get("added", 0), changed=report.get("changed", 0),
        unchanged=report.get("unchanged", 0), categories=report.get("categories", 0),
        variants=report.get("variants", 0), skipped=report.get("skipped", 0),
    )


AVAILABILITY_TOGGLE = "availability"
# «Где продаётся»: a way to order the venue has not switched on is not asked
# about (admin step 4, PQ-050); its mark keeps its value.
CHANNEL_MODULES = {
    "available_at_table": "module_tables_enabled",
    "available_for_pickup": "module_pickup_enabled",
    "available_for_delivery": "module_delivery_enabled",
    "available_for_shipping": "module_shipping_enabled",
}


@admin.register(MenuItem)
class MenuItemAdmin(PosterFieldsMixin, ObjectActionsMixin, TranslatedAdminMixin, VenueFormMixin,
                    ScopedAdminMixin):
    admin_section = AdminSection.MENU
    form = MenuItemForm
    list_before_template = "admin/botera/row_actions.html"
    change_list_template = "admin/menu/menuitem/change_list.html"
    list_display = (
        "public_id",
        "name",
        "partner",
        "category",
        "price",
        "item_type",
        "is_available",
        "available_at_table",
        "available_for_pickup",
    )
    list_filter = (
        "partner",
        "item_type",
        "is_available",
        "available_at_table",
        "available_for_pickup",
    )
    search_fields = ("public_id", "name", "sku", "barcode", "category__name", "partner__name")
    filter_horizontal = ()
    fieldsets = (
        (None, {"fields": ("partner", "category", "name", "description",
                           ("price", "item_type"), "image", "image_url",
                           ("is_available", "sort_order"))}),
        (_lazy("Где продаётся"), {"classes": ["tab"], "fields": (
            "available_at_table", "available_for_pickup", "available_for_delivery",
            "available_for_shipping",
        )}),
        (_lazy("Витрина"), {
            "classes": ["tab"],
            "description": _lazy(
                "Порция, старая цена, метки, артикул; ниже — ещё фото и характеристики."
            ),
            "fields": SHOWCASE_FIELDS,
        }),
        (_lazy("Остатки"), {
            "classes": ["tab"],
            "description": _lazy(
                "Остаток уменьшается, когда гость оформляет заказ и при быстрой продаже; "
                "отмена заказа возвращает товар. Новое число здесь — пересчёт, он попадает "
                "в «Движение остатков». У позиции с вариантами остаток — у каждого варианта."
            ),
            "fields": STOCK_FIELDS,
        }),
    )

    def showcase_on_for(self, request) -> bool:
        return module_on_for(self, request, "module_showcase_enabled")

    # The stop list in one press (admin step 3, PQ-050): the item leaves the
    # guests' menu («В наличии» off) and comes back the same way.
    @staticmethod
    def _availability_action(obj) -> ObjectAction:
        if obj.is_available:
            return ObjectAction(AVAILABILITY_TOGGLE, _("В стоп-лист"), "block")
        return ObjectAction(AVAILABILITY_TOGGLE, _("Вернуть в меню"), "undo", style="primary")

    def get_object_actions(self, request, obj):
        return [self._availability_action(obj)]

    def run_object_action(self, request, obj, code, data):
        obj.is_available = not obj.is_available
        obj.save(update_fields=["is_available", "updated_at"])
        if obj.is_available:
            return _("«{name}» снова в меню гостей.", name=obj.name)
        return _("«{name}» убрана из меню гостей.", name=obj.name)

    # --- the menu from a file and back (PQ-065, owner 2026-12-11) ---

    def get_urls(self):
        return [
            path("import/", self.admin_site.admin_view(self.import_view),
                 name="menu_menuitem_import"),
            path("import/<uuid:pk>/", self.admin_site.admin_view(self.import_preview_view),
                 name="menu_menuitem_import_preview"),
            path("export/<str:kind>/", self.admin_site.admin_view(self.export_view),
                 name="menu_menuitem_export"),
            *super().get_urls(),
        ]

    def may_import(self, request) -> bool:
        return self.has_add_permission(request) and self.has_change_permission(request)

    def changelist_view(self, request, extra_context=None):
        extra_context = dict(extra_context or {})
        if self.may_import(request):
            extra_context["menu_import_url"] = reverse("admin:menu_menuitem_import")
        return super().changelist_view(request, extra_context)

    def _import_venue(self, request) -> Partner:
        """The venue whose menu is loaded or given: the platform picks one."""

        if not self.may_import(request):
            raise PermissionDenied
        if self.is_platform_admin(request):
            chosen = request.POST.get("partner") or request.GET.get("partner") or None
            try:
                venue = (Partner.objects.filter(id=chosen).first() if chosen
                         else Partner.objects.order_by("name").first())
            except (ValueError, ValidationError):
                venue = None
        else:
            venue = Partner.objects.filter(id=self.get_partner_scope_id(request)).first()
        if venue is None:
            raise PermissionDenied
        return venue

    def _import_page(self, request, venue, **context):
        return TemplateResponse(request, "admin/menu/menu_import.html", {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": _("Меню из файла"),
            "venue": venue,
            "venues": (Partner.objects.order_by("name")
                       if self.is_platform_admin(request) else None),
            "poster_only": menu_import.poster_only(venue.id),
            "exports": [
                (_("Скачать меню (Excel)"),
                 self._venue_url(request, "admin:menu_menuitem_export", venue, XLSX)),
                (_("Скачать меню (CSV)"),
                 self._venue_url(request, "admin:menu_menuitem_export", venue, CSV)),
            ],
            "upload_url": self._venue_url(request, "admin:menu_menuitem_import", venue),
            **context,
        })

    def _venue_url(self, request, name, venue, *args) -> str:
        url = reverse(name, args=args)
        return f"{url}?partner={venue.id}" if self.is_platform_admin(request) else url

    def import_view(self, request):
        venue = self._import_venue(request)
        error = ""
        if request.method == "POST":
            upload = request.FILES.get("file")
            if upload is None:
                error = _("Выберите файл.")
            else:
                try:
                    made = menu_import.upload(
                        partner_id=venue.id, user=request.user, file_name=upload.name,
                        content=upload.read(MAX_BYTES + 1),
                    )
                except menu_import.MenuImportError as exc:
                    error = exc.message
                else:
                    return redirect("admin:menu_menuitem_import_preview", pk=made.pk)
        return self._import_page(request, venue, error=error)

    def _venue_import(self, request, pk) -> MenuImport:
        if not self.may_import(request):
            raise PermissionDenied
        made = MenuImport.objects.filter(pk=pk).first()
        if made is None or (not self.is_platform_admin(request)
                            and str(made.partner_id) != str(self.get_partner_scope_id(request))):
            raise Http404
        return made

    def import_preview_view(self, request, pk):
        made = self._venue_import(request, pk)
        error, problems = "", []
        if request.method == "POST" and made.status == MenuImport.Status.PREVIEW:
            try:
                report = menu_import.apply_import(import_id=made.pk, user=request.user)
            except menu_import.MenuImportError as exc:
                error, problems = exc.message, exc.problems
            else:
                self.message_user(request, import_report(report), messages.SUCCESS)
                return redirect("admin:menu_menuitem_changelist")
        made.refresh_from_db()
        plan = None
        if made.status == MenuImport.Status.PREVIEW:
            try:
                plan = menu_import.preview(made)
            except MenuFileError as exc:
                error = str(exc)
        return self._import_page(
            request, made.partner, made=made, plan=plan, error=error,
            problems=problems or (sorted(plan.errors, key=lambda item: item.row) if plan else []),
            warnings=sorted(plan.warnings, key=lambda item: item.row) if plan else [],
            added=plan.added[:menu_import.SHOWN_ROWS] if plan else [],
            changed=plan.changed[:menu_import.SHOWN_ROWS] if plan else [],
            summary=plan.summary() if plan else made.report,
            report=import_report(made.report) if made.report else "",
        )

    def export_view(self, request, kind):
        if kind not in (XLSX, CSV):
            raise Http404
        venue = self._import_venue(request)
        content = menu_import.export_menu(venue.id, kind)
        response = HttpResponse(content, content_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            if kind == XLSX else "text/csv; charset=utf-8"
        ))
        response["Content-Disposition"] = f'attachment; filename="menu.{kind}"'
        return response

    def _channels_off(self, request) -> tuple[str, ...]:
        return tuple(
            field for field, module in CHANNEL_MODULES.items()
            if not module_on_for(self, request, module)
        )

    def _poster_on(self, request) -> bool:
        partner_id = self.get_partner_scope_id(request)
        return partner_id is not None and poster_menu_on(partner_id)

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        return with_poster_mark(queryset) if self._poster_on(request) else queryset

    def get_list_display(self, request):
        off = self._channels_off(request)
        list_display = tuple(
            column for column in super().get_list_display(request) if column not in off
        )
        at = list_display.index("name") + 1 if "name" in list_display else len(list_display)
        if self._poster_on(request):
            # Which rows go to the register (PQ-058); the rest is Botera's own.
            list_display = (*list_display[:at], "poster_source", *list_display[at:])
        if self.has_change_permission(request):
            # Next to the name: on a tablet the end of a wide row is off screen.
            return (*list_display[:at], "availability_button", *list_display[at:])
        return list_display

    @admin.display(description=_lazy("Из Poster"), boolean=True)
    def poster_source(self, obj):
        return bool(getattr(obj, "from_poster", False))

    @admin.display(description=_lazy("Стоп-лист"))
    def availability_button(self, obj):
        return self.object_action_button(obj, self._availability_action(obj))

    def stock_on_for(self, request) -> bool:
        return module_on_for(self, request, "module_stock_enabled")

    def get_list_filter(self, request):
        off = self._channels_off(request)
        list_filter = tuple(
            entry for entry in super().get_list_filter(request) if entry not in off
        )
        if not self.stock_on_for(request):
            return list_filter
        return (*list_filter, StockStateFilter)

    def _parts_off(self, request) -> list[tuple]:
        """The modules' parts of the page that are off for this venue."""

        off = []
        if not self.showcase_on_for(request):
            off.append(SHOWCASE_FIELDS)
        if not self.stock_on_for(request):
            off.append(STOCK_FIELDS)
        return off

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        if not self.stock_on_for(request):
            # The level is the form's own field: drop it with the module.
            for name in ("stock_quantity", "stock_seen", "stock_choice"):
                form.base_fields.pop(name, None)
        elif "stock_choice" in form.base_fields:
            partner_id = obj.partner_id if obj is not None else self.get_partner_scope_id(request)
            form.base_fields["stock_choice"] = stock_choice_field(partner_id)
        return form

    def get_exclude(self, request, obj=None):
        exclude = list(super().get_exclude(request, obj) or ())
        for fields in (*self._parts_off(request), self._channels_off(request)):
            exclude += [name for name in fields if name not in exclude]
        return tuple(exclude) or None

    def get_fieldsets(self, request, obj=None):
        fieldsets = list(super().get_fieldsets(request, obj))
        if poster_recipe(obj):
            # Poster's tech card, read only (warehouse step 7).
            fieldsets.append((_lazy("Техкарта Poster"), {
                "classes": ["tab"], "fields": ("poster_recipe_view",),
            }))
        if self.is_platform_admin(request):
            off = self._parts_off(request)
            return [(name, options) for name, options in fieldsets
                    if tuple(options.get("fields", ())) not in off]
        return [(name, options) for name, options in fieldsets if options.get("fields")]

    def get_readonly_fields(self, request, obj=None):
        return [*super().get_readonly_fields(request, obj), "poster_recipe_view"]

    @admin.display(description=_lazy("Техкарта Poster"))
    def poster_recipe_view(self, obj):
        """What one portion takes in Poster and its cost there; Poster keeps
        it, Botera only reads (owner 2026-12-11)."""

        recipe = poster_recipe(obj)
        if not recipe:
            return "—"
        lines = [
            _("{name} — {netto} {unit} (полуфабрикат)", name=line.get("name"),
              netto=line.get("netto"), unit=line.get("unit"))
            if line.get("prepack") else
            _("{name} — {netto} {unit}", name=line.get("name"), netto=line.get("netto"),
              unit=line.get("unit"))
            for line in recipe
        ]
        cost = sum((Decimal(str(line.get("cost") or 0)) for line in recipe), Decimal(0)) / 100
        lines.append(_("Себестоимость по Poster: {cost} грн", cost=cost.quantize(Decimal("0.01"))))
        return format_html_join(mark_safe("<br>"), "{}", ((line,) for line in lines))

    def get_inlines(self, request, obj):
        inlines = []
        if module_on_for(self, request, "module_options_enabled"):
            inlines.append(
                MenuItemVariantStockInline if self.stock_on_for(request) else MenuItemVariantInline
            )
        if self.showcase_on_for(request):
            inlines += [MenuItemPhotoInline, MenuItemAttributeInline]
        return inlines

    def save_model(self, request, obj, form, change):
        # The level is changed by a count only (catalog step 3), after the
        # page is saved; the page never writes the stock link (warehouse step 1).
        if change:
            obj.save(update_fields=_without_stock(obj))
        else:
            super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        if form.instance.track_stock:
            # Items, then variants in id order, as orders lock them.
            list(
                MenuItemVariant.objects.select_for_update(no_key=True)
                .filter(item=form.instance).order_by("id").values_list("id", flat=True)
            )
        super().save_related(request, form, formsets, change)
        item = form.instance
        if item.track_stock and self.stock_on_for(request):
            # What each row sells (step 2), then every counted row has its
            # stock item (step 1).
            changed, stock = form.chosen_stock()
            if changed:
                choose_stock_item(item=item, stock_item=stock)
            for formset in formsets:
                for variant, chosen in getattr(formset, "choices", ()):
                    choose_stock_item(item=item, variant=variant, stock_item=chosen)
            ensure_stock_items(item)
            level = form.counted_level()
            if level is not None:
                count_stock(item=item, variant=None, quantity=level, actor=request.user)
        for formset in formsets:
            for variant, level in getattr(formset, "counts", ()):
                count_stock(item=item, variant=variant, quantity=level, actor=request.user)


@admin.register(StockMovement)
class StockMovementAdmin(ScopedAdminMixin):
    """«Движение остатков»: what took or gave back stock, read only (catalog
    step 3). A count is made on the item's page; receipts, write-offs and
    inventories are documents of «Склад» (warehouse step 1, PQ-064)."""

    admin_section = AdminSection.WAREHOUSE
    allow_partner_add = False
    allow_partner_delete = False
    list_display = (
        "created_at", "stock_item", "delta", "balance_after", "reason", "source_label",
        "actor", "partner",
    )
    list_filter = ("partner", "reason")
    search_fields = ("stock_item__name", "item__name", "variant__name", "source_id")
    readonly_fields = (
        "stock_item", "item", "variant", "delta", "balance_after", "reason", "source_type",
        "source_id", "actor", "created_at",
    )
    fields = readonly_fields

    @admin.display(description=_lazy("Источник"))
    def source_label(self, obj):
        return f"{obj.source_type} {obj.source_id}".strip()

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# --- «Склад» (warehouse step 1, PQ-064) --------------------------------------


class StockItemStateFilter(admin.SimpleListFilter):
    """«Остаток» of the venue's goods: out, low (up to each one's own
    «осталось мало», warehouse step 2) or below zero."""

    title = _lazy("Остаток")
    parameter_name = "left"

    def lookups(self, request, model_admin):
        return (
            (stock_levels.OUT, _lazy("Нет в наличии")),
            (stock_levels.LOW, _lazy("Осталось мало")),
            (stock_levels.BELOW_ZERO, _lazy("Ниже нуля")),
        )

    def queryset(self, request, queryset):
        if self.value() == stock_levels.OUT:
            return queryset.filter(quantity__lte=0)
        if self.value() == stock_levels.LOW:
            return queryset.filter(quantity__gt=0, quantity__lte=F("low_level"))
        if self.value() == stock_levels.BELOW_ZERO:
            return queryset.filter(quantity__lt=0)
        return queryset


@admin.register(StockItem)
class StockItemAdmin(VenueFormMixin, ScopedAdminMixin):
    """«Товары и ингредиенты»: what is kept in stock. What is left and its
    cost change only by documents, orders and counts. The stock item made
    for a menu row keeps the row's name; one sold by menu rows stays in
    pieces. «Осталось мало» is each one's own (step 2)."""

    admin_section = AdminSection.WAREHOUSE
    list_display = ("name", "unit", "left", "low_level", "cost", "price", "menu_row",
                    "semi_finished", "partner")
    list_filter = ("partner", StockItemStateFilter, "unit")
    search_fields = ("name",)
    fields = ("partner", "name", "unit", "low_level", "price", "left", "cost", "menu_row")
    readonly_fields = ("left", "cost", "menu_row")

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related(
            "menu_items", "menu_variants__item", "recipes"
        )

    def get_readonly_fields(self, request, obj=None):
        readonly = tuple(super().get_readonly_fields(request, obj))
        if obj is not None and obj.menu_named:
            readonly = (*readonly, "name")
        if obj is not None and self._menu_rows(obj):
            readonly = (*readonly, "unit")
        return readonly

    @staticmethod
    def _menu_rows(obj) -> list[str]:
        return [item.name for item in obj.menu_items.all()] + [
            f"{variant.item.name}, {variant.name}" for variant in obj.menu_variants.all()
        ]

    @admin.display(description=_lazy("Остаток"), ordering="quantity")
    def left(self, obj):
        return f"{shown(obj.quantity)} {obj.get_unit_display()}"

    @admin.display(description=_lazy("Позиция меню"))
    def menu_row(self, obj):
        return "; ".join(self._menu_rows(obj)) or "—"

    @admin.display(description=_lazy("Полуфабрикат"), boolean=True)
    def semi_finished(self, obj):
        # Step 5: a stock item with its own card is made in «Приготовлениях».
        return bool(obj.recipes.all())


class StockLineInline(SectionInlineMixin, TabularInline):
    """The lines of a draft; a posted document shows them read only."""

    admin_section = AdminSection.WAREHOUSE
    model = StockDocumentLine
    fk_name = "document"
    extra = 1
    fields = ("stock_item", "quantity")

    def _draft(self, obj) -> bool:
        return obj is None or obj.status == StockDocument.Status.DRAFT

    def has_add_permission(self, request, obj=None):
        return self._draft(obj) and super().has_add_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        return self._draft(obj) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return self._draft(obj) and super().has_delete_permission(request, obj)

    def get_readonly_fields(self, request, obj=None):
        if self._draft(obj):
            return super().get_readonly_fields(request, obj)
        return self.fields

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "stock_item":
            page = self.admin_site._registry[self.parent_model]
            kwargs["queryset"] = page._scoped_related_queryset(
                request=request, queryset=StockItem.objects.all()
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class ReceiptLineInline(StockLineInline):
    fields = ("stock_item", "quantity", "price")


class InventoryLineInline(StockLineInline):
    fields = ("stock_item", "quantity", "expected")
    readonly_fields = ("expected",)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "quantity":
            field.label = _("Фактически")
        return field


POST_DOCUMENT = "post"


class StockDocumentAdmin(ObjectActionsMixin, VenueFormMixin, ScopedAdminMixin):
    """A receipt, write-off or inventory: a draft, then «Провести» once
    (``apps/menu/warehouse.py:post_document``); a posted one is read only and
    stays — a mistake is put right by a new document."""

    admin_section = AdminSection.WAREHOUSE
    list_display = ("created_at", "status", "about", "lines_count", "posted_at", "partner")
    list_filter = ("partner", "status")
    readonly_fields = ("status", "posted_at", "posted_by")
    head_fields: tuple[str, ...] = ()
    object_action_errors = (WarehouseError,)

    def get_fields(self, request, obj=None):
        return ("partner", *self.head_fields, "comment", "status", "posted_at", "posted_by")

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(lines_total=Count("lines"))

    @admin.display(description=_lazy("Строк"), ordering="lines_total")
    def lines_count(self, obj):
        return obj.lines_total

    @admin.display(description=_lazy("Документ"))
    def about(self, obj):
        return obj.supplier or obj.get_reason_display() or obj.comment[:60]

    def _posted(self, obj) -> bool:
        return obj is not None and obj.status != StockDocument.Status.DRAFT

    def has_change_permission(self, request, obj=None):
        return not self._posted(obj) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return not self._posted(obj) and super().has_delete_permission(request, obj)

    def save_model(self, request, obj, form, change):
        if change:
            # «Провести» may have won the race: a posted document stays as it was.
            locked = StockDocument.objects.select_for_update(no_key=True).get(pk=obj.pk)
            if locked.status != StockDocument.Status.DRAFT:
                raise PermissionDenied(_("Документ уже проведён."))
        super().save_model(request, obj, form, change)

    def get_object_actions(self, request, obj):
        if self._posted(obj):
            return []
        return [ObjectAction(
            POST_DOCUMENT, _("Провести"), "task_alt", style="primary",
            confirm=_("Провести документ? Остатки изменятся, документ станет только "
                      "для чтения."),
        )]

    def run_object_action(self, request, obj, code, data):
        post_document(document_id=obj.pk, actor=request.user)
        return _("Документ проведён, остатки изменились.")


@admin.register(StockReceipt)
class StockReceiptAdmin(StockDocumentAdmin):
    head_fields = ("supplier",)
    search_fields = ("supplier", "comment", "lines__stock_item__name")
    inlines = [ReceiptLineInline]


@admin.register(StockWriteOff)
class StockWriteOffAdmin(StockDocumentAdmin):
    head_fields = ("reason",)
    list_filter = ("partner", "status", "reason")
    search_fields = ("comment", "lines__stock_item__name")
    inlines = [StockLineInline]

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        if "reason" in form.base_fields:
            form.base_fields["reason"].required = True
        return form


@admin.register(StockInventory)
class StockInventoryAdmin(StockDocumentAdmin):
    search_fields = ("comment", "lines__stock_item__name")
    inlines = [InventoryLineInline]


class ProductionLineInline(StockLineInline):
    """Only the venue's semi-finished goods: the stock items with a card."""

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        field = super().formfield_for_foreignkey(db_field, request, **kwargs)
        if db_field.name == "stock_item":
            field.queryset = field.queryset.filter(recipes__isnull=False)
        return field

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "quantity":
            field.label = _("Сколько приготовили")
        elif db_field.name == "stock_item":
            field.label = _("Полуфабрикат")
        return field


@admin.register(StockProduction)
class StockProductionAdmin(StockDocumentAdmin):
    """«Приготовления» (warehouse step 5): semi-finished goods made in
    advance; posting writes off what they are made of by their cards."""

    search_fields = ("comment", "lines__stock_item__name")
    inlines = [ProductionLineInline]


# --- «Техкарты» (warehouse step 3, PQ-064) -----------------------------------


class TechCardLineFormSet(BaseInlineFormSet):
    """A semi-finished one is never made of itself (step 5)."""

    def clean(self):
        super().clean()
        for form in self.forms:
            data = getattr(form, "cleaned_data", None) or {}
            if data.get("DELETE") or data.get("stock_item") is None:
                continue
            try:
                check_ingredient(self.instance, data["stock_item"])
            except TechCardError as error:
                form.add_error("stock_item", str(error))


class TechCardLineInline(SectionInlineMixin, TabularInline):
    admin_section = AdminSection.MENU
    model = TechCardLine
    formset = TechCardLineFormSet
    fields = ("stock_item", "amount", "sort_order")
    extra = 1

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "stock_item":
            page = self.admin_site._registry[self.parent_model]
            kwargs["queryset"] = page._scoped_related_queryset(
                request=request, queryset=StockItem.objects.all()
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class TechCardForm(forms.ModelForm):
    class Meta:
        model = TechCard
        fields = ("partner", "item", "variant", "modifier", "product", "output", "comment")

    def clean(self):
        data = super().clean()
        item, variant, modifier, product = (
            data.get(name) for name in ("item", "variant", "modifier", "product")
        )
        if variant is not None:
            if item is not None and item != variant.item:
                raise forms.ValidationError(_("Вариант — другой позиции."))
            data["item"] = self.instance.item = variant.item
        targets = [target for target in (data.get("item"), modifier, product) if target]
        if len(targets) > 1:
            raise forms.ValidationError(_(
                "Техкарта — для позиции или варианта, для добавки или для полуфабриката: "
                "выберите что-то одно."
            ))
        if not targets:
            raise forms.ValidationError(_("Выберите позицию, вариант, добавку или полуфабрикат."))
        if product is None:
            data["output"] = self.instance.output = None
        elif data.get("output") is None:
            self.add_error("output", _("Укажите выход партии — сколько полуфабриката "
                                       "получается из этого состава."))
        elif product.unit == StockItem.Unit.PIECE and data["output"] != int(data["output"]):
            self.add_error("output", _("«{name}» считается в штуках — без дробей.",
                                       name=product.name))
        return data


@admin.register(TechCard)
class TechCardAdmin(VenueFormMixin, ScopedAdminMixin):
    """«Техкарты»: what a portion is made of and what it costs (module
    «Техкарты»). A variant's own card replaces the item's; an add-on's is
    added to the portion (``apps/menu/tech_cards.py``)."""

    admin_section = AdminSection.MENU
    form = TechCardForm
    list_display = ("target", "lines_count", "cost", "price", "markup", "partner")
    list_filter = ("partner",)
    search_fields = ("item__name", "variant__name", "modifier__name", "product__name")
    fields = ("partner", "item", "variant", "modifier", "product", "output", "comment",
              "costing_view")
    readonly_fields = ("costing_view",)
    inlines = [TechCardLineInline]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(
            "item", "variant__item", "modifier__group", "product"
        ).annotate(lines_total=Count("lines"))

    def _costing(self, obj):
        cached = getattr(obj, "_costing", None)
        if cached is None:
            stock_on = stock_levels.stock_on(obj.partner_id)
            cached = obj._costing = (
                batch_costing(obj, stock_on=stock_on) if obj.product_id
                else card_costing(obj, stock_on=stock_on)
            )
        return cached

    @admin.display(description=_lazy("Для чего"))
    def target(self, obj):
        return obj.product or obj.modifier or obj.variant or obj.item

    @admin.display(description=_lazy("Ингредиентов"), ordering="lines_total")
    def lines_count(self, obj):
        return obj.lines_total

    @admin.display(description=_lazy("Себестоимость"))
    def cost(self, obj):
        return self._costing(obj).cost

    @admin.display(description=_lazy("Цена"))
    def price(self, obj):
        return "—" if obj.product_id else self._costing(obj).price

    @admin.display(description=_lazy("Наценка"))
    def markup(self, obj):
        markup = None if obj.product_id else self._costing(obj).markup
        return "—" if markup is None else f"{markup}%"

    @admin.display(description=_lazy("Себестоимость и наценка"))
    def costing_view(self, obj):
        if obj is None or obj.pk is None:
            return _("Сохраните техкарту — здесь появится себестоимость порции.")
        if obj.product_id:
            batch = self._costing(obj)
            return _(
                "Себестоимость партии {cost}, выход {output} {unit}, единица {each}.",
                cost=batch.cost, output=shown(batch.output),
                unit=obj.product.get_unit_display(), each=batch.unit,
            )
        costing = self._costing(obj)
        share = "—" if costing.cost_share is None else f"{costing.cost_share}%"
        return _(
            "Себестоимость {cost}, цена {price}, наценка {markup}, доля себестоимости в "
            "цене {share}.", cost=costing.cost, price=costing.price, markup=self.markup(obj),
            share=share,
        )


class ModifierInline(PosterRowsInlineMixin, TranslatedInlineMixin, SectionInlineMixin,
                     TabularInline):
    admin_section = AdminSection.MENU
    model = Modifier
    fields = ("name", "price", "is_available", "sort_order")
    extra = 1


@admin.register(ModifierGroup)
class ModifierGroupAdmin(PosterFieldsMixin, TranslatedAdminMixin, VenueFormMixin,
                         ScopedAdminMixin):
    """Add-ons set once and attached to items or whole categories (module
    «Варианты и добавки»; guests see them while it is on)."""

    admin_section = AdminSection.MENU
    list_display = ("name", "partner", "min_choices", "max_choices", "is_active", "sort_order")
    list_filter = ("partner", "is_active")
    search_fields = ("name",)
    filter_horizontal = ("categories", "items")
    inlines = [ModifierInline]
    fieldsets = (
        (None, {
            "description": _lazy(
                "Гость выбирает добавки, пока включён модуль «Варианты и добавки». "
                "Группа без добавок в наличии не показывается."
            ),
            "fields": ("partner", "name", "min_choices", "max_choices", "is_active",
                       "sort_order"),
        }),
        (_lazy("К чему предлагать"), {
            "description": _lazy(
                "Категория — для всех её позиций и подкатегорий; позиции — по одной."
            ),
            "fields": ("categories", "items"),
        }),
    )

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        field = super().formfield_for_manytomany(db_field, request, **kwargs)
        if not self.is_platform_admin(request):
            # One venue: its name before every row says nothing.
            if db_field.name == "categories":
                field.label_from_instance = lambda category: category.full_name
            elif db_field.name == "items":
                field.label_from_instance = (
                    lambda item: f"{item.name} · {item.category.full_name}"
                )
                field.queryset = field.queryset.select_related("category__parent")
        return field
