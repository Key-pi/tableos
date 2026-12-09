import json

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.core.exceptions import PermissionDenied
from django.http import Http404, JsonResponse
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join
from django.utils.http import urlencode

from apps.billing.services import (
    BillingServiceError,
)
from apps.billing.table_bills import (
    create_personal_bills_for_table,
    create_shared_bill_for_table,
)
from apps.integrations.poster.selectors import poster_fields, poster_floor
from apps.orders.models import Order
from apps.partners.networks import bot_for_partner
from apps.tables.floor_plan import FloorPlanError, floor_plan, save_hall_layout
from apps.tables.models import Hall, Reservation, Table, TableSession, TableVisit
from apps.tables.reservations import (
    ReservationError,
    create_reservation,
    mark_reservation,
    seat_reservation,
    update_reservation,
)
from apps.tables.services import (
    TableSessionError,
    close_table_session_if_settled,
    close_table_visit,
)
from apps.users.constants import AdminSection
from core.admin_mixins import ObjectAction, ObjectActionsMixin, ScopedAdminMixin
from core.i18n import _
from core.i18n import gettext_lazy as _lazy

POSTER_FLOOR_NOTE = _lazy(
    "Зал, место и размер на схеме и название приходят из Poster — меняйте их в Poster. "
    "Здесь — номер (по нему работает QR-код), места и QR."
)


class PosterFloorMixin:
    """While the venue works with Poster, what Poster owns of a hall or a
    table that came from it is read only, and the row is not deleted here
    (v3.1, ``apps/integrations/poster/floor_sync.py``)."""

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        return [*fields, *(name for name in poster_fields(obj) if name not in fields)]

    def has_delete_permission(self, request, obj=None):
        return not poster_fields(obj) and super().has_delete_permission(request, obj)

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        if object_id and request.method == "GET":
            obj = self.get_object(request, unquote(object_id))
            if poster_fields(obj):
                messages.info(request, POSTER_FLOOR_NOTE)
        return super().changeform_view(request, object_id, form_url, extra_context)


@admin.register(Table)
class TableAdmin(PosterFloorMixin, ScopedAdminMixin):
    admin_section = AdminSection.TABLES
    list_display = (
        "number",
        "partner",
        "seats",
        "is_active",
        "qr_source_url_short",
        "updated_at",
    )
    list_filter = ("partner", "is_active")
    search_fields = ("name", "partner__name", "qr_token")
    readonly_fields = (
        "qr_token",
        "start_parameter",
        "qr_source_status",
        "telegram_start_url_primary",
        "telegram_start_links",
        "telegram_start_urls_text",
        "operations_links",
        "active_sessions_summary",
        "orders_summary",
        "bills_summary",
    )
    actions = ("create_shared_bill_action", "create_personal_bills_action")
    fieldsets = (
        (
            None,
            {
                "fields": (
                    "partner",
                    "number",
                    "name",
                    "seats",
                    "is_active",
                )
            },
        ),
        (
            "QR / Telegram",
            {
                "fields": (
                    "qr_token",
                    "start_parameter",
                    "qr_source_status",
                    "telegram_start_url_primary",
                    "telegram_start_urls_text",
                    "telegram_start_links",
                )
            },
        ),
        (
            _lazy("Работа стола"),
            {
                "fields": (
                    "operations_links",
                    "active_sessions_summary",
                    "orders_summary",
                    "bills_summary",
                )
            },
        ),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("partner__bot_instances")

    def _bot_usernames(self, obj: Table) -> list[str]:
        active_usernames = [
            instance.username
            for instance in obj.partner.bot_instances.all()
            if instance.is_active and instance.username
        ]
        if active_usernames:
            return active_usernames
        # A venue without its own bot: the network's bot (PQ-047).
        network_bot = bot_for_partner(obj.partner_id)
        if network_bot is not None and network_bot.username:
            return [network_bot.username]

        # Fallback to any configured username so admin still shows the final
        # URL shape even if the bot was temporarily marked inactive.
        return [
            instance.username
            for instance in obj.partner.bot_instances.all()
            if instance.username
        ]

    def _telegram_start_urls(self, obj: Table) -> list[str]:
        return [obj.telegram_start_url(username) for username in self._bot_usernames(obj)]

    def _orders_changelist_url(self, obj: Table) -> str:
        return "{}?{}".format(
            reverse("admin:orders_order_changelist"),
            urlencode({"table__id__exact": str(obj.id)}),
        )

    def _bills_changelist_url(self, obj: Table) -> str:
        return "{}?{}".format(
            reverse("admin:billing_bill_changelist"),
            urlencode({"table__id__exact": str(obj.id)}),
        )

    @admin.display(description=_lazy("Параметр ссылки (start)"))
    def start_parameter(self, obj):
        return obj.deep_link_payload

    @admin.display(description=_lazy("Ссылки"))
    def operations_links(self, obj: Table) -> str:
        return format_html(
            _("<a href=\"{}\">Открыть заказы стола</a><br><a href=\"{}\">Открыть счета стола</a>"),
            self._orders_changelist_url(obj),
            self._bills_changelist_url(obj),
        )

    @admin.display(description=_lazy("Активные сессии"))
    def active_sessions_summary(self, obj: Table) -> str:
        sessions = list(
            obj.sessions.select_related("guest__telegram_account")
            .filter(status=TableSession.Status.ACTIVE)
            .order_by("-started_at")[:10]
        )
        if not sessions:
            return _("Нет активных сессий.")
        return format_html_join(
            "<br>",
            "{}",
            (
                # The anonymous guest of a visit has no code to show (PQ-055).
                (
                    _("Гость: {guest} • с {started}", guest=session.guest.staff_label(),
                      started=session.started_at.strftime("%d.%m %H:%M"))
                    if session.guest.is_anonymous
                    else _("Гость: {guest} • код {code} • с {started}",
                           guest=session.guest.telegram_account.username
                           or session.guest.telegram_account.telegram_id,
                           code=session.guest.customer_code,
                           started=session.started_at.strftime("%d.%m %H:%M")),
                )
                for session in sessions
            ),
        )

    @admin.display(description=_lazy("Заказы стола"))
    def orders_summary(self, obj: Table) -> str:
        orders = list(
            obj.orders.select_related("guest__telegram_account")
            .exclude(status=Order.Status.CANCELED)
            .order_by("-created_at")[:15]
        )
        if not orders:
            return _("Заказов пока нет.")
        return format_html_join(
            "<br>",
            _("#{} • {} • {} грн • {}"),
            (
                (
                    order.public_id,
                    order.guest.staff_label() if order.guest.is_anonymous
                    else order.guest.telegram_account.username or order.guest.customer_code,
                    order.total_amount,
                    order.get_status_display(),
                )
                for order in orders
            ),
        )

    @admin.display(description=_lazy("Счета стола"))
    def bills_summary(self, obj: Table) -> str:
        bills = list(
            obj.bills.select_related("primary_guest__telegram_account")
            .order_by("-created_at")[:15]
        )
        if not bills:
            return _("Счетов пока нет.")
        return format_html_join(
            "<br>",
            _("#{} • {} • {} грн • оплачено {} грн"),
            (
                (
                    bill.public_id,
                    bill.get_status_display(),
                    bill.total_amount,
                    bill.paid_amount,
                )
                for bill in bills
            ),
        )

    @admin.display(description="QR source status")
    def qr_source_status(self, obj: Table) -> str:
        usernames = self._bot_usernames(obj)
        if usernames:
            return _("Ссылки строятся по боту @{usernames}", usernames=usernames[0])
        return (
            _(
                "У бота заведения не указано имя (@username). Откройте Admin → Боты и заполните "
                "«Имя бота».",
            )
        )

    @admin.display(description="QR source URL")
    def qr_source_url_short(self, obj: Table) -> str:
        urls = self._telegram_start_urls(obj)
        if urls:
            return urls[0]
        return f"https://t.me/<bot_username>?start={obj.deep_link_payload}"

    @admin.display(description=_lazy("Ссылка для QR"))
    def telegram_start_url_primary(self, obj: Table) -> str:
        urls = self._telegram_start_urls(obj)
        value = urls[0] if urls else f"https://t.me/<bot_username>?start={obj.deep_link_payload}"
        return format_html(
            "<textarea readonly rows='3' style='width: 100%;'>{}</textarea>",
            value,
        )

    @admin.display(description=_lazy("Ссылки на бота"))
    def telegram_start_links(self, obj: Table) -> str:
        urls = self._telegram_start_urls(obj)
        if not urls:
            return _("Укажите имя бота (Admin → Боты), чтобы появились ссылки для QR.")

        return format_html_join(
            "<br>",
            '<a href="{}" target="_blank" rel="noreferrer">{}</a>',
            ((url, url) for url in urls),
        )

    @admin.display(description=_lazy("Ссылка для QR (скопировать)"))
    def telegram_start_urls_text(self, obj: Table) -> str:
        urls = self._telegram_start_urls(obj)
        if not urls:
            urls = [f"https://t.me/<bot_username>?start={obj.deep_link_payload}"]

        text_value = "\n".join(urls)
        rows = max(3, len(urls) + 1)
        # Keep a raw textarea in admin so managers can copy the exact QR source
        # string without opening the link or inspecting HTML elements.
        return format_html(
            "<textarea readonly rows='{}' style='width: 100%;'>{}</textarea>",
            rows,
            text_value,
        )

    @admin.action(description=_lazy("Создать общий счёт по столам"))
    def create_shared_bill_action(self, request, queryset):
        created_count = 0
        for table in queryset:
            try:
                bill = create_shared_bill_for_table(
                    partner_id=table.partner_id,
                    table_id=table.id,
                )
            except BillingServiceError as exc:
                self.message_user(
                    request,
                    _("Стол #{number}: {exc}", number=table.number, exc=exc),
                    level=messages.WARNING,
                )
                continue
            created_count += 1
            self.message_user(
                request,
                _(
                    "Стол #{number}: создан общий счёт #{public_id}.",
                    number=table.number,
                    public_id=bill.public_id,
                ),
                level=messages.INFO,
            )
        if created_count:
            self.message_user(
                request,
                _("Создано общих счетов: {created_count}.", created_count=created_count),
                level=messages.SUCCESS,
            )

    @admin.action(description=_lazy("Создать личные счета по гостям"))
    def create_personal_bills_action(self, request, queryset):
        created_count = 0
        for table in queryset:
            try:
                bills = create_personal_bills_for_table(
                    partner_id=table.partner_id,
                    table_id=table.id,
                )
            except BillingServiceError as exc:
                self.message_user(
                    request,
                    _("Стол #{number}: {exc}", number=table.number, exc=exc),
                    level=messages.WARNING,
                )
                continue
            created_count += len(bills)
            self.message_user(
                request,
                _(
                    "Стол #{number}: создано personal split bills: {count}.",
                    number=table.number,
                    count=len(bills),
                ),
                level=messages.INFO,
            )
        if created_count:
            self.message_user(
                request,
                _("Всего создано personal bills: {created_count}.", created_count=created_count),
                level=messages.SUCCESS,
            )


@admin.register(TableSession)
class TableSessionAdmin(ScopedAdminMixin):
    admin_section = AdminSection.TABLES
    service_table = True
    allow_partner_add = False
    allow_partner_delete = False
    list_display = ("table", "guest", "visit", "partner", "status", "started_at", "closed_at")
    list_filter = ("partner", "status")
    search_fields = ("table__number", "guest__telegram_account__username", "partner__name")
    readonly_fields = (
        "partner",
        "guest",
        "table",
        "visit",
        "started_at",
        "expires_at",
        "closed_at",
        "status",
        "created_at",
        "updated_at",
    )
    actions = ("close_settled_sessions",)

    @admin.action(description=_lazy("Закрыть рассчитанные сессии"))
    def close_settled_sessions(self, request, queryset):
        closed_count = 0
        for session in queryset:
            was_active = session.status == TableSession.Status.ACTIVE
            try:
                closed_session = close_table_session_if_settled(session)
            except TableSessionError as exc:
                self.message_user(
                    request,
                    _("Сессия стола #{number}: {exc}", number=session.table.number, exc=exc),
                    level=messages.WARNING,
                )
                continue
            if was_active and closed_session.status == TableSession.Status.CLOSED:
                closed_count += 1
        if closed_count:
            self.message_user(request, _(
                "Закрыто сессий стола: {closed_count}.",
                closed_count=closed_count,
            ))


@admin.register(TableVisit)
class TableVisitAdmin(ScopedAdminMixin):
    """Table visits (ADR-0007): read-only; closing goes through the owner service."""

    admin_section = AdminSection.TABLES
    service_table = True
    allow_partner_add = False
    allow_partner_delete = False
    list_display = ("table", "partner", "status", "guests_count", "started_at", "closed_at",
                    "closed_by")
    list_filter = ("partner", "status")
    search_fields = ("table__number", "partner__name")
    readonly_fields = (
        "partner",
        "table",
        "status",
        "guests_count",
        "started_at",
        "closed_at",
        "closed_by",
        "created_at",
        "updated_at",
    )
    actions = ("close_settled_visits",)

    @admin.action(description=_lazy("Закрыть рассчитанные визиты"))
    def close_settled_visits(self, request, queryset):
        closed_count = 0
        for visit in queryset.select_related("table"):
            was_active = visit.status == TableVisit.Status.ACTIVE
            try:
                closed_visit = close_table_visit(visit, actor=request.user)
            except TableSessionError as exc:
                self.message_user(
                    request,
                    _("Визит стола #{number}: {exc}", number=visit.table.number, exc=exc),
                    level=messages.WARNING,
                )
                continue
            if was_active and closed_visit.status == TableVisit.Status.CLOSED:
                closed_count += 1
        if closed_count:
            self.message_user(request, _(
                "Закрыто визитов: {closed_count}.",
                closed_count=closed_count,
            ))


@admin.register(Hall)
class HallAdmin(PosterFloorMixin, ScopedAdminMixin):
    """«Схема зала» (PQ-052): the list of halls is the plan itself — halls as
    tabs, tables on a grid. Everyone with the tables page sees the state of
    each table; who may change tables (the owner, a manager) arranges them.
    The layout is written only by ``floor_plan.save_hall_layout``."""

    admin_section = AdminSection.TABLES
    fields = ("partner", "name", "sort_order", "width", "height")
    list_display = ("name", "sort_order", "width", "height")

    def get_urls(self):
        own = [
            path("state/", self.admin_site.admin_view(self.state_view),
                 name="tables_hall_state"),
            path("<path:object_id>/layout/", self.admin_site.admin_view(self.layout_view),
                 name="tables_hall_layout"),
        ]
        return own + super().get_urls()

    def _venue(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        if not self.module_on(request, "module_floor_plan_enabled"):
            raise Http404
        return self.get_partner_scope_id(request)

    @staticmethod
    def _plan(partner_id) -> dict:
        """The plan; halls and tables from Poster are marked ``poster``: they
        are arranged in Poster (v3.1)."""

        if not partner_id:
            return {"halls": [], "unplaced": []}
        plan = floor_plan(partner_id)
        halls, tables = poster_floor(partner_id)
        halls, tables = {pk.hex for pk in halls}, {pk.hex for pk in tables}
        for hall in plan["halls"]:
            hall["poster"] = hall["id"] in halls
            for table in hall["tables"]:
                table["poster"] = table["id"] in tables
        for table in plan["unplaced"]:
            table["poster"] = table["id"] in tables
        return plan

    def changelist_view(self, request, extra_context=None):
        partner_id = self._venue(request)
        plan = self._plan(partner_id)
        can_edit = bool(partner_id) and self.has_change_permission(request)
        context = {
            **self.admin_site.each_context(request),
            "title": _("Схема зала"),
            "opts": self.model._meta,
            "plan": plan,
            "can_edit": can_edit,
            "venue_chosen": bool(partner_id),
            "add_url": reverse("admin:tables_hall_add") if can_edit else "",
            "change_url": reverse("admin:tables_hall_change", args=["HALL"]) if can_edit else "",
            "table_url": reverse("admin:tables_table_change", args=["TABLE"]),
            "reservations_on": self.module_on(request, "module_reservations_enabled"),
            "booking_url": reverse("admin:tables_reservation_change", args=["BOOKING"]),
            "state_url": reverse("admin:tables_hall_state"),
            "layout_url": reverse("admin:tables_hall_layout", args=["HALL"]),
            "texts": {
                "free": _("Свободен"), "busy": _("Гости"), "bill": _("Просят счёт"),
                "call": _("Зовут"), "reserved": _("Бронь"), "late": _("Опаздывают"),
                "saved": _("Сохранено"), "unsaved": _(
                    "Есть несохранённые изменения"),
                "overlap": _("Столы стоят друг на друге — подвиньте их."),
                "failed": _("Не сохранилось — проверьте связь и попробуйте ещё раз."),
                "guests": _("гостей: {count}"), "to_pay": _("к оплате {sum} грн"),
            },
        }
        return TemplateResponse(request, "admin/tables/hall/plan.html", context)

    def state_view(self, request):
        return JsonResponse(self._plan(self._venue(request)))

    def layout_view(self, request, object_id):
        partner_id = self._venue(request)
        if request.method != "POST":
            return JsonResponse({"error": "POST"}, status=405)
        if not partner_id or not self.has_change_permission(request):
            raise PermissionDenied
        hall = Hall.objects.filter(partner_id=partner_id, pk=object_id).first()
        if hall is None:
            raise Http404
        try:
            placements = json.loads(request.body or b"{}").get("placements", [])
            self._not_from_poster(partner_id, hall, placements)
            save_hall_layout(partner_id=partner_id, hall_id=object_id, placements=placements)
        except (ValueError, AttributeError) as exc:
            message = str(exc) if isinstance(exc, FloorPlanError) else _(
                "Схема пришла с ошибкой — обновите страницу.")
            return JsonResponse({"error": message}, status=400)
        return JsonResponse(self._plan(partner_id))

    @staticmethod
    def _not_from_poster(partner_id, hall, placements) -> None:
        """A hall or a table from Poster is arranged in Poster (v3.1)."""

        halls, tables = poster_floor(partner_id)
        if hall.pk in halls:
            raise FloorPlanError(_("Зал «{hall}» приходит из Poster — расставляйте столы там.",
                                   hall=hall.name))
        placed = {str(item.get("table")) for item in placements if isinstance(item, dict)}
        if any(pk.hex in placed or str(pk) in placed for pk in tables):
            raise FloorPlanError(_("Стол из Poster ставится на схему в Poster."))


BOOKING_FIELDS = ("table", "starts_at", "minutes", "guests", "customer_code", "name", "phone",
                  "comment")


class ReservationForm(forms.ModelForm):
    """The guest's customer code (PQ-056) is not a column: the service finds
    the guest by it. With a code the name and phone may stay empty — the
    service takes them from the guest's profile."""

    customer_code = forms.CharField(
        label=_lazy("Код клиента"), required=False, max_length=32,
        help_text=_lazy("Необязательно. Гость с ботом: имя и телефон подтянутся из профиля, "
                        "при «Пришли» за стол сядет он сам, бот пришлёт подтверждение "
                        "и напоминание."),
    )

    class Meta:
        model = Reservation
        fields = ("partner", "table", "starts_at", "minutes", "guests", "name", "phone", "comment")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in ("name", "phone"):
            if field in self.fields:
                self.fields[field].required = False
        if "customer_code" in self.fields and self.instance.guest_id:
            self.fields["customer_code"].initial = self.instance.guest.customer_code


@admin.register(Reservation)
class ReservationAdmin(ObjectActionsMixin, ScopedAdminMixin):
    """«Бронь» (PQ-052, step 3). The form is checked and saved by
    ``apps/tables/reservations.py`` — the same rules as on the staff screen
    (no double booking, the venue's table, who may book); «Пришли», «Не
    пришли», «Отменить» are buttons. A booking is never deleted by the venue:
    it is cancelled."""

    admin_section = AdminSection.TABLES
    allow_partner_delete = False
    object_action_errors = (ReservationError,)
    form = ReservationForm
    list_display = ("starts_at", "table", "name", "phone", "guests", "minutes", "status")
    list_filter = ("status", "partner")
    search_fields = ("name", "phone", "comment")
    date_hierarchy = "starts_at"
    ordering = ("-starts_at",)
    list_select_related = ("table", "partner")
    readonly_fields = ("status", "ends_at", "visit", "created_by", "closed_by", "closed_at")

    def get_fields(self, request, obj=None):
        own = ("partner", *BOOKING_FIELDS) if self.is_platform_admin(request) else BOOKING_FIELDS
        if obj is None:
            return own
        return (*own, *self.readonly_fields)

    def get_readonly_fields(self, request, obj=None):
        if obj is not None and obj.status != Reservation.Status.BOOKED:
            return (*BOOKING_FIELDS, "partner", *self.readonly_fields)
        return self.readonly_fields

    def has_add_permission(self, request, obj=None):
        return super().has_add_permission(request) and self.module_on(
            request, "module_reservations_enabled"
        )

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        admin_page = self

        class ServiceForm(form):
            """Saved by the service at the end of validation: its refusal is
            the form's error, and nothing is written."""

            def _post_clean(self):
                super()._post_clean()
                if self.errors:
                    return
                admin_page._save_through_service(request, self, obj)

        return ServiceForm

    def _save_through_service(self, request, form, obj) -> None:
        data = form.cleaned_data
        partner_id = (
            data["partner"].id if self.is_platform_admin(request) and data.get("partner")
            else obj.partner_id if obj is not None else self.get_partner_scope_id(request)
        )
        fields = {
            "partner_id": partner_id, "actor": request.user,
            "table_id": data["table"].id if data.get("table") else None,
            "starts_at": data["starts_at"], "minutes": data["minutes"],
            "guests": data["guests"], "name": data["name"], "phone": data["phone"],
            "comment": data.get("comment", ""), "customer_code": data.get("customer_code", ""),
        }
        try:
            if obj is None:
                form.saved_booking = create_reservation(**fields)
            else:
                form.saved_booking = update_reservation(reservation_id=obj.id, **fields)
        except ReservationError as exc:
            form.add_error(None, str(exc))

    def save_model(self, request, obj, form, change):
        # Already written by the service in the form's validation.
        saved = form.saved_booking
        obj.pk, obj.partner_id, obj.ends_at = saved.pk, saved.partner_id, saved.ends_at
        obj._state.adding = False

    def get_list_display(self, request):
        list_display = super().get_list_display(request)
        if self.has_change_permission(request):
            return (*list_display[:1], "next_step", *list_display[1:])
        return list_display

    def _actions(self, obj) -> list[ObjectAction]:
        from django.utils import timezone

        if obj.status != Reservation.Status.BOOKED:
            return []
        actions = [ObjectAction("seat", _("Пришли"), "how_to_reg", style="primary")]
        if timezone.now() >= obj.starts_at:
            actions.append(ObjectAction("no_show", _("Не пришли"), "person_off"))
        actions.append(ObjectAction(
            "cancel", _("Отменить бронь"), "event_busy", style="danger",
            confirm=_("Отменить бронь «{name}»?", name=obj.name),
        ))
        return actions

    def get_object_actions(self, request, obj):
        return self._actions(obj)

    def run_object_action(self, request, obj, code, data):
        if code == "seat":
            booking = seat_reservation(partner_id=obj.partner_id, actor=request.user,
                                       reservation_id=obj.id)
            return _("Стол {table}: гости пришли, визит открыт.", table=booking.table.number)
        status = {"no_show": Reservation.Status.NO_SHOW,
                  "cancel": Reservation.Status.CANCELED}[code]
        booking = mark_reservation(partner_id=obj.partner_id, actor=request.user,
                                   reservation_id=obj.id, status=status)
        return _("Бронь отмечена: «{status}».", status=booking.get_status_display())

    @admin.display(description=_lazy("Код клиента"))
    def customer_code(self, obj):
        """Shown when the booking is closed and the form is read-only."""

        return obj.guest.customer_code if obj.guest_id else "—"

    @admin.display(description=_lazy("Следующий шаг"))
    def next_step(self, obj):
        actions = self._actions(obj)
        return self.object_action_button(obj, actions[0]) if actions else "—"
