from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q
from django.template.response import TemplateResponse
from django.urls import path
from django.utils import timezone

from apps.analytics.models import PartnerDailyMetric, SourceVisit, SystemSnapshot, TrafficSource
from apps.menu.warehouse import shown
from apps.partners.models import Partner, PartnerBotSettings
from apps.partners.networks import bot_for_partner, network_bot
from apps.users.constants import AdminSection
from core.admin_mixins import ScopedAdminMixin
from core.i18n import _
from core.i18n import gettext_lazy as _lazy


class StockReportsMixin:
    """The warehouse reports in «Отчёты» (step 6, PQ-064, owner 2026-12-10):
    the margin by item needs «Аналитика» (it shows money), the flow, losses
    and what to buy — «Склад»; all of them — the module «Склад» of the venue.
    Read only: ``apps/analytics/stock_reports.py``, ``apps/menu/stock_reports.py``."""

    REPORTS = ("margin", "stock_flow", "stock_losses", "stock_purchase")

    def get_urls(self):
        reports = [
            path(f"{name.replace('_', '-')}/", self.admin_site.admin_view(getattr(self, name)),
                 name=f"analytics_partnerdailymetric_{name}")
            for name in self.REPORTS
        ]
        return [*reports, *super().get_urls()]

    # --- who, which venue, which days ---

    def _venue(self, request, *, may) -> Partner:
        if not may:
            raise PermissionDenied
        if self.is_platform_admin(request):
            chosen = request.GET.get("partner") or None
            venue = (Partner.objects.filter(id=chosen).first() if chosen
                     else Partner.objects.order_by("name").first())
        else:
            venue = Partner.objects.filter(id=self.get_partner_scope_id(request)).first()
            if venue is None or not PartnerBotSettings.objects.filter(
                partner=venue, module_stock_enabled=True
            ).exists():
                raise PermissionDenied
        if venue is None:
            raise PermissionDenied
        return venue

    @staticmethod
    def _days(request, venue) -> tuple[date, date]:
        today = timezone.now().astimezone(ZoneInfo(venue.timezone)).date()
        try:
            first = date.fromisoformat(request.GET.get("start", ""))
            last = date.fromisoformat(request.GET.get("end", ""))
        except ValueError:
            return today - timedelta(days=6), today
        if first > last or (last - first).days > 366:
            return today - timedelta(days=6), today
        return first, last

    @staticmethod
    def _bounds(venue, first: date, last: date):
        zone = ZoneInfo(venue.timezone)
        start = datetime.combine(first, time.min, tzinfo=zone)
        return start, datetime.combine(last + timedelta(days=1), time.min, tzinfo=zone)

    def _page(self, request, venue, *, title, intro, columns, rows, total=None, notes=(),
              period=True):
        today = timezone.now().astimezone(ZoneInfo(venue.timezone)).date()
        first, last = self._days(request, venue)
        presets = (
            (_("Сегодня"), today, today),
            (_("7 дней"), today - timedelta(days=6), today),
            (_("30 дней"), today - timedelta(days=29), today),
            (_("Этот месяц"), today.replace(day=1), today),
        )
        context = {
            **self.admin_site.each_context(request),
            "title": title,
            "intro": intro,
            "columns": columns,
            "rows": rows,
            "total": total,
            "notes": [note for note in notes if note],
            "period": period,
            "first": first,
            "last": last,
            "presets": [(label, start.isoformat(), end.isoformat(),
                         start == first and end == last) for label, start, end in presets],
            "venue": venue,
            "venues": (Partner.objects.order_by("name")
                       if self.is_platform_admin(request) else None),
        }
        return TemplateResponse(request, "admin/analytics/stock_report.html", context)

    def _may_see_stock(self, request) -> bool:
        from apps.menu.models import StockMovement

        stock_admin = self.admin_site._registry.get(StockMovement)
        return stock_admin is not None and stock_admin.has_view_permission(request)

    # --- the four reports ---

    def margin(self, request):
        from apps.analytics.stock_reports import margin

        venue = self._venue(request, may=self.has_view_permission(request))
        rows, totals = margin(venue.id, *self._bounds(venue, *self._days(request, venue)))
        lines = [[
            row.name, row.quantity, money(row.revenue), money(row.cost), money(row.margin),
            percent(row.margin_share),
        ] for row in rows]
        return self._page(
            request, venue, title=_("Маржа по позициям"),
            intro=_("Оплаченные за период заказы, по ценам строк — без скидок счёта и бонусов. "
                    "Себестоимость — то, что заказ списал со склада, по ценам на момент "
                    "продажи. Возврат за период вычитает свою выручку и то, что вернулось на "
                    "склад."),
            columns=[(_("Позиция"), "left"), (_("Продано"), "right"), (_("Выручка"), "right"),
                     (_("Себестоимость"), "right"), (_("Маржа"), "right"),
                     (_("Маржа, %"), "right")],
            rows=lines,
            total=[_("Итого"), "", money(totals.revenue), money(totals.cost),
                   money(totals.margin), percent(totals.margin_share)] if rows else None,
            notes=[
                _("Позиции без себестоимости (без остатка и без техкарты) — без маржи; в "
                  "итоге маржа считается по {revenue} выручки позиций с себестоимостью.",
                  revenue=money(totals.counted_revenue))
                if totals.counted_revenue != totals.revenue else "",
                _("У {count} списаний нет себестоимости — они были до отчётов склада.",
                  count=totals.unknown) if totals.unknown else "",
            ],
        )

    def stock_flow(self, request):
        from apps.menu.stock_reports import flow

        venue = self._venue(request, may=self._may_see_stock(request))
        rows = flow(venue.id, *self._bounds(venue, *self._days(request, venue)))
        groups = ("receipt", "sales", "write_off", "production", "counts")
        lines = [[
            row.stock.name,
            *(amount(part, row.stock) for part in (
                row.opening, *(row.moves[group] for group in groups), row.closing
            )),
        ] for row in rows]
        return self._page(
            request, venue, title=_("Движение по складу"),
            intro=_("Каждый товар склада за период: было, что его изменило и стало — в его "
                    "единице и в деньгах (движения — по себестоимости их момента, остаток — по "
                    "средней). Продажи — за вычетом отмен и возвратов на склад."),
            columns=[(_("Товар"), "left"), (_("Было"), "right"), (_("Приход"), "right"),
                     (_("Продажи"), "right"), (_("Списания"), "right"),
                     (_("Приготовление"), "right"), (_("Инвентаризация"), "right"),
                     (_("Стало"), "right")],
            rows=lines,
        )

    LOSS_KINDS = {
        "shortage": _lazy("Недостача (инвентаризация)"),
        "surplus": _lazy("Излишек (инвентаризация)"),
    }

    def stock_losses(self, request):
        from apps.menu.models import StockDocument
        from apps.menu.stock_reports import losses

        venue = self._venue(request, may=self._may_see_stock(request))
        rows, totals = losses(venue.id, *self._bounds(venue, *self._days(request, venue)))
        kinds = {**dict(StockDocument.WriteOffReason.choices), **self.LOSS_KINDS}
        lines = [[str(kinds.get(row.kind, row.kind)), row.stock.name,
                  quantity(row.quantity, row.stock), money(row.value)] for row in rows]
        lost = sum((value for kind, value in totals.items() if kind != "surplus"), Decimal(0))
        return self._page(
            request, venue, title=_("Потери"),
            intro=_("Списания по причинам и недостачи инвентаризаций и пересчётов за период — "
                    "по себестоимости их момента. Излишки — отдельной строкой, из потерь не "
                    "вычитаются."),
            columns=[(_("Причина"), "left"), (_("Товар"), "left"), (_("Количество"), "right"),
                     (_("Сумма"), "right")],
            rows=lines,
            total=[_("Итого потерь"), "", "", money(lost)] if rows else None,
            notes=[_("{kind}: {value}", kind=kinds.get(kind, kind), value=money(value))
                   for kind, value in totals.items()],
        )

    def stock_purchase(self, request):
        from apps.menu.stock_reports import USE_DAYS, to_buy

        venue = self._venue(request, may=self._may_see_stock(request))
        rows = to_buy(venue.id, now=timezone.now())
        lines = [[
            row.stock.name + (_(" — полуфабрикат, приготовить") if row.semi_finished else ""),
            quantity(row.quantity, row.stock), quantity(row.low_level, row.stock),
            quantity(row.per_day, row.stock), "—" if row.days_left is None else
            shown(row.days_left), money(row.last_price),
        ] for row in rows]
        return self._page(
            request, venue, title=_("Что закупить"), period=False,
            intro=_("Товары на пороге «Осталось мало» и ниже. Расход в день — за последние {days} "
                    "дней (продажи, списания и приготовления); «хватит на» — сколько дней "
                    "продержится остаток при таком расходе.", days=USE_DAYS),
            columns=[(_("Товар"), "left"), (_("Остаток"), "right"), (_("Порог"), "right"),
                     (_("Расход в день"), "right"), (_("Хватит на, дней"), "right"),
                     (_("Последняя цена закупки"), "right")],
            rows=lines,
        )


def money(value) -> str:
    return "—" if value is None else f"{Decimal(value).quantize(Decimal('0.01'))}"


def percent(value) -> str:
    return "—" if value is None else f"{value}%"


def quantity(value, stock) -> str:
    return "—" if value is None else f"{shown(value)} {stock.get_unit_display()}"


def amount(part, stock) -> str:
    """A quantity and its money in one cell; nothing for nothing."""

    if not part.quantity and not part.value:
        return ""
    return f"{quantity(part.quantity, stock)} · {money(part.value)}"


@admin.register(PartnerDailyMetric)
class PartnerDailyMetricAdmin(StockReportsMixin, ScopedAdminMixin):
    admin_section = AdminSection.ANALYTICS
    allow_partner_add = False
    allow_partner_delete = False
    list_display = (
        "partner",
        "bucket_date",
        "revenue",
        "orders_count",
        "sales_count",
        "average_check",
        "table_guests",
        "average_per_guest",
        "active_guests",
    )
    list_filter = ("partner", "bucket_date")
    search_fields = ("partner__name",)


class SourcePeriodFilter(admin.SimpleListFilter):
    """Period of the click and new-guest counts in the source list."""

    title = _lazy("Период")
    parameter_name = "period"

    def lookups(self, request, model_admin):
        return (
            ("1", _("Сегодня и вчера")),
            ("7", _("7 дней")),
            ("30", _("30 дней")),
            ("90", _("90 дней")),
        )

    def queryset(self, request, queryset):
        # Called for every changelist request (also with no period chosen): it
        # adds the counts that the list columns show.
        visit_filter = Q()
        if self.value() in {"1", "7", "30", "90"}:
            since = timezone.now() - timedelta(days=int(self.value()))
            visit_filter = Q(visits__created_at__gte=since)
        return queryset.annotate(
            clicks=Count("visits", filter=visit_filter),
            new_guests=Count("visits", filter=visit_filter & Q(visits__is_new_guest=True)),
        )


class TrafficSourceForm(forms.ModelForm):
    class Meta:
        model = TrafficSource
        fields = ("partner", "name", "code", "is_active", "whole_network", "note")

    def clean_code(self):
        code = (self.cleaned_data.get("code") or "").strip().lower()
        # A venue admin has no partner field (the scope sets it); a platform
        # admin picks the partner in the form.
        partner_id = getattr(self, "scope_partner_id", None)
        if partner_id is None and self.cleaned_data.get("partner") is not None:
            partner_id = self.cleaned_data["partner"].id
        if code and partner_id:
            duplicate = TrafficSource.objects.filter(partner_id=partner_id, code=code)
            if self.instance.pk:
                duplicate = duplicate.exclude(pk=self.instance.pk)
            if duplicate.exists():
                raise forms.ValidationError(_("Источник с таким кодом уже есть."))
        return code

    def clean(self):
        cleaned = super().clean()
        # PQ-047: a network-wide code may not repeat anywhere in the network,
        # and a venue's code may not repeat a network-wide one: the bot of the
        # network must know which source a link is.
        partner_id = getattr(self, "scope_partner_id", None)
        if partner_id is None and cleaned.get("partner") is not None:
            partner_id = cleaned["partner"].id
        code = cleaned.get("code") or self.instance.code
        network_id = (
            Partner.objects.filter(id=partner_id).values_list("network_id", flat=True).first()
            if partner_id
            else None
        )
        if cleaned.get("whole_network") and network_id is None:
            self.add_error("whole_network", _("Заведение не входит в сеть."))
        elif code and network_id is not None:
            others = TrafficSource.objects.filter(partner__network_id=network_id, code=code)
            if self.instance.pk:
                others = others.exclude(pk=self.instance.pk)
            if not cleaned.get("whole_network"):
                others = others.filter(whole_network=True)
            if others.exists():
                self.add_error(
                    "code" if "code" in self.fields else None,
                    _("Такой код уже есть у источника сети или у точки этой сети."),
                )
        return cleaned


@admin.register(TrafficSource)
class TrafficSourceAdmin(ScopedAdminMixin):
    """Traffic sources: the owner makes a link per channel and compares them."""

    admin_section = AdminSection.ANALYTICS
    form = TrafficSourceForm
    list_display = ("name", "link", "clicks_column", "new_guests_column", "is_active")
    list_filter = (SourcePeriodFilter, "is_active", "partner")
    search_fields = ("name", "code")

    # A link for the whole network (PQ-047): the owner's call.
    owner_only_fields = ("whole_network",)

    def get_readonly_fields(self, request, obj=None):
        # The code is printed on flyers and QR codes: it never changes.
        return ("code", "link") if obj is not None else ("link",)

    def get_form(self, request, obj=None, change=False, **kwargs):
        form_class = super().get_form(request, obj, change=change, **kwargs)
        scope_partner_id = self.get_partner_scope_id(request)

        class ScopedForm(form_class):
            pass

        ScopedForm.scope_partner_id = scope_partner_id
        return ScopedForm

    @admin.display(description=_lazy("Ссылка (её же можно превратить в QR-код)"))
    def link(self, obj):
        if obj is None or not obj.pk:
            return _("появится после сохранения")
        # Own, else the network's; a network-wide link — the network's (PQ-047).
        if obj.whole_network:
            bot = network_bot(obj.partner.network_id)
        else:
            bot = bot_for_partner(obj.partner_id)
        if bot is None:
            return _(
                "/start {deep_link_payload} (у заведения нет активного бота)",
                deep_link_payload=obj.deep_link_payload,
            )
        return obj.telegram_start_url(bot.username)

    @admin.display(description=_lazy("Переходы"), ordering="clicks")
    def clicks_column(self, obj):
        return getattr(obj, "clicks", "—")

    @admin.display(description=_lazy("Новые гости"), ordering="new_guests")
    def new_guests_column(self, obj):
        return getattr(obj, "new_guests", "—")


@admin.register(SourceVisit)
class SourceVisitAdmin(ScopedAdminMixin):
    """Every /start through a source link; read-only."""

    admin_section = AdminSection.ANALYTICS
    allow_partner_add = False
    allow_partner_delete = False
    list_display = ("created_at", "source", "guest", "is_new_guest")
    list_filter = ("source", "is_new_guest", "partner")
    readonly_fields = ("partner", "source", "guest", "is_new_guest", "created_at")
    list_select_related = ("source", "guest__telegram_account")

    def has_change_permission(self, request, obj=None):
        # Viewing only: the log is written by the bot.
        return False

    def get_list_filter(self, request):
        filters = super().get_list_filter(request)
        partner_scope_id = self.get_partner_scope_id(request)
        if partner_scope_id is None:
            return filters
        return tuple(("source", ScopedSourceFilter) if f == "source" else f for f in filters)


class ScopedSourceFilter(admin.RelatedFieldListFilter):
    """Source choices of the admin's own venue only."""

    def field_choices(self, field, request, model_admin):
        partner_scope_id = model_admin.get_partner_scope_id(request)
        return [
            (source.pk, str(source))
            for source in TrafficSource.objects.filter(partner_id=partner_scope_id)
        ]


@admin.register(SystemSnapshot)
class SystemSnapshotAdmin(ScopedAdminMixin):
    """«Нагрузка» — the platform's page (PQ-051): the list of snapshots is
    replaced by now, warnings and charts (``apps/analytics/system_load.py``)."""

    platform_only = True
    partner_filter = None
    scope_partner_field = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        from apps.analytics.system_load import load_report

        if not self.has_view_permission(request):
            raise PermissionDenied
        report = load_report(period=request.GET.get("period", "day"))
        context = {
            **self.admin_site.each_context(request),
            "title": _("Нагрузка"),
            "opts": self.model._meta,
            "report": report,
            "refresh_seconds": 60,
        }
        return TemplateResponse(request, "admin/analytics/systemsnapshot/load.html", context)
