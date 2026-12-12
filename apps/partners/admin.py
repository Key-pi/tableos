from urllib.parse import urlencode

from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.forms.models import BaseInlineFormSet
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from unfold.admin import StackedInline, TabularInline

from apps.analytics.selectors import network_summary
from apps.notifications.services import notify_owners_about_transfer_details_change
from apps.partners.bot_texts import GROUP_LABELS, editable_texts
from apps.partners.forms import (
    BotInstanceAdminForm,
    BotTextForm,
    PartnerBotSettingsForm,
    _short,
)
from apps.partners.languages import enabled_languages, text_overrides
from apps.partners.models import (
    BotInstance,
    BotText,
    DeliveryZone,
    Network,
    OpeningHours,
    Partner,
    PartnerBotSettings,
    text_key,
)
from apps.partners.networks import admin_partner_ids, owns_partner
from apps.users.constants import AdminSection
from core.admin_mixins import BoteraModelAdmin, ScopedAdminMixin, SectionInlineMixin
from core.i18n import LANGUAGE_NAMES, _, texts
from core.i18n import gettext_lazy as _lazy


class OpeningHoursInline(TabularInline):
    """Venue hours in the venue timezone; closing before opening = past midnight.

    No rows means always open. Pickup orders are accepted only within hours.
    """

    model = OpeningHours
    extra = 0
    fields = ("scope", "weekday", "opens_at", "closes_at")
    verbose_name = _lazy("Интервал работы")
    verbose_name_plural = (
        _lazy(
            "Часы работы (время заведения; закрытие раньше открытия — после полуночи; пусто — "
            "всегда открыто)",
        )
    )


# Bot settings by what the owner sets up (admin step 4, PQ-050): a tab per
# way to order and per part of the product. The settings of a module show
# while its switch is on (``BOT_SETTINGS_SHOWN_WHEN``); switching it on shows
# them at once, before saving. What is saved does not depend on what is shown.
BOT_SETTINGS_GROUPS = (
    (_lazy("Каталог"), _lazy(
        "Меню и то, что к нему добавляется. Витрина, варианты с добавками и остатки "
        "требуют меню. Профиль гостя и бонусы работают всегда.",
    ), (
        "module_menu_enabled",
        "module_showcase_enabled",
        "module_options_enabled",
        "module_stock_enabled",
        "module_tech_cards_enabled",
        "tech_cards_hide_short",
        "allow_menu_without_session",
        "max_menu_items_per_category_message",
    )),
    (_lazy("Заказы"), _lazy(
        "Корзина требует меню и заказы. Счета требуют заказы; запрос счёта гостем "
        "работает только при включённых столах. Быстрые продажи требуют меню.",
    ), (
        "module_orders_enabled",
        "module_cart_enabled",
        "module_billing_enabled",
        "module_quick_sale_enabled",
        "module_reports_enabled",
    )),
    (_lazy("За столом"), _lazy(
        "Гость сканирует QR-код стола и заказывает с места. Столы и их QR-коды — в "
        "разделе «Столы». Вызов персонала требует столы.",
    ), (
        "module_tables_enabled",
        "auto_close_table_session_after_payment",
        "table_session_idle_minutes",
        "module_floor_plan_enabled",
        "module_table_orders_enabled",
        "module_reservations_enabled",
        ("reservation_confirm_guest", "reservation_reminder_minutes"),
        "module_staff_call_enabled",
        ("staff_call_waiter_enabled", "staff_call_bartender_enabled",
         "staff_call_hookah_enabled"),
    )),
    (_lazy("Самовывоз"), _lazy(
        "Гость заказывает заранее и забирает сам. Включите хотя бы один способ оплаты; "
        "если включены оба, гость выбирает. Время — «Как можно скорее» или выбранное "
        "гостем в часах самовывоза (раздел «Часы работы»).",
    ), (
        "module_pickup_enabled",
        ("pickup_pay_transfer", "pickup_pay_on_receipt"),
        "pickup_time_choice",
        ("pickup_time_step", "pickup_lead_minutes", "pickup_days_ahead"),
        "pickup_when_closed",
    )),
    (_lazy("Доставка"), _lazy(
        "Заказ везёт курьер. Включите хотя бы один способ оплаты; если включены оба, "
        "гость выбирает. Время — «Как можно скорее» или выбранное гостем в часах "
        "доставки (раздел «Часы работы»).",
    ), (
        "module_delivery_enabled",
        ("delivery_pay_transfer", "delivery_pay_on_receipt"),
        "delivery_zones_enabled",
        "delivery_origin",
        "delivery_fee",
        "delivery_free_from",
        "delivery_min_order",
        "delivery_time_choice",
        ("delivery_time_step", "delivery_lead_minutes", "delivery_days_ahead"),
        "delivery_when_closed",
    )),
    (_lazy("Почта"), _lazy(
        "Отправка почтой: гость выбирает службу и способ оплаты пересылки из "
        "включённых. Без номера ТТН заказ не станет «отправлен».",
    ), (
        "module_shipping_enabled",
        ("shipping_nova_poshta", "shipping_ukrposhta", "shipping_meest"),
        ("shipping_pay_transfer", "shipping_pay_on_receipt"),
        ("shipping_cost_carrier", "shipping_cost_fixed"),
        "shipping_fee",
        "shipping_free_from",
        "shipping_min_order",
    )),
    (_lazy("Перевод"), _lazy(
        "Оплата переводом заранее — для самовывоза, доставки и почты. Гость видит эти "
        "реквизиты при оформлении; менять их может только владелец.",
    ), (
        "transfer_payment_details",
        ("remote_unpaid_orders_limit", "transfer_wait_minutes"),
    )),
    (_lazy("Экраны"), _lazy(
        "Mini App открывается внутри Telegram: меню и корзина для гостя, рабочий экран "
        "для персонала. Экран кухни и бара требует заказы; сами экраны — в разделе "
        "«Экраны кухни и бара».",
    ), (
        "module_webapp_enabled",
        "brand_color",
        "brand_logo",
        "module_staff_screen_enabled",
        "module_kitchen_screen_enabled",
    )),
    (_lazy("Персонал"), _lazy(
        "Смены сотрудников: график ставят владелец и менеджер в «Персонал» → «График "
        "смен».",
    ), (
        "module_staff_schedule_enabled",
        "late_after_minutes",
        "waiters_by_tables",
    )),
    (_lazy("Языки и бот"), _lazy(
        "Гость видит язык своего Telegram, если он включён, иначе основной, и "
        "может переключить язык в «Мой профиль». Кнопки и сообщения бота на "
        "каждом языке меняются в разделе «Тексты бота».",
    ), (
        "default_language",
        ("language_uk", "language_ru", "language_en"),
        "duplicate_request_cooldown_seconds",
        "extra_config",
    )),
)
BOT_SETTINGS_SHOWN_WHEN = {
    # Module switches themselves are always shown (PQ-033).
    "auto_close_table_session_after_payment": ("module_tables_enabled",),
    "tech_cards_hide_short": ("module_stock_enabled", "module_tech_cards_enabled"),
    "late_after_minutes": ("module_staff_schedule_enabled",),
    "waiters_by_tables": ("module_staff_schedule_enabled", "module_tables_enabled"),
    **dict.fromkeys(
        ("staff_call_waiter_enabled", "staff_call_bartender_enabled",
         "staff_call_hookah_enabled"),
        ("module_staff_call_enabled",),
    ),
    **dict.fromkeys(("pickup_pay_transfer", "pickup_pay_on_receipt", "pickup_time_choice"),
                    ("module_pickup_enabled",)),
    **dict.fromkeys(
        ("delivery_pay_transfer", "delivery_pay_on_receipt", "delivery_fee",
         "delivery_free_from", "delivery_min_order", "delivery_time_choice"),
        ("module_delivery_enabled",),
    ),
    # The time's settings (PQ-063) — while the guest may choose a time.
    **{
        f"{channel}_{name}": (f"module_{channel}_enabled", f"{channel}_time_choice")
        for channel in ("pickup", "delivery")
        for name in ("time_step", "lead_minutes", "days_ahead", "when_closed")
    },
    **dict.fromkeys(
        ("shipping_nova_poshta", "shipping_ukrposhta", "shipping_meest",
         "shipping_pay_transfer", "shipping_pay_on_receipt", "shipping_cost_carrier",
         "shipping_cost_fixed", "shipping_free_from", "shipping_min_order"),
        ("module_shipping_enabled",),
    ),
    "shipping_fee": ("module_shipping_enabled", "shipping_cost_fixed"),
    "delivery_zones_enabled": ("module_delivery_enabled",),
    "delivery_origin": ("module_delivery_enabled", "delivery_zones_enabled"),
}
# By zones (PQ-063, step 2) the zone's price and time replace these.
BOT_SETTINGS_HIDDEN_WHEN = dict.fromkeys(
    ("delivery_fee", "delivery_free_from", "delivery_min_order", "delivery_lead_minutes"),
    ("delivery_zones_enabled",),
)
# Shown while any of these is on: the brand (PQ-068) colours the guests'
# Mini App and the staff screen alike.
BOT_SETTINGS_SHOWN_WHEN_ANY = dict.fromkeys(
    ("brand_color", "brand_logo"), ("module_webapp_enabled", "module_staff_screen_enabled"),
)
# Fields of the settings form that are not the model's own.
BOT_SETTINGS_FORM_FIELDS = ("delivery_origin",)


def _shown_when(field: str) -> str:
    any_of = BOT_SETTINGS_SHOWN_WHEN_ANY.get(field, ())
    return " && ".join(
        [f"{switch} == true" for switch in BOT_SETTINGS_SHOWN_WHEN.get(field, ())]
        + [f"{switch} == false" for switch in BOT_SETTINGS_HIDDEN_WHEN.get(field, ())]
        + ([f"({' || '.join(f'{switch} == true' for switch in any_of)})"] if any_of else [])
    )


def bot_settings_fieldsets(*, tabs: bool):
    return tuple(
        (title, {"description": description, "fields": fields,
                 **({"classes": ["tab"]} if tabs else {})})
        for title, description, fields in BOT_SETTINGS_GROUPS
    )


class PartnerBotSettingsInline(StackedInline):
    model = PartnerBotSettings
    form = PartnerBotSettingsForm
    extra = 0
    max_num = 1
    fieldsets = bot_settings_fieldsets(tabs=False)


class DeliveryZoneFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        settings = self.instance
        kept = [form for form in self.forms
                if form.cleaned_data and not form.cleaned_data.get("DELETE")]
        if settings.module_delivery_enabled and settings.delivery_zones_enabled and not kept:
            raise ValidationError(_("Для доставки по зонам добавьте хотя бы одну зону."))


class DeliveryZoneInline(SectionInlineMixin, TabularInline):
    """Rings around the venue's point (PQ-063, step 2): up to N km — the
    fee, free from a sum, minimum order and delivery time. Changed by whoever
    may change the bot settings."""

    admin_section = AdminSection.BOT_CONTENT
    model = DeliveryZone
    formset = DeliveryZoneFormSet
    tab = True
    extra = 0
    fields = ("radius_km", "fee", "free_from", "min_order", "delivery_minutes")
    verbose_name = _lazy("Зона доставки")
    verbose_name_plural = _lazy("Зоны доставки")


@admin.register(Partner)
class PartnerAdmin(ScopedAdminMixin):
    admin_section = AdminSection.PARTNER_PROFILE
    single_record = True
    partner_filter = "id"
    scope_partner_field = None
    allow_partner_add = False
    allow_partner_delete = False
    platform_only_fields = ("slug", "status", "network")
    list_display = ("name", "slug", "status", "network", "timezone", "created_at")
    list_filter = ("status", "timezone")
    search_fields = ("name", "slug", "contact_phone")
    prepopulated_fields = {"slug": ("name",)}
    inlines = [PartnerBotSettingsInline, OpeningHoursInline]

    def get_list_display(self, request):
        if request.user.is_superuser:
            return self.list_display
        return ("name", "address", "timezone", "contact_phone", "created_at")

    def get_list_filter(self, request):
        if request.user.is_superuser:
            return self.list_filter
        return ("timezone",)

    def get_search_fields(self, request):
        if request.user.is_superuser:
            return self.search_fields
        return ("name", "contact_phone")

    def get_prepopulated_fields(self, request, obj=None):
        if request.user.is_superuser:
            return self.prepopulated_fields
        return {}

    def get_fieldsets(self, request, obj=None):
        if request.user.is_superuser:
            return super().get_fieldsets(request, obj)
        return (
            (
                None,
                {
                    "fields": (
                        "name",
                        "address",  # shown to guests when they pick a venue (PQ-047)
                        "timezone",
                        "contact_phone",
                    )
                },
            ),
        )

    def get_inline_instances(self, request, obj=None):
        if request.user.is_superuser:
            return super().get_inline_instances(request, obj)
        return []

    def save_formset(self, request, form, formset, change):
        super().save_formset(request, form, formset, change)
        if formset.model is PartnerBotSettings:
            for inline_form in formset.forms:
                if inline_form.instance.pk is not None:
                    _alert_owners_if_transfer_details_changed(
                        inline_form, inline_form.instance, request.user
                    )


@admin.register(BotInstance)
class BotInstanceAdmin(ScopedAdminMixin):
    admin_section = AdminSection.BOT_INSTANCES
    platform_only_fields = ("mode", "webhook_url")
    form = BotInstanceAdminForm
    list_display = (
        "display_name",
        "username",
        "partner",
        "mode",
        "token_status",
        "runtime_status",
        "is_active",
        "created_at",
    )
    list_filter = ("mode", "is_active", "runtime_state")
    search_fields = ("display_name", "username", "partner__name")
    readonly_fields = ("runtime_status", "runtime_checked_at", "created_at", "updated_at")

    def get_list_display(self, request):
        if request.user.is_superuser:
            return self.list_display
        return ("display_name", "username", "token_status", "runtime_status", "is_active")

    def get_list_filter(self, request):
        if request.user.is_superuser:
            return self.list_filter
        return ("is_active",)

    def get_search_fields(self, request):
        if request.user.is_superuser:
            return self.search_fields
        return ("display_name", "username")

    @admin.display(description=_lazy("Токен"))
    def token_status(self, obj: BotInstance) -> str:
        return obj.token_status_label

    @admin.display(description=_lazy("Состояние"), ordering="runtime_state")
    def runtime_status(self, obj: BotInstance) -> str:
        # Written by the bot service at its check every minute (PQ-041, PQ-042).
        return obj.runtime_state_label


def _alert_owners_if_transfer_details_changed(form, obj, actor) -> None:
    # AA-035: the owner is told whenever the payment details change.
    if "transfer_payment_details" in getattr(form, "changed_data", ()):
        notify_owners_about_transfer_details_change(settings=obj, actor=actor)


@admin.register(PartnerBotSettings)
class PartnerBotSettingsAdmin(ScopedAdminMixin):
    admin_section = AdminSection.BOT_CONTENT
    single_record = True
    # A venue has exactly one: nothing to add, and without it the bot has no
    # settings (the platform creates it with the venue).
    allow_partner_add = False
    allow_partner_delete = False
    # Guests pay to these details: only the owner sees and changes them.
    owner_only_fields = ("transfer_payment_details",)
    platform_only_fields = ("extra_config",)
    list_display = (
        "partner",
        "module_menu_enabled",
        "module_delivery_enabled",
        "module_pickup_enabled",
        "module_shipping_enabled",
        "module_orders_enabled",
        "module_billing_enabled",
        "allow_menu_without_session",
        "updated_at",
    )
    list_filter = (
        "module_menu_enabled",
        "module_delivery_enabled",
        "module_pickup_enabled",
        "module_shipping_enabled",
        "module_orders_enabled",
        "module_billing_enabled",
        "module_staff_call_enabled",
        "allow_menu_without_session",
    )
    search_fields = ("partner__name", "partner__slug")
    form = PartnerBotSettingsForm
    fieldsets = bot_settings_fieldsets(tabs=True)
    inlines = [DeliveryZoneInline]
    conditional_fields = {
        field: _shown_when(field)
        for field in (*BOT_SETTINGS_SHOWN_WHEN, *BOT_SETTINGS_HIDDEN_WHEN,
                      *BOT_SETTINGS_SHOWN_WHEN_ANY)
    }

    def get_search_fields(self, request):
        if request.user.is_superuser:
            return self.search_fields
        return ("partner__name",)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        _alert_owners_if_transfer_details_changed(form, obj, request.user)


@admin.register(OpeningHours)
class OpeningHoursAdmin(ScopedAdminMixin):
    """Opening hours the owner edits: common ones and per module (pickup,
    delivery). A module without its own hours uses the common ones; without
    any hours it is always open."""

    admin_section = AdminSection.PARTNER_PROFILE
    list_display = ("scope", "weekday", "opens_at", "closes_at", "partner")
    list_filter = ("partner", "scope", "weekday")
    ordering = ("partner", "scope", "weekday", "opens_at")
    fields = ("partner", "scope", "weekday", "opens_at", "closes_at")


@admin.register(BotText)
class BotTextAdmin(ScopedAdminMixin):
    """The owner's own bot texts per language (PQ-040).

    «Каталог текстов» lists every text the bot can say with the current wording
    in each language; a link opens this text's own variant for editing.
    """

    admin_section = AdminSection.BOT_CONTENT
    form = BotTextForm
    list_display = ("language", "catalog_text", "own_text", "updated_at")
    list_filter = ("language",)
    search_fields = ("msgid", "text")
    change_list_template = "admin/partners/bottext/change_list.html"

    @admin.display(description=_lazy("Текст в каталоге"))
    def catalog_text(self, obj: BotText) -> str:
        return _short(obj.msgid)

    @admin.display(description=_lazy("Свой текст"))
    def own_text(self, obj: BotText) -> str:
        return _short(obj.text)

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        return type("ScopedBotTextForm", (form,), {
            "scope_partner_id": self.get_partner_scope_id(request)
        })

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        key = request.GET.get("key", "")
        for msgid in editable_texts():
            if text_key(msgid) == key:
                initial["msgid"] = msgid
                break
        return initial

    def get_urls(self):
        urls = super().get_urls()
        catalog = path(
            "catalog/",
            self.admin_site.admin_view(self.catalog_view),
            name="partners_bottext_catalog",
        )
        return [catalog, *urls]

    def catalog_view(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        partner_id = self.get_partner_scope_id(request) or request.GET.get("partner") or None
        partners = Partner.objects.order_by("name") if self.is_platform_admin(request) else None
        if partner_id is None and partners is not None:
            first = partners.first()
            partner_id = first.id if first else None
        settings = PartnerBotSettings.objects.filter(partner_id=partner_id).first()
        languages = enabled_languages(settings)
        own = {
            (language, msgid): text_id
            for language, msgid, text_id in BotText.objects.filter(
                partner_id=partner_id
            ).values_list("language", "msgid", "id")
        }
        overrides = text_overrides(partner_id) if partner_id else {}
        catalog = sorted(editable_texts().items(), key=lambda item: (item[1], item[0]))
        current = {}
        for language in languages:
            with texts(language, overrides):
                current[language] = {msgid: _(msgid) for msgid, _group in catalog}
        query = request.GET.get("q", "").strip().lower()
        group = request.GET.get("group", "")
        rows = []
        for msgid, msgid_group in catalog:
            if group and msgid_group != group:
                continue
            cells = []
            for language in languages:
                text_id = own.get((language, msgid))
                if text_id:
                    url = reverse("admin:partners_bottext_change", args=[text_id])
                else:
                    params = {"key": text_key(msgid), "language": language}
                    if self.is_platform_admin(request) and partner_id:
                        params["partner"] = partner_id
                    url = reverse("admin:partners_bottext_add") + "?" + urlencode(params)
                cells.append(
                    {"text": current[language][msgid], "own": bool(text_id), "url": url}
                )
            haystack = " ".join([msgid, *(cell["text"] for cell in cells)]).lower()
            if query and query not in haystack:
                continue
            rows.append(
                {"msgid": msgid, "group": _(GROUP_LABELS[msgid_group]), "cells": cells}
            )
        page = Paginator(rows, 50).get_page(request.GET.get("page"))
        context = {
            **self.admin_site.each_context(request),
            "title": _("Каталог текстов бота"),
            "opts": self.model._meta,
            "page": page,
            "languages": [LANGUAGE_NAMES[code] for code in languages],
            "groups": [(key, _(label)) for key, label in GROUP_LABELS.items()],
            "group": group,
            "query": request.GET.get("q", ""),
            "partners": partners,
            "partner_id": str(partner_id or ""),
        }
        return TemplateResponse(request, "admin/partners/bottext/catalog.html", context)


@admin.register(Network)
class NetworkAdmin(BoteraModelAdmin):
    """Networks of venues (PQ-047). The platform creates them and puts
    venues in (Partner.network); an owner or manager of several venues sees
    the network report here."""

    list_display = ("name", "bot", "points_count", "report_link")
    search_fields = ("name",)

    @staticmethod
    def _points(request) -> list:
        return admin_partner_ids(request.user)

    @staticmethod
    def _owned_network_id(request):
        """The network whose owner this person is (they may pick its bot)."""

        points = admin_partner_ids(request.user)
        if not points or not owns_partner(request.user, points[0]):
            return None
        return Partner.objects.filter(id=points[0]).values_list("network_id", flat=True).first()

    def get_queryset(self, request):
        queryset = super().get_queryset(request).select_related("bot")
        if request.user.is_superuser:
            return queryset
        return queryset.filter(id=self._owned_network_id(request))

    def has_module_permission(self, request):
        return request.user.is_superuser or len(self._points(request)) > 1

    def has_view_permission(self, request, obj=None):
        if obj is not None and not request.user.is_superuser:
            return obj.id == self._owned_network_id(request)
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        # The owner of the network names it and picks its bot (PQ-047).
        if request.user.is_superuser:
            return True
        owned = self._owned_network_id(request)
        return owned is not None and (obj is None or obj.id == owned)

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

    def get_fields(self, request, obj=None):
        return ("name", "bot", "bonus_mode")

    def get_readonly_fields(self, request, obj=None):
        # Shared bonuses are one-way for the owner (PQ-047): splitting the
        # balance back would leave venues with spent or negative balances.
        if (
            obj is not None
            and obj.bonus_mode == Network.BonusMode.SHARED
            and not request.user.is_superuser
        ):
            return ("bonus_mode",)
        return ()

    def get_form(self, request, obj=None, change=False, **kwargs):
        form_class = super().get_form(request, obj, change=change, **kwargs)
        network_id = obj.id if obj is not None else None

        class NetworkForm(form_class):
            def __init__(self, *args, **form_kwargs):
                super().__init__(*args, **form_kwargs)
                if "bot" in self.fields:
                    # Only bots of this network's venues.
                    self.fields["bot"].queryset = BotInstance.objects.filter(
                        partner__network_id=network_id
                    ).select_related("partner")

        return NetworkForm

    @admin.display(description=_lazy("Точек"))
    def points_count(self, obj: Network) -> int:
        return obj.points.count()

    @admin.display(description=_lazy("Отчёт"))
    def report_link(self, obj: Network):
        url = reverse("admin:partners_network_report") + "?" + urlencode({"network": obj.id})
        return format_html('<a href="{}">{}</a>', url, _("Отчёт по сети"))

    def get_urls(self):
        report = path(
            "report/",
            self.admin_site.admin_view(self.report_view),
            name="partners_network_report",
        )
        return [report, *super().get_urls()]

    def changelist_view(self, request, extra_context=None):
        if not request.user.is_superuser:
            return self.report_view(request)
        return super().changelist_view(request, extra_context)

    REPORT_PERIODS = ((1, _lazy("Сегодня")), (7, _lazy("7 дней")), (30, _lazy("30 дней")))

    def report_view(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        if request.user.is_superuser:
            points = list(
                Partner.objects.filter(network_id=request.GET.get("network") or None)
                .values_list("id", flat=True)
            )
        else:
            # Only the venues this person may open.
            points = self._points(request)
        try:
            days = int(request.GET.get("days", 7))
        except ValueError:
            days = 7
        if days not in {value for value, _label in self.REPORT_PERIODS}:
            days = 7
        owned = None if request.user.is_superuser else self._owned_network_id(request)
        context = {
            **self.admin_site.each_context(request),
            "settings_url": (
                reverse("admin:partners_network_change", args=[owned]) if owned else ""
            ),
            "title": _("Отчёт по сети"),
            "rows": network_summary(points, days=days),
            "days": days,
            "periods": self.REPORT_PERIODS,
        }
        return TemplateResponse(request, "admin/partners/network/report.html", context)
