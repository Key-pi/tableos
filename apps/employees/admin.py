import uuid
from datetime import date, timedelta
from urllib.parse import urlencode

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from unfold.admin import TabularInline
from unfold.widgets import UnfoldAdminSelectWidget

from apps.employees.forms import EmployeeProfileAdminForm
from apps.employees.invites import (
    StaffInviteError,
    create_staff_invite,
    decide_staff_invite,
    invite_link,
    revoke_staff_invite,
    roles_invitable_by,
)
from apps.employees.models import (
    EmployeeProfile,
    EmployeeRate,
    Payroll,
    StaffInvite,
    StaffShift,
    WorkPeriod,
)
from apps.employees.payroll import cells, columns, payroll, payroll_file, presets, totals
from apps.employees.rates import BEGINNING, RatesError, change_rates, rate_on, today_of
from apps.employees.schedule import (
    WEEKDAYS,
    ScheduleError,
    copy_week,
    delete_shift,
    employee_name,
    places_label,
    save_shift,
    time_label,
    venue_zone,
    waiters_by_tables,
    week_grid,
    week_start,
)
from apps.employees.timesheet import (
    TimesheetError,
    add_period,
    edit_period,
    late_after,
    week_sheet,
)
from apps.partners.models import Partner
from apps.partners.networks import bot_for_partner
from apps.users.admin import is_owner_user
from apps.users.constants import AdminSection
from apps.users.models import User
from core.admin_mixins import RecordsInlineMixin, ScopedAdminMixin, is_partner_owner_or_superuser
from core.i18n import _
from core.i18n import gettext_lazy as _lazy


class EmployeeRateInline(RecordsInlineMixin, TabularInline):
    """«История ставок» (PQ-066): read only; a new rate comes from the card's
    rate fields with «Новая ставка действует с»."""

    admin_section = AdminSection.EMPLOYEES
    model = EmployeeRate
    extra = 0
    can_delete = False
    fields = ("since", "hourly_rate", "commission_rate", "created_by", "created_at")
    readonly_fields = fields
    verbose_name_plural = _lazy("История ставок")

    @admin.display(description=_lazy("С даты"))
    def since(self, obj) -> str:
        return _("с начала") if obj.valid_from <= BEGINNING else f"{obj.valid_from:%d.%m.%Y}"


@admin.register(EmployeeProfile)
class EmployeeProfileAdmin(ScopedAdminMixin):
    admin_section = AdminSection.EMPLOYEES
    form = EmployeeProfileAdminForm
    inlines = (EmployeeRateInline,)
    list_display = (
        "user",
        "partner",
        "telegram_binding",
        "title",
        "rate_now",
        "percent_now",
        "bot_notifications_enabled",
        "notify_on_order_created",
        "notify_on_order_status_changed",
        "notify_on_guest_calls",
        "notify_on_billing_requests",
        "can_adjust_bills",
        "is_active",
        "mirrored_from",
    )
    list_filter = ("partner", "is_active")
    search_fields = (
        "user__username",
        "user__first_name",
        "user__last_name",
        "partner__name",
        "telegram_account__username",
        "telegram_account__telegram_id",
    )
    fieldsets = (
        (
            None,
            {
                "fields": (
                    "partner",
                    "user",
                    "telegram_id",
                    "telegram_username",
                    "title",
                    "is_active",
                )
            },
        ),
        (
            _lazy("Права в счетах"),
            {
                "fields": ("can_adjust_bills",),
                "description": (
                    _lazy("Изменение и аннулирование счетов. Выдаёт только владелец заведения.")
                ),
            },
        ),
        (
            _lazy("Оплата труда"),
            {
                "fields": (
                    "hourly_rate",
                    "commission_rate",
                    "rates_from",
                )
            },
        ),
        (
            _lazy("Уведомления в боте"),
            {
                "fields": (
                    "bot_notifications_enabled",
                    "notify_on_order_created",
                    "notify_on_order_status_changed",
                    "notify_on_guest_calls",
                    "notify_on_billing_requests",
                    (
                        "notify_channel_table",
                        "notify_channel_pickup",
                        "notify_channel_delivery",
                        "notify_channel_shipping",
                    ),
                ),
                "description": (
                    _lazy("Какие рабочие уведомления сотрудник получает в Telegram-боте.")
                ),
            },
        ),
    )

    def has_change_permission(self, request, obj=None):
        if obj is not None and not self._may_touch(request, obj):
            return False
        if obj is not None and obj.mirrored_from_id is not None:
            # A copy of the network owner's or manager's own profile (PQ-047):
            # its settings come from that profile and would be overwritten.
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and not self._may_touch(request, obj):
            return False
        if obj is not None and obj.mirrored_from_id is not None:
            return False  # switched off by itself when access to the venue goes
        return super().has_delete_permission(request, obj)

    @staticmethod
    def _may_touch(request, employee) -> bool:
        # AA-036: only the owner changes the owner's staff profile (it carries
        # the owner's bot access and security alerts).
        return is_partner_owner_or_superuser(request.user) or not is_owner_user(employee.user)

    def get_form(self, request, obj=None, change=False, **kwargs):
        form_class = super().get_form(request, obj, change, **kwargs)

        class RequestBoundEmployeeProfileAdminForm(form_class):
            def __init__(self, *args, **form_kwargs):
                form_kwargs["actor_user"] = request.user
                super().__init__(*args, **form_kwargs)

        return RequestBoundEmployeeProfileAdminForm

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if obj is None:  # a new employee: the card's rate, no date yet
            return [(name, {**options, "fields": tuple(
                field for field in options["fields"] if field != "rates_from")})
                for name, options in fieldsets]
        if obj.mirrored_from_id:
            # A network copy (PQ-047): the person's one rate, set at their point.
            return [(name, {"fields": ("rate_now", "percent_now"), "description": _lazy(
                "Ставка сотрудника сети — одна: её меняют на его основной точке.")})
                if "hourly_rate" in options["fields"] else (name, options)
                for name, options in fieldsets]
        return fieldsets

    def save_model(self, request, obj, form, change):
        """A changed rate goes through ``apps/employees/rates.py`` with its
        date; the card itself keeps the rate in force today."""

        changed = change and {"hourly_rate", "commission_rate"} & set(form.changed_data)
        if changed:
            new = (obj.hourly_rate, obj.commission_rate)
            obj.hourly_rate = form.initial["hourly_rate"]
            obj.commission_rate = form.initial["commission_rate"]
        super().save_model(request, obj, form, change)
        if changed:
            try:
                change_rates(partner_id=obj.partner_id, employee_id=obj.pk,
                             hourly_rate=new[0], commission_rate=new[1],
                             valid_from=form.cleaned_data.get("rates_from")
                             or today_of(obj.partner), actor=request.user)
            except RatesError as exc:
                # Not «сохранено» next to it: back to the card (review 2026-12-11).
                self.message_user(request, str(exc), messages.ERROR)
                request._rates_refused = True

    def response_change(self, request, obj):
        if getattr(request, "_rates_refused", False):
            return redirect(request.path)
        return super().response_change(request, obj)

    @admin.display(description=_lazy("Ставка в час"))
    def rate_now(self, obj: EmployeeProfile):
        return rate_on(obj, today_of(obj.partner))[0]

    @admin.display(description=_lazy("Процент с продаж"))
    def percent_now(self, obj: EmployeeProfile):
        return rate_on(obj, today_of(obj.partner))[1]

    @admin.display(description="Telegram")
    def telegram_binding(self, obj: EmployeeProfile) -> str:
        if obj.telegram_account_id is None:
            return _("Не привязан")
        username = f"@{obj.telegram_account.username}" if obj.telegram_account.username else "-"
        return f"{obj.telegram_account.telegram_id} / {username}"


class StaffInviteForm(forms.ModelForm):
    """Only the role: the link and everything else come from the service."""

    class Meta:
        model = StaffInvite
        fields = ("role",)


@admin.register(StaffInvite)
class StaffInviteAdmin(ScopedAdminMixin):
    """Staff invite links (PQ-046): issued here or in the bot; every change
    goes through apps/employees/invites.py."""

    admin_section = AdminSection.EMPLOYEES
    form = StaffInviteForm
    list_display = ("role_label", "status", "person", "created_by", "created_at", "expires_at")
    list_filter = ("status",)
    actions = ("confirm_invites", "reject_invites", "revoke_invites")
    readonly_fields = (
        "link",
        "role_label",
        "status",
        "person",
        "created_by",
        "expires_at",
        "decided_by",
        "decided_at",
        "employee",
    )

    def has_add_permission(self, request):
        # A link belongs to one venue: issued by its people, not by the platform.
        return super().has_add_permission(request) and not self.is_platform_admin(request)

    def has_delete_permission(self, request, obj=None):
        return False  # the history stays; «Отменить» stops a link

    def get_fields(self, request, obj=None):
        if obj is None:
            return ("role",)
        return self.readonly_fields

    def get_form(self, request, obj=None, change=False, **kwargs):
        form_class = super().get_form(request, obj, change=change, **kwargs)
        if obj is not None:
            return form_class
        roles = roles_invitable_by(request.user, self.get_partner_scope_id(request))

        class RoleForm(form_class):
            def __init__(self, *args, **form_kwargs):
                super().__init__(*args, **form_kwargs)
                self.fields["role"] = forms.ChoiceField(
                    label=_lazy("Роль"),
                    choices=[(role, User.Role(role).label) for role in roles],
                    widget=UnfoldAdminSelectWidget,
                )

        return RoleForm

    def save_model(self, request, obj, form, change):
        if change:
            return
        try:
            invite = create_staff_invite(
                partner_id=self.get_partner_scope_id(request),
                actor=request.user,
                role=form.cleaned_data["role"],
            )
        except StaffInviteError as exc:
            raise PermissionDenied(str(exc)) from exc
        # The admin's "added" message and redirect use this object.
        obj.__dict__.update({k: v for k, v in invite.__dict__.items() if k != "_state"})
        obj._state.adding = False

    @admin.display(description=_lazy("Роль"))
    def role_label(self, obj: StaffInvite) -> str:
        return User.Role(obj.role).label

    @admin.display(description=_lazy("Кто нажал"))
    def person(self, obj: StaffInvite) -> str:
        account = obj.claimed_by
        if account is None:
            return "—"
        name = " ".join(part for part in (account.first_name, account.last_name) if part)
        return f"{name} @{account.username}".strip() if account.username else name or "—"

    @admin.display(description=_lazy("Ссылка для сотрудника"))
    def link(self, obj: StaffInvite) -> str:
        if obj.status != StaffInvite.Status.PENDING:
            return "—"
        bot = bot_for_partner(obj.partner_id)  # own, else the network's (PQ-047)
        if bot is None or not bot.username:
            return _("Сначала добавьте бота в «Боты».")
        return invite_link(obj.code, bot.username)

    def _decide(self, request, queryset, action):
        done = 0
        for invite in queryset:
            try:
                action(invite)
            except StaffInviteError as exc:
                self.message_user(request, str(exc), level=messages.WARNING)
            else:
                done += 1
        if done:
            self.message_user(request, _("Готово: {count}.", count=done))

    @admin.action(description=_lazy("Подтвердить сотрудника"))
    def confirm_invites(self, request, queryset):
        self._decide(request, queryset, lambda invite: decide_staff_invite(
            partner_id=invite.partner_id, invite_id=invite.id, actor=request.user, accept=True
        ))

    @admin.action(description=_lazy("Отклонить"))
    def reject_invites(self, request, queryset):
        self._decide(request, queryset, lambda invite: decide_staff_invite(
            partner_id=invite.partner_id, invite_id=invite.id, actor=request.user, accept=False
        ))

    @admin.action(description=_lazy("Отменить ссылку"))
    def revoke_invites(self, request, queryset):
        self._decide(request, queryset, lambda invite: revoke_staff_invite(
            partner_id=invite.partner_id, invite_id=invite.id, actor=request.user
        ))


class ShiftForm(forms.Form):
    """A shift as the owner writes it: who, which day, from, until."""

    employee = forms.ModelChoiceField(
        queryset=EmployeeProfile.objects.none(), label=_lazy("Сотрудник"),
        widget=UnfoldAdminSelectWidget,
    )
    day = forms.DateField(label=_lazy("День"), widget=forms.DateInput(attrs={"type": "date"}))
    start = forms.TimeField(label=_lazy("С"), widget=forms.TimeInput(attrs={"type": "time"}))
    end = forms.TimeField(
        label=_lazy("До"), widget=forms.TimeInput(attrs={"type": "time"}),
        help_text=_lazy("Раньше начала — значит, до следующего дня (ночная смена)."),
    )
    note = forms.CharField(max_length=120, required=False, label=_lazy("Заметка"))

    def __init__(self, *args, partner_id=None, places=False, **kwargs):
        super().__init__(*args, **kwargs)
        employees = EmployeeProfile.objects.filter(
            partner_id=partner_id, is_active=True, user__is_active=True,
        ).select_related("user")
        self.fields["employee"].queryset = employees
        self.fields["employee"].label_from_instance = employee_name
        if places:  # «Официанты по столам» (PQ-067)
            from apps.tables.models import Hall, Table

            self.fields["tables"] = forms.ModelMultipleChoiceField(
                queryset=Table.objects.filter(partner_id=partner_id, is_active=True)
                .order_by("number"),
                required=False, widget=forms.CheckboxSelectMultiple, label=_lazy("Столы"),
                help_text=_lazy("Заказы, вызовы и счета этих столов придут этому официанту, "
                                "пока он на смене."),
            )
            self.fields["tables"].label_from_instance = lambda table: (
                f"№{table.number}" + (f" {table.name}" if table.name else ""))
            self.fields["halls"] = forms.ModelMultipleChoiceField(
                queryset=Hall.objects.filter(partner_id=partner_id)
                .order_by("sort_order", "name"),
                required=False, widget=forms.CheckboxSelectMultiple,
                label=_lazy("Залы целиком"),
            )
            self.fields["halls"].label_from_instance = lambda hall: hall.name


class ScheduleAdminMixin(ScopedAdminMixin):
    """The pages of «Графики сотрудников» (PQ-066): only with the module; one
    venue (the platform picks it); a week of the venue."""

    admin_section = AdminSection.EMPLOYEES
    MODULE = "module_staff_schedule_enabled"

    def _module(self, request) -> bool:
        return self.is_platform_admin(request) or self.module_on(request, self.MODULE)

    def has_module_permission(self, request):
        return super().has_module_permission(request) and self._module(request)

    def has_view_permission(self, request, obj=None):
        return super().has_view_permission(request, obj) and self._module(request)

    def has_add_permission(self, request):
        return super().has_add_permission(request) and self._module(request)

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and self._module(request)

    def has_delete_permission(self, request, obj=None):
        return self.has_change_permission(request, obj)

    def get_actions(self, request):
        return {}

    # --- the venue and the week ---

    def _venue(self, request) -> Partner:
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

    def _week(self, request, venue) -> date:
        try:
            chosen = date.fromisoformat(request.GET.get("week", ""))
        except ValueError:
            chosen = timezone.now().astimezone(venue_zone(venue)).date()
        return week_start(chosen)

    def _url(self, request, name, venue, *args, **params) -> str:
        url = reverse(f"admin:employees_{self.model._meta.model_name}_{name}", args=args)
        if self.is_platform_admin(request):
            params["partner"] = venue.id
        return f"{url}?{urlencode(params)}" if params else url


@admin.register(StaffShift)
class StaffShiftAdmin(ScheduleAdminMixin):
    """«Персонал» → «График смен» (PQ-066, step 1): a week of the venue,
    employees by days; every change goes through
    ``apps/employees/schedule.py``."""

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_permission(request):
            raise PermissionDenied
        venue = self._venue(request)
        week = self._week(request, venue)
        if request.method == "POST" and request.POST.get("copy"):
            if not self.has_change_permission(request):
                raise PermissionDenied
            try:
                copied, skipped = copy_week(partner_id=venue.id, user=request.user, week=week)
            except ScheduleError as exc:
                self.message_user(request, str(exc), messages.ERROR)
            else:
                self.message_user(request, _(
                    "Скопировано смен: {copied}; пропущено (пересекаются или сотрудник не "
                    "активен): {skipped}.", copied=copied, skipped=skipped,
                ), messages.SUCCESS if copied else messages.WARNING)
            return redirect(self._url(request, "changelist", venue, week=week.isoformat()))
        zone = venue_zone(venue)
        today = timezone.now().astimezone(zone).date()
        days = [week + timedelta(days=offset) for offset in range(7)]
        may_change = self.has_change_permission(request)
        by_tables = waiters_by_tables(venue.id)
        rows = []
        for row in week_grid(venue, week):
            cells = []
            for day, shifts in zip(days, row.days, strict=True):
                cells.append({
                    "shifts": [{
                        "time": time_label(shift, zone), "note": shift.note,
                        "places": places_label(shift) if by_tables else "",
                        "url": self._url(request, "change", venue, shift.pk),
                    } for shift in shifts],
                    "add": self._url(request, "add", venue, employee=row.employee.pk,
                                     day=day.isoformat()) if may_change else "",
                })
            rows.append({"name": row.name, "title": row.employee.title, "cells": cells,
                         "hours": f"{row.hours:g}"})
        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": _("График смен"),
            "venue": venue,
            "venues": Partner.objects.order_by("name") if self.is_platform_admin(request) else None,
            "days": [{"label": f"{_(WEEKDAYS[day.weekday()])} {day:%d.%m}", "today": day == today}
                     for day in days],
            "rows": rows,
            "may_change": may_change,
            "week_label": f"{days[0]:%d.%m} – {days[-1]:%d.%m.%Y}",
            "previous_url": self._url(request, "changelist", venue,
                                      week=(week - timedelta(days=7)).isoformat()),
            "next_url": self._url(request, "changelist", venue,
                                  week=(week + timedelta(days=7)).isoformat()),
            "this_url": self._url(request, "changelist", venue),
            "copy_action": self._url(request, "changelist", venue, week=week.isoformat()),
        }
        return TemplateResponse(request, "admin/employees/staffshift/week.html", context)

    # --- one shift ---

    def _shift_page(self, request, venue, form, shift=None):
        return TemplateResponse(request, "admin/employees/staffshift/form.html", {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": _("Смена") if shift else _("Новая смена"),
            "form": form,
            "shift": shift,
            "venue": venue,
            "back_url": self._url(request, "changelist", venue, week=(
                week_start(shift.starts_at.astimezone(venue_zone(venue)).date()).isoformat()
                if shift else request.GET.get("day") or request.POST.get("day") or ""
            )),
            "delete_url": self._url(request, "delete", venue, shift.pk) if shift else "",
        })

    def _save(self, request, venue, shift=None):
        places = waiters_by_tables(venue.id)
        form = ShiftForm(request.POST or None, partner_id=venue.id, places=places,
                         initial=self._initial(request, venue, shift))
        if request.method == "POST" and form.is_valid():
            data = form.cleaned_data
            try:
                saved = save_shift(
                    partner_id=venue.id, user=request.user, employee_id=data["employee"].pk,
                    day=data["day"], start=data["start"], end=data["end"], note=data["note"],
                    shift_id=shift.pk if shift else None,
                    tables=[table.pk for table in data["tables"]] if places else None,
                    halls=[hall.pk for hall in data["halls"]] if places else None,
                )
            except ScheduleError as exc:
                form.add_error(None, str(exc))
            else:
                self.message_user(request, _("Смена сохранена."), messages.SUCCESS)
                week = week_start(saved.starts_at.astimezone(venue_zone(venue)).date())
                return redirect(self._url(request, "changelist", venue, week=week.isoformat()))
        return self._shift_page(request, venue, form, shift)

    def _initial(self, request, venue, shift) -> dict:
        if shift is not None:
            zone = venue_zone(venue)
            return {"employee": shift.employee_id, "day": shift.starts_at.astimezone(zone).date(),
                    "start": shift.starts_at.astimezone(zone).time(),
                    "end": shift.ends_at.astimezone(zone).time(), "note": shift.note,
                    "tables": list(shift.tables.values_list("pk", flat=True)),
                    "halls": list(shift.halls.values_list("pk", flat=True))}
        return {"employee": request.GET.get("employee"), "day": request.GET.get("day")}

    def _shift(self, request, venue, object_id):
        shift = StaffShift.objects.filter(pk=object_id, partner_id=venue.id).first() if (
            _uuid(object_id)) else None
        if shift is None:
            raise Http404
        return shift

    def add_view(self, request, form_url="", extra_context=None):
        if not self.has_add_permission(request):
            raise PermissionDenied
        return self._save(request, self._venue(request))

    def change_view(self, request, object_id, form_url="", extra_context=None):
        if not self.has_change_permission(request):
            raise PermissionDenied
        venue = self._venue(request)
        return self._save(request, venue, self._shift(request, venue, object_id))

    def delete_view(self, request, object_id, extra_context=None):
        if not self.has_change_permission(request):
            raise PermissionDenied
        venue = self._venue(request)
        shift = self._shift(request, venue, object_id)
        week = week_start(shift.starts_at.astimezone(venue_zone(venue)).date())
        if request.method != "POST":
            return redirect(self._url(request, "change", venue, shift.pk))
        try:
            delete_shift(partner_id=venue.id, user=request.user, shift_id=shift.pk)
        except ScheduleError as exc:
            self.message_user(request, str(exc), messages.ERROR)
        else:
            self.message_user(request, _("Смена удалена."), messages.SUCCESS)
        return redirect(self._url(request, "changelist", venue, week=week.isoformat()))


def _uuid(value) -> bool:
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


class PeriodForm(forms.Form):
    """A mark corrected or added by a manager: came, went, why."""

    employee = forms.ModelChoiceField(
        queryset=EmployeeProfile.objects.none(), label=_lazy("Сотрудник"),
        widget=UnfoldAdminSelectWidget,
    )
    started = forms.DateTimeField(
        label=_lazy("Пришёл"), input_formats=["%Y-%m-%dT%H:%M"],
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
    )
    ended = forms.DateTimeField(
        label=_lazy("Ушёл"), input_formats=["%Y-%m-%dT%H:%M"], required=False,
        help_text=_lazy("Пусто — сотрудник ещё на смене."),
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
    )
    reason = forms.CharField(max_length=200, label=_lazy("Причина"))

    def __init__(self, *args, partner_id=None, period=None, **kwargs):
        super().__init__(*args, **kwargs)
        if period is not None:
            del self.fields["employee"]
            return
        self.fields["employee"].queryset = EmployeeProfile.objects.filter(
            partner_id=partner_id, is_active=True, user__is_active=True,
        ).select_related("user")
        self.fields["employee"].label_from_instance = employee_name


@admin.register(WorkPeriod)
class WorkPeriodAdmin(ScheduleAdminMixin):
    """«Персонал» → «Табель» (PQ-066, step 2): the schedule and the marks of
    a week; a manager corrects or adds a mark with a reason, the history
    stays. Every change goes through ``apps/employees/timesheet.py``."""

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_permission(request):
            raise PermissionDenied
        venue = self._venue(request)
        week = self._week(request, venue)
        zone = venue_zone(venue)
        today = timezone.now().astimezone(zone).date()
        days = [week + timedelta(days=offset) for offset in range(7)]
        may_change = self.has_change_permission(request)
        rows = []
        for row in week_sheet(venue, week):
            cells = []
            for day, cell in zip(days, row.days, strict=True):
                cells.append({
                    "planned": [time_label(shift, zone) for shift in cell["shifts"]],
                    "periods": [self._period_cell(request, venue, period, zone, may_change)
                                for period in cell["periods"]],
                    "add": self._url(request, "add", venue, employee=row.employee.pk,
                                     day=day.isoformat()) if may_change else "",
                })
            rows.append({"name": row.name, "cells": cells, "planned": f"{row.planned:g}",
                         "worked": f"{row.worked:g}"})
        return TemplateResponse(request, "admin/employees/workperiod/week.html", {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": _("Табель"),
            "venue": venue,
            "venues": Partner.objects.order_by("name") if self.is_platform_admin(request) else None,
            "days": [{"label": f"{_(WEEKDAYS[day.weekday()])} {day:%d.%m}", "today": day == today}
                     for day in days],
            "rows": rows,
            "week_label": f"{days[0]:%d.%m} – {days[-1]:%d.%m.%Y}",
            "previous_url": self._url(request, "changelist", venue,
                                      week=(week - timedelta(days=7)).isoformat()),
            "next_url": self._url(request, "changelist", venue,
                                  week=(week + timedelta(days=7)).isoformat()),
            "this_url": self._url(request, "changelist", venue),
            "late_after": late_after(venue.pk),
        })

    def _period_cell(self, request, venue, period, zone, may_change) -> dict:
        marks = []
        if period.ended_at is None:
            marks.append(_("на смене"))
        if period.late:
            marks.append(_("опоздал на {minutes} мин", minutes=period.late))
        if period.shift_id is None:
            marks.append(_("вне графика"))
        if period.auto_closed:
            marks.append(_("закрыто само"))
        if list(period.edits.all()):
            marks.append(_("исправлено"))
        end = f"{period.ended_at.astimezone(zone):%H:%M}" if period.ended_at else "…"
        return {
            "time": f"{period.started_at.astimezone(zone):%H:%M}–{end}",
            "marks": ", ".join(marks),
            "url": self._url(request, "change", venue, period.pk) if may_change else "",
            "alert": bool(period.late or period.auto_closed or period.shift_id is None),
        }

    # --- one mark ---

    def _local(self, value, zone):
        return value.replace(tzinfo=zone) if value is not None else None

    def _period_page(self, request, venue, form, period=None):
        zone = venue_zone(venue)
        history = []
        if period is not None:
            for edit in period.edits.select_related("actor").order_by("-created_at"):
                def shown(moment):
                    return f"{moment.astimezone(zone):%d.%m %H:%M}" if moment else "—"
                history.append({
                    "when": f"{edit.created_at.astimezone(zone):%d.%m.%Y %H:%M}",
                    "who": (edit.actor.get_full_name().strip() or edit.actor.username)
                    if edit.actor else "—",
                    "before": f"{shown(edit.started_before)} – {shown(edit.ended_before)}",
                    "after": f"{shown(edit.started_after)} – {shown(edit.ended_after)}",
                    "reason": edit.reason,
                })
        week = (week_start(period.started_at.astimezone(zone).date()).isoformat() if period
                else request.GET.get("day") or "")
        return TemplateResponse(request, "admin/employees/workperiod/form.html", {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": _("Отметка — {name}", name=employee_name(period.employee)) if period
            else _("Новая отметка"),
            "form": form,
            "period": period,
            "history": history,
            "back_url": self._url(request, "changelist", venue, week=week),
        })

    def _save_period(self, request, venue, period=None):
        zone = venue_zone(venue)
        initial = {}
        if period is not None:
            initial = {"started": period.started_at.astimezone(zone).replace(tzinfo=None),
                       "ended": period.ended_at.astimezone(zone).replace(tzinfo=None)
                       if period.ended_at else None}
        else:
            day = request.GET.get("day") or ""
            initial = {"employee": request.GET.get("employee"),
                       "started": f"{day}T09:00" if day else None,
                       "ended": f"{day}T18:00" if day else None}
        form = PeriodForm(request.POST or None, partner_id=venue.id, period=period,
                          initial=initial)
        if request.method == "POST" and form.is_valid():
            data = form.cleaned_data
            started = self._local(data["started"].replace(tzinfo=None), zone)
            # Empty — a mark still open keeps going (review 2026-12-11).
            ended = self._local(data["ended"].replace(tzinfo=None), zone) if data["ended"] else None
            try:
                if period is None:
                    saved = add_period(partner_id=venue.id, user=request.user,
                                       employee_id=data["employee"].pk, started_at=started,
                                       ended_at=ended, reason=data["reason"])
                else:
                    saved = edit_period(partner_id=venue.id, user=request.user,
                                        period_id=period.pk, started_at=started,
                                        ended_at=ended, reason=data["reason"])
            except TimesheetError as exc:
                form.add_error(None, str(exc))
            else:
                self.message_user(request, _("Табель исправлен."), messages.SUCCESS)
                week = week_start(saved.started_at.astimezone(zone).date())
                return redirect(self._url(request, "changelist", venue, week=week.isoformat()))
        return self._period_page(request, venue, form, period)

    def add_view(self, request, form_url="", extra_context=None):
        if not self.has_add_permission(request):
            raise PermissionDenied
        return self._save_period(request, self._venue(request))

    def change_view(self, request, object_id, form_url="", extra_context=None):
        if not self.has_change_permission(request):
            raise PermissionDenied
        venue = self._venue(request)
        period = WorkPeriod.objects.filter(pk=object_id, partner_id=venue.id).select_related(
            "employee__user").first() if _uuid(object_id) else None
        if period is None:
            raise Http404
        return self._save_period(request, venue, period)

    def has_delete_permission(self, request, obj=None):
        return False  # a mark is corrected with a reason, not deleted


@admin.register(Payroll)
class PayrollAdmin(ScheduleAdminMixin):
    """«Персонал» → «Зарплата» (PQ-066, step 4): hours × rate, the percent of
    the employee's own payments, less refunds of what he earned it on — for
    any dates or a quick period, and the same as an Excel file. Read only:
    ``apps/employees/payroll.py``."""

    QUICK = (
        ("this_week", _lazy("Эта неделя")),
        ("last_week", _lazy("Прошлая неделя")),
        ("this_month", _lazy("Этот месяц")),
        ("last_month", _lazy("Прошлый месяц")),
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def _period(self, request, venue) -> tuple[date, date]:
        quick = presets(timezone.now().astimezone(venue_zone(venue)).date())
        if request.GET.get("preset") in quick:
            return quick[request.GET["preset"]]
        try:
            first = date.fromisoformat(request.GET.get("from", ""))
            last = date.fromisoformat(request.GET.get("to", ""))
        except ValueError:
            return quick["this_month"]
        return (first, last) if first <= last else (last, first)

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_permission(request):
            raise PermissionDenied
        venue = self._venue(request)
        first, last = self._period(request, venue)
        if request.GET.get("file") == "xlsx":
            response = HttpResponse(
                payroll_file(venue, first, last),
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
            response["Content-Disposition"] = (
                f'attachment; filename="payroll-{first.isoformat()}-{last.isoformat()}.xlsx"')
            return response
        rows = payroll(venue, first, last)
        period = {"from": first.isoformat(), "to": last.isoformat()}
        return TemplateResponse(request, "admin/employees/payroll/list.html", {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": _("Зарплата"),
            "venue": venue,
            "venues": Partner.objects.order_by("name") if self.is_platform_admin(request) else None,
            "first": first, "last": last,
            "quick": [{"label": label, "url": self._url(request, "changelist", venue, preset=key)}
                      for key, label in self.QUICK],
            "columns": columns(),
            "rows": [{"cells": [self._shown(value) for value in cells(row)],
                      "open_marks": row.open_marks} for row in rows],
            "totals": [self._shown(value) for value in totals(rows)],
            "file_url": self._url(request, "changelist", venue, file="xlsx", **period),
        })

    @staticmethod
    def _shown(value) -> str:
        if value is None:
            return ""
        return f"{value:.2f}" if not isinstance(value, str) else value

