"""Poster pages of Admin (PQ-058).

The venue sees «Настройки» → «Poster»: its connection and the log of orders
sent to Poster (a tab there); references and the webhook inbox are the
platform's. Nothing is edited in a form: «Подключить Poster», the choice of
the spot and «Отключить Poster» are POST buttons that call
``apps/integrations/poster/services.py`` (step 2); «Обновить меню» brings
the menu now (``menu_sync.sync_menu``, step 3), as the choice of the spot
does. With tables on, the table's buttons (v3.2): how its orders come to the
register and the waiter of them. The access token is on no page.

The platform's «Заявки из Poster» (8.3в): installations from Poster's catalog
that wait for a venue; the platform chooses the venue it made and links the
installation by a button (``services.link_installation``).
"""

from django.contrib import admin, messages
from django.http import HttpResponseNotAllowed, HttpResponseRedirect
from django.urls import path

from apps.integrations.poster.floor_sync import tables_on
from apps.integrations.poster.menu_sync import PosterSyncError, sync_menu
from apps.integrations.poster.models import (
    PosterConnection,
    PosterInstallation,
    PosterOrderPush,
    PosterRef,
    PosterWebhookEvent,
)
from apps.integrations.poster.selectors import table_waiter
from apps.integrations.poster.services import (
    PosterConnectError,
    choose_spot,
    choose_waiter,
    disconnect,
    link_installation,
    may_manage_poster,
    poster_configured,
    refresh_waiters,
    set_menu_mode,
    set_table_accept,
    start_connection,
)
from apps.integrations.poster.stock_sync import set_dish_mode, set_stock_mode
from apps.integrations.poster.views import bring_menu
from apps.users.constants import AdminSection
from core.admin_mixins import ObjectAction, ObjectActionsMixin, ScopedAdminMixin
from core.i18n import _
from core.i18n import gettext_lazy as _lazy


class _ReadOnlyLog:
    """Rows written by the integration only: nobody adds, edits or deletes
    them in Admin."""

    allow_partner_add = False
    allow_partner_delete = False

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        if obj is not None:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PosterConnection)
class PosterConnectionAdmin(ObjectActionsMixin, ScopedAdminMixin):
    admin_section = AdminSection.PARTNER_PROFILE
    single_record = True
    allow_partner_add = False
    allow_partner_delete = False
    object_action_errors = (PosterConnectError, PosterSyncError)
    change_form_outer_before_template = "admin/poster/connection_actions.html"
    list_before_template = "admin/poster/connect.html"
    list_display = ("account", "spot_id", "status", "last_synced_at", "partner")
    list_filter = ("partner", "status")
    exclude = ("access_token_encrypted",)
    fields = (
        "partner",
        "status",
        "account",
        "account_number",
        "spot_id",
        "tariff",
        "available_spots",
        "token_expires_at",
        "connected_by",
        "last_synced_at",
        "menu_changed_at",
        "menu_mode",
        "hide_out_of_stock",
        "hide_short_dishes",
        "stock_synced_at",
        "table_accept",
        "table_waiter_label",
        "poster_user_id",
        "poster_user_name",
        "available_waiters",
        "last_error",
        "last_error_at",
        "created_at",
        "updated_at",
    )
    # The venue reads names, not Poster's raw answers (the tariff, the spots).
    venue_fields = (
        "status",
        "account",
        "account_number",
        "spot_label",
        "spots_label",
        "token_expires_at",
        "connected_by",
        "last_synced_at",
        "menu_changed_at",
        "menu_mode",
        "hide_out_of_stock",
        "hide_short_dishes",
        "stock_synced_at",
        "table_accept",
        "table_waiter_label",
        "last_error",
        "last_error_at",
        "created_at",
        "updated_at",
    )
    readonly_fields = (*fields, "spot_label", "spots_label")

    def get_fields(self, request, obj=None):
        return self.fields if self.is_platform_admin(request) else self.venue_fields

    @staticmethod
    def _spot_text(spot: dict) -> str:
        return f"{spot.get('name') or spot.get('spot_id')} ({spot.get('spot_id')})"

    @admin.display(description=_lazy("Точка Poster"))
    def spot_label(self, obj):
        if obj.spot_id is None:
            return "—"
        for spot in obj.available_spots or []:
            if spot.get("spot_id") == obj.spot_id:
                return self._spot_text(spot)
        return str(obj.spot_id)

    @admin.display(description=_lazy("Официант заказов со стола"))
    def table_waiter_label(self, obj):
        waiter = table_waiter(obj)
        if waiter is None:
            return _("— (выберите кнопкой над страницей)")
        if obj.table_waiter_id:
            return waiter[1] or str(waiter[0])
        return _("{name} — подключил Poster", name=waiter[1] or waiter[0])

    @admin.display(description=_lazy("Точки аккаунта"))
    def spots_label(self, obj):
        return ", ".join(self._spot_text(spot) for spot in obj.available_spots or []) or "—"

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        """The form shows the record only; it never writes it."""

    # --- «Подключить Poster» ------------------------------------------------

    def get_urls(self):
        opts = self.model._meta
        return [
            path(
                "connect/",
                self.admin_site.admin_view(self.connect_view),
                name=f"{opts.app_label}_{opts.model_name}_connect",
            ),
            *super().get_urls(),
        ]

    def connect_view(self, request):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        back = HttpResponseRedirect(self._admin_url("changelist"))
        partner_id = self.get_partner_scope_id(request)
        if partner_id is None or not self.has_view_permission(request):
            messages.warning(request, _("Подключить Poster можно из Admin заведения."))
            return back
        try:
            address = start_connection(
                session=request.session, user=request.user, partner_id=partner_id,
            )
        except PosterConnectError as exc:
            messages.warning(request, str(exc))
            return back
        return HttpResponseRedirect(address)

    def _connect_context(self, request, connection=None) -> dict:
        partner_id = self.get_partner_scope_id(request)
        if partner_id is None or not may_manage_poster(request.user, partner_id):
            return {}
        if not poster_configured():
            return {"poster_not_configured": True}
        working = connection is not None and (
            connection.status != PosterConnection.Status.DISCONNECTED
        )
        return {
            "poster_connect_url": self._admin_url("connect"),
            "poster_connect_label": _("Подключить заново") if working else _("Подключить Poster"),
        }

    def changelist_view(self, request, extra_context=None):
        extra_context = {**(extra_context or {}), **self._connect_context(request)}
        return super().changelist_view(request, extra_context)

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        connection = self.get_object(request, object_id) if object_id else None
        if request.method == "GET" and connection is not None and (
            connection.status == PosterConnection.Status.ACTIVE
        ):
            # Step 7 and v2 (owner 2026-11-20, 2026-11-24): what checkout offers meanwhile.
            messages.info(request, _(
                "Пока Poster работает, самовывоз и доставка — без бонусов Botera: касса их не "
                "принимает. Заказ с оплатой переводом приходит на кассу оплаченным: кассир "
                "проверяет поступление и принимает заказ — это и есть подтверждение перевода."
            ))
        extra_context = {
            **(extra_context or {}),
            **self._connect_context(request, connection),
            "show_save": False,
            "show_save_and_continue": False,
            "show_save_and_add_another": False,
            "show_delete": False,
        }
        return super().changeform_view(request, object_id, form_url, extra_context)

    # --- choosing the spot, disconnecting -------------------------------------

    def get_object_actions(self, request, obj):
        if not may_manage_poster(request.user, obj.partner_id):
            return []
        actions = []
        if obj.status == PosterConnection.Status.PENDING_SPOT and obj.access_token_encrypted:
            actions.extend(
                ObjectAction(
                    code=f"spot:{spot['spot_id']}",
                    label=_("Это точка «{spot}»", spot=spot.get("name") or spot["spot_id"]),
                    icon="storefront",
                    style="primary",
                )
                for spot in obj.available_spots or []
            )
        if obj.status == PosterConnection.Status.ACTIVE:
            actions.append(ObjectAction(
                code="sync", label=_("Обновить меню"), icon="sync", style="primary",
            ))
        if obj.status != PosterConnection.Status.DISCONNECTED:
            actions.append(self._menu_mode_action(obj))
        if obj.status == PosterConnection.Status.ACTIVE:
            actions.append(self._stock_action(obj))
            actions.append(self._dish_action(obj))
        if obj.status == PosterConnection.Status.ACTIVE and tables_on(obj.partner_id):
            actions.extend(self._table_actions(obj))
        if obj.status != PosterConnection.Status.DISCONNECTED:
            actions.append(ObjectAction(
                code="disconnect",
                label=_("Отключить Poster"),
                icon="link_off",
                style="danger",
                confirm=_(
                    "Заказы перестанут уходить в Poster, меню в Botera останется. Отключить?"
                ),
            ))
        return actions

    @staticmethod
    def _menu_mode_action(obj) -> ObjectAction:
        """The switch to the other «Меню в боте» (step 7)."""

        if obj.menu_mode == PosterConnection.MenuMode.WITH_OWN:
            return ObjectAction(
                code=f"menu:{PosterConnection.MenuMode.POSTER}",
                label=_("Показывать только меню Poster"),
                icon="filter_alt",
                confirm=_(
                    "В самовывозе и доставке гости перестанут видеть позиции и добавки Botera, "
                    "которых нет в Poster. Показывать только меню Poster?"
                ),
            )
        return ObjectAction(
            code=f"menu:{PosterConnection.MenuMode.WITH_OWN}",
            label=_("Показывать и свои позиции Botera"),
            icon="add_circle",
            confirm=_(
                "Гости увидят и позиции Botera, которых нет в Poster. Заказ с ними в Poster не "
                "уйдёт: персонал получит сообщение и внесёт его на кассу сам. Показывать?"
            ),
        )

    @staticmethod
    def _stock_action(obj) -> ObjectAction:
        """Poster's stock → «нет в наличии» (owner 2026-12-10)."""

        if obj.hide_out_of_stock:
            return ObjectAction(
                code="stock:off",
                label=_("Не скрывать по складу Poster"),
                icon="inventory",
                confirm=_(
                    "Товары, которые скрыл склад Poster, снова будут в продаже. «Учитывать "
                    "остаток» Botera у позиций из Poster останется выключенным — включите его "
                    "у нужных позиций сами. Не скрывать?"
                ),
            )
        return ObjectAction(
            code="stock:on",
            label=_("Скрывать то, чего нет на складе Poster"),
            icon="inventory_2",
            confirm=_(
                "Товары Poster и их размеры с остатком 0 и меньше на складе точки гость не "
                "увидит, пока их снова не станет; блюда по техкарте — как раньше. Остаток "
                "Botera у позиций из Poster перестанет учитываться — его ведёт Poster. "
                "Включайте, если ведёте склад в Poster. Включить?"
            ),
        )

    @staticmethod
    def _dish_action(obj) -> ObjectAction:
        """Dishes by Poster's stock of their ingredients (warehouse step 7)."""

        if obj.hide_short_dishes:
            return ObjectAction(
                code="dishes:off",
                label=_("Не скрывать блюда по ингредиентам Poster"),
                icon="restaurant",
                confirm=_("Блюда, которые скрыла нехватка ингредиентов, снова будут в "
                          "продаже. Не скрывать?"),
            )
        return ObjectAction(
            code="dishes:on",
            label=_("Скрывать блюда, когда на складе Poster не хватает ингредиента"),
            icon="no_meals",
            confirm=_(
                "Блюдо по техкарте Poster гость не увидит, пока какого-то ингредиента или "
                "полуфабриката на складе точки меньше, чем нужно на порцию. Склад ведёт "
                "Poster, Botera только читает. Включайте, если ведёте в Poster склад "
                "ингредиентов. Включить?"
            ),
        )

    @staticmethod
    def _table_actions(obj) -> list[ObjectAction]:
        """The table through Poster (v3.2): how its orders come to the
        register, the employees and the waiter."""

        if obj.table_accept == PosterConnection.TableAccept.AUTO:
            accept = ObjectAction(
                code=f"accept:{PosterConnection.TableAccept.WAIT}",
                label=_("Заказ со стола — ждёт «Прийняти»"),
                icon="notifications_active",
                confirm=_(
                    "Заказ со стола придёт на кассу со звуком и кнопками «Прийняти» / "
                    "«Відхилити»; стол кассир выберет сам — Botera напишет его первым в "
                    "комментарии. Так и сделать?"
                ),
            )
        else:
            accept = ObjectAction(
                code=f"accept:{PosterConnection.TableAccept.AUTO}",
                label=_("Заказ со стола — сразу в чек"),
                icon="bolt",
                confirm=_(
                    "Заказ со стола сразу станет чеком на нужном столе — без звука и без "
                    "«Прийняти» на кассе; персонал узнает о нём из «Нового заказа» в Telegram. "
                    "Так и сделать?"
                ),
            )
        actions = [accept, ObjectAction(
            code="waiters", label=_("Обновить сотрудников Poster"), icon="group",
        )]
        current = table_waiter(obj)
        actions.extend(
            ObjectAction(
                code=f"waiter:{waiter['user_id']}",
                label=_("Официант со стола: {name}", name=waiter.get("name"))
                + (f" ({waiter['role']})" if waiter.get("role") else ""),
                icon="person",
            )
            for waiter in obj.available_waiters or []
            if not (current and obj.table_waiter_id and waiter.get("user_id") == current[0])
        )
        return actions

    def run_object_action(self, request, obj, code, data):
        if code.startswith("accept:"):
            connection = set_table_accept(
                connection_id=obj.pk, user=request.user, mode=code.removeprefix("accept:"),
            )
            return _("Заказ со стола: {mode}.", mode=connection.get_table_accept_display())
        if code == "waiters":
            connection = refresh_waiters(connection_id=obj.pk, user=request.user)
            return _("Сотрудников Poster с доступом к кассе: {count}.",
                     count=len(connection.available_waiters or []))
        if code.startswith("waiter:"):
            connection = choose_waiter(
                connection_id=obj.pk, user=request.user, waiter_id=code.removeprefix("waiter:"),
            )
            return _("Официант заказов со стола: {name}.", name=connection.table_waiter_name)
        if code in ("stock:on", "stock:off"):
            connection = set_stock_mode(
                connection_id=obj.pk, user=request.user, on=code == "stock:on",
            )
            if connection.hide_out_of_stock:
                return _(
                    "Склад Poster включён: товары без остатка скрываются. Склад читается после "
                    "меню и через минуту после изменений в Poster."
                )
            return _("Склад Poster больше не скрывает позиции.")
        if code in ("dishes:on", "dishes:off"):
            connection = set_dish_mode(
                connection_id=obj.pk, user=request.user, on=code == "dishes:on",
            )
            if connection.hide_short_dishes:
                return _(
                    "Блюда скрываются, когда на складе Poster не хватает ингредиента на "
                    "порцию. Меню с техкартами и склад читаются сейчас и после изменений в "
                    "Poster."
                )
            return _("Блюда больше не скрываются по ингредиентам Poster.")
        if code.startswith("menu:"):
            connection = set_menu_mode(
                connection_id=obj.pk, user=request.user, mode=code.removeprefix("menu:"),
            )
            return _("Меню в боте: {mode}.", mode=connection.get_menu_mode_display())
        if code == "disconnect":
            disconnect(connection_id=obj.pk, user=request.user)
            return _("Poster отключён.")
        if code == "sync":
            report = sync_menu(connection_id=obj.pk, user=request.user)
            for note in report.notes():
                messages.warning(request, note)
            return report.summary()
        spot_id = code.removeprefix("spot:")
        connection = choose_spot(connection_id=obj.pk, user=request.user, spot_id=spot_id)
        spot = next(
            (item.get("name") for item in connection.available_spots
             if item.get("spot_id") == connection.spot_id),
            connection.spot_id,
        )
        bring_menu(request, connection)
        return _("Заведение работает с точкой Poster «{spot}».", spot=spot)


@admin.register(PosterOrderPush)
class PosterOrderPushAdmin(_ReadOnlyLog, ScopedAdminMixin):
    admin_section = AdminSection.ORDERS
    service_table = True
    list_display = ("order", "status", "attempts", "sent_at", "incoming_order_id", "attention",
                    "partner")
    list_filter = ("partner", "status")
    search_fields = ("order__public_id",)
    fields = (
        "partner",
        "order",
        "status",
        "attempts",
        "claimed_at",
        "sent_at",
        "incoming_order_id",
        "transaction_id",
        "poster_status",
        "check_status",
        "pay_type",
        "poster_sum",
        "poster_payed_sum",
        "poster_rounding",
        "attention",
        "last_error",
        "created_at",
        "updated_at",
    )
    readonly_fields = fields


@admin.register(PosterRef)
class PosterRefAdmin(_ReadOnlyLog, ScopedAdminMixin):
    platform_only = True
    list_display = ("kind", "poster_id", "object_id", "removed_in_poster", "partner")
    list_filter = ("partner", "kind", "removed_in_poster")
    search_fields = ("poster_id",)
    fields = ("partner", "kind", "poster_id", "object_id", "removed_in_poster", "no_discount",
              "stock_id", "out_of_stock",
              "created_at", "updated_at")
    readonly_fields = fields


@admin.register(PosterWebhookEvent)
class PosterWebhookEventAdmin(_ReadOnlyLog, ScopedAdminMixin):
    platform_only = True
    list_display = ("created_at", "account", "entity", "action", "entity_id", "status", "partner")
    list_filter = ("status", "entity", "action")
    search_fields = ("account", "entity_id")
    fields = ("partner", "account", "entity", "entity_id", "action", "event_time", "status",
              "processed_at", "error", "payload", "dedupe_key", "created_at", "updated_at")
    readonly_fields = fields


@admin.register(PosterInstallation)
class PosterInstallationAdmin(ObjectActionsMixin, ScopedAdminMixin):
    """«Заявки из Poster» (8.3в): the platform's. Only the venue to link is
    chosen in the form, and only while the installation waits; «Подключить»
    links it through the service, as the owner's page does."""

    platform_only = True
    scope_partner_field = None
    allow_partner_add = False
    object_action_errors = (PosterConnectError,)
    list_display = ("created_at", "account", "venue_name", "contact_name", "contact_phone",
                    "status", "partner")
    list_filter = ("status",)
    search_fields = ("account", "venue_name", "contact_name", "contact_phone")
    fields = (
        "status", "account", "account_number", "spots_label", "poster_user_name",
        "venue_name", "contact_name", "contact_phone", "comment", "requested_at",
        "partner", "linked_by", "linked_at", "created_at",
    )

    def has_add_permission(self, request):
        return False

    def get_readonly_fields(self, request, obj=None):
        readonly = [name for name in self.fields if name != "partner"]
        if obj is None or obj.status not in PosterInstallation.WAITING:
            readonly.append("partner")
        return readonly

    @admin.display(description=_lazy("Точки аккаунта"))
    def spots_label(self, obj):
        return ", ".join(spot.get("name", "") for spot in obj.available_spots or [])

    def get_object_actions(self, request, obj):
        if obj.status not in PosterInstallation.WAITING or obj.partner_id is None:
            return []
        return [ObjectAction(
            code="link",
            label=_("Подключить к заведению «{venue}»", venue=obj.partner.name),
            icon="link",
            style="primary",
            confirm=_("Заказы заведения пойдут на кассу этого Poster. Подключить?"),
        )]

    def run_object_action(self, request, obj, code, data):
        connection = link_installation(installation_id=obj.pk, user=request.user,
                                       partner_id=obj.partner_id)
        if connection.status == PosterConnection.Status.ACTIVE:
            bring_menu(request, connection)
        return _("Poster подключён к заведению «{venue}».", venue=obj.partner.name)
