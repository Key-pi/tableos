from django import forms
from unfold.widgets import UnfoldAdminIntegerFieldWidget, UnfoldAdminTextInputWidget

from apps.employees.models import EmployeeProfile
from apps.users.models import AdminAccessProfile, TelegramAccount
from core.i18n import _
from core.i18n import gettext_lazy as _lazy


def _is_owner_or_superuser(user) -> bool:
    if user is None or not getattr(user, "is_active", False):
        return False
    if user.is_superuser:
        return True
    return AdminAccessProfile.objects.filter(
        user=user,
        is_partner_owner=True,
        can_access_admin=True,
        is_active=True,
    ).exists()


class EmployeeProfileAdminForm(forms.ModelForm):
    telegram_id = forms.IntegerField(
        required=False,
        widget=UnfoldAdminIntegerFieldWidget,
        help_text=_lazy("Telegram ID сотрудника для уведомлений в боте."),
    )
    telegram_username = forms.CharField(
        required=False,
        widget=UnfoldAdminTextInputWidget,
        help_text=_lazy("Опционально: username сотрудника без @."),
    )
    # PQ-066: a new rate applies from this date (``apps/employees/rates.py``).
    rates_from = forms.DateField(
        required=False,
        label=_lazy("Новая ставка действует с"),
        widget=forms.DateInput(attrs={"type": "date"}),
        help_text=_lazy("Поменяли ставку или процент — с какой даты. Зарплата за дни до неё "
                        "считается по прежней ставке. Пусто — с сегодня."),
    )

    class Meta:
        model = EmployeeProfile
        fields = (
            "partner",
            "user",
            "telegram_id",
            "telegram_username",
            "title",
            "hourly_rate",
            "commission_rate",
            "bot_notifications_enabled",
            "notify_on_order_created",
            "notify_on_order_status_changed",
            "notify_on_guest_calls",
            "notify_on_billing_requests",
            "notify_channel_table",
            "notify_channel_pickup",
            "notify_channel_delivery",
            "notify_channel_shipping",
            "can_adjust_bills",
            "is_active",
        )

    def __init__(self, *args, actor_user=None, **kwargs):
        self.actor_user = actor_user
        super().__init__(*args, **kwargs)
        account = self.instance.telegram_account if self.instance.pk else None
        if not self.instance._state.adding:  # the id is a UUID given in advance
            from apps.employees.rates import rate_on, today_of

            today = today_of(self.instance.partner)
            hourly, percent = rate_on(self.instance, today)
            self.initial["hourly_rate"], self.initial["commission_rate"] = hourly, percent
            self.fields["rates_from"].initial = today
        else:
            self.fields.pop("rates_from")
        if account is not None:
            self.fields["telegram_id"].initial = account.telegram_id
            self.fields["telegram_username"].initial = account.username
        if "can_adjust_bills" in self.fields and not _is_owner_or_superuser(self.actor_user):
            # PQ-028: only the venue owner grants the right to change bills.
            self.fields["can_adjust_bills"].disabled = True
            self.fields["can_adjust_bills"].help_text = (
                _("Право выдаёт только владелец заведения.")
            )
        if not getattr(self.actor_user, "is_superuser", False):
            self.fields["telegram_id"].disabled = True
            self.fields[
                "telegram_id"
            ].help_text = _("Только superuser может менять глобальный Telegram ID.")

    def clean_telegram_username(self) -> str:
        return self.cleaned_data.get("telegram_username", "").strip().removeprefix("@")

    def clean(self):
        cleaned_data = super().clean()
        telegram_id = cleaned_data.get("telegram_id")
        wants_notifications = any(
            cleaned_data.get(field_name, False)
            for field_name in (
                "bot_notifications_enabled",
                "notify_on_order_created",
                "notify_on_order_status_changed",
                "notify_on_guest_calls",
                "notify_on_billing_requests",
            )
        )
        if wants_notifications and not telegram_id:
            self.add_error(
                "telegram_id",
                _("Для уведомлений в боте нужен Telegram ID."),
            )
        self._check_rates(cleaned_data)
        return cleaned_data

    def _check_rates(self, cleaned_data) -> None:
        """A rate that ``rates.change_rates`` would refuse stays on the card
        with its reason, nothing saved (review 2026-12-11)."""

        from apps.employees.rates import RatesError, check_change, check_numbers

        changed = {"hourly_rate", "commission_rate"} & set(self.changed_data)
        if not changed:
            return
        hourly = cleaned_data.get("hourly_rate")
        percent = cleaned_data.get("commission_rate")
        if hourly is None or percent is None:
            return
        try:
            check_numbers(hourly, percent)
        except RatesError as exc:
            for name in sorted(changed):
                self.add_error(name, str(exc))
            return
        if self.instance._state.adding or self.actor_user is None:
            return
        try:
            check_change(partner_id=self.instance.partner_id, employee=self.instance,
                         hourly_rate=hourly, commission_rate=percent, actor=self.actor_user)
        except RatesError as exc:
            self.add_error(None, str(exc))

    def save(self, commit: bool = True) -> EmployeeProfile:
        instance = super().save(commit=False)
        telegram_id = self.cleaned_data.get("telegram_id")
        telegram_username = self.cleaned_data.get("telegram_username", "")

        if telegram_id:
            account, _unused = TelegramAccount.objects.get_or_create(
                telegram_id=telegram_id,
                defaults={"username": telegram_username},
            )
            if account.username != telegram_username:
                account.username = telegram_username
                account.save(update_fields=["username", "updated_at"])
            instance.telegram_account = account
        else:
            instance.telegram_account = None

        if commit:
            instance.save()
            self.save_m2m()
        return instance
