from django.conf import settings
from django.db import models

from core.database.models import PartnerBoundModel
from core.i18n import gettext_lazy as _lazy
from core.labels import venue_label, within_one_venue


class EmployeeProfile(PartnerBoundModel):
    """Compensation and staffing profile for a partner employee account."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="employee_profile",
        verbose_name=_lazy("Пользователь"),
    )
    telegram_account = models.ForeignKey(
        "users.TelegramAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="employee_profiles",
        verbose_name="Telegram",
    )
    title = models.CharField(max_length=255, blank=True, verbose_name=_lazy("Должность"))
    hourly_rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        verbose_name=_lazy("Ставка в час"),
    )
    commission_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0,
        verbose_name=_lazy("Процент с продаж"),
    )
    bot_notifications_enabled = models.BooleanField(default=True, verbose_name=_lazy(
        "Уведомления в боте",
    ))
    notify_on_order_created = models.BooleanField(default=True, verbose_name=_lazy(
        "О новых заказах",
    ))
    notify_on_order_status_changed = models.BooleanField(
        default=True,
        verbose_name=_lazy("О смене статуса заказа"),
    )
    notify_on_guest_calls = models.BooleanField(default=True, verbose_name=_lazy(
        "О вызовах персонала",
    ))
    notify_on_billing_requests = models.BooleanField(default=True, verbose_name=_lazy(
        "О запросах счёта",
    ))
    # Orders of which ordering modules this employee hears about (e.g. a
    # courier — only delivery). Applies to new orders and status changes.
    notify_channel_table = models.BooleanField(default=True, verbose_name=_lazy("Заказы за столом"))
    notify_channel_pickup = models.BooleanField(default=True, verbose_name=_lazy("Самовывоз"))
    notify_channel_delivery = models.BooleanField(default=True, verbose_name=_lazy("Доставка"))
    notify_channel_shipping = models.BooleanField(default=True, verbose_name=_lazy(
        "Отправка почтой",
    ))

    CHANNEL_NOTIFY_FIELDS = {
        "table": "notify_channel_table",
        "pickup": "notify_channel_pickup",
        "delivery": "notify_channel_delivery",
        "shipping": "notify_channel_shipping",
    }
    # Granted only by the venue owner: change or void bills (PQ-028).
    can_adjust_bills = models.BooleanField(
        default=False,
        verbose_name=_lazy("Может изменять счета"),
        help_text=_lazy(
            "Убирать позиции, отменять заказы в счёте и аннулировать счета. Выдаёт только "
            "владелец заведения.",
        ),
    )
    is_active = models.BooleanField(default=True, verbose_name=_lazy("Активен"))
    # PQ-047: the network's owner works in every venue of it, a manager in
    # the venues given to them — through a copy of their own staff profile
    # kept by apps/employees/network_staff.py.
    mirrored_from = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="mirrors",
        editable=False,
        verbose_name=_lazy("Копия сотрудника из точки"),
    )

    class Meta:
        verbose_name = _lazy("сотрудник")
        verbose_name_plural = _lazy("Сотрудники")
        ordering = ["partner__name", "user__username"]
        constraints = [
            models.UniqueConstraint(
                fields=["partner", "telegram_account"],
                name="unique_employee_telegram_account_per_partner",
            )
        ]

    def __str__(self) -> str:
        return venue_label(self, f"{self.user}")


class EmployeeRate(PartnerBoundModel):
    """The hourly rate and the percent of an employee from a date (PQ-066,
    owner 2026-12-11): a change applies from its date, earlier payroll
    periods keep the old rate. Written only by ``apps/employees/rates.py``;
    before the first change the employee's card holds the rate."""

    employee = models.ForeignKey(EmployeeProfile, on_delete=models.CASCADE, related_name="rates",
                                 verbose_name=_lazy("Сотрудник"))
    valid_from = models.DateField(verbose_name=_lazy("С даты"))
    hourly_rate = models.DecimalField(max_digits=10, decimal_places=2,
                                      verbose_name=_lazy("Ставка в час"))
    commission_rate = models.DecimalField(max_digits=5, decimal_places=2,
                                          verbose_name=_lazy("Процент с продаж"))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+", editable=False, verbose_name=_lazy("Кто задал"),
    )

    class Meta:
        verbose_name = _lazy("ставка")
        verbose_name_plural = _lazy("История ставок")
        ordering = ["employee", "valid_from"]
        constraints = [
            models.UniqueConstraint(fields=["employee", "valid_from"],
                                    name="employee_rate_one_per_day"),
        ]

    def __str__(self) -> str:
        return f"{self.employee} {self.valid_from:%Y-%m-%d}"


class StaffInvite(PartnerBoundModel):
    """A one-time link that adds a staff member (PQ-046): the owner or a
    manager issues it for a role, the person presses Start, the issuer
    confirms. ``apps/employees/invites.py`` owns every change."""

    class Status(models.TextChoices):
        PENDING = "pending", _lazy("Ждёт нажатия ссылки")
        CLAIMED = "claimed", _lazy("Ждёт подтверждения")
        ACCEPTED = "accepted", _lazy("Принято")
        REJECTED = "rejected", _lazy("Отклонено")
        REVOKED = "revoked", _lazy("Отменено")

    code = models.CharField(max_length=32, unique=True, editable=False, verbose_name=_lazy("Код"))
    role = models.CharField(max_length=32, verbose_name=_lazy("Роль"))
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        verbose_name=_lazy("Статус"),
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="staff_invites_issued",
        verbose_name=_lazy("Выдал"),
    )
    expires_at = models.DateTimeField(verbose_name=_lazy("Действует до"))
    claimed_by = models.ForeignKey(
        "users.TelegramAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="staff_invites",
        verbose_name=_lazy("Кто нажал"),
    )
    claimed_at = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Нажал"))
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="staff_invites_decided",
        verbose_name=_lazy("Решил"),
    )
    decided_at = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Решено"))
    employee = models.ForeignKey(
        EmployeeProfile,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invites",
        verbose_name=_lazy("Сотрудник"),
    )

    class Meta:
        verbose_name = _lazy("приглашение сотрудника")
        verbose_name_plural = _lazy("Приглашения сотрудников")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        if within_one_venue():
            role = dict(self._meta.apps.get_model("users", "User").Role.choices)
            return f"{role.get(self.role, self.role)} · {self.get_status_display()}"
        return f"{self.partner} / {self.role} / {self.status}"


class StaffShift(PartnerBoundModel):
    """A planned shift of an employee (PQ-066, step 1): set by the owner or a
    manager in Admin, seen by the employee in the bot and on the staff
    screen, reminded of the evening before. Every change —
    ``apps/employees/schedule.py``."""

    employee = models.ForeignKey(
        EmployeeProfile, on_delete=models.CASCADE, related_name="shifts",
        verbose_name=_lazy("Сотрудник"),
    )
    starts_at = models.DateTimeField(verbose_name=_lazy("Начало"))
    ends_at = models.DateTimeField(verbose_name=_lazy("Конец"))
    note = models.CharField(max_length=120, blank=True, verbose_name=_lazy("Заметка"))
    reminded_at = models.DateTimeField(null=True, blank=True, editable=False,
                                       verbose_name=_lazy("Напомнили"))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+", editable=False, verbose_name=_lazy("Кто поставил"),
    )
    # PQ-067: the tables and whole halls the waiter serves in this shift, with
    # the venue setting «Официанты по столам».
    tables = models.ManyToManyField("tables.Table", blank=True, related_name="+",
                                    verbose_name=_lazy("Столы"))
    halls = models.ManyToManyField("tables.Hall", blank=True, related_name="+",
                                   verbose_name=_lazy("Залы"))

    class Meta:
        verbose_name = _lazy("смена")
        verbose_name_plural = _lazy("График смен")
        ordering = ["starts_at"]
        constraints = [
            models.CheckConstraint(condition=models.Q(ends_at__gt=models.F("starts_at")),
                                   name="staff_shift_ends_after_start"),
        ]
        indexes = [models.Index(fields=["partner", "starts_at"], name="staff_shift_partner_start")]

    def __str__(self) -> str:
        return venue_label(self, f"{self.employee.user} {self.starts_at:%Y-%m-%d %H:%M}")


class WorkPeriod(PartnerBoundModel):
    """When an employee actually worked (PQ-066, step 2): «Начать смену» and
    «Закончить смену» in the bot or on the staff screen. Linked to the shift
    of the schedule it falls in, or «вне графика». A forgotten end is closed
    by itself at the shift's end (``auto_closed``). Every change —
    ``apps/employees/timesheet.py``; a manager's correction keeps its
    ``WorkPeriodEdit``."""

    employee = models.ForeignKey(
        EmployeeProfile, on_delete=models.CASCADE, related_name="work_periods",
        verbose_name=_lazy("Сотрудник"),
    )
    shift = models.ForeignKey(
        StaffShift, on_delete=models.SET_NULL, null=True, blank=True, related_name="periods",
        verbose_name=_lazy("Смена по графику"),
    )
    started_at = models.DateTimeField(verbose_name=_lazy("Пришёл"))
    ended_at = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Ушёл"))
    auto_closed = models.BooleanField(default=False, verbose_name=_lazy("Закрыто само"))
    end_reminded_at = models.DateTimeField(null=True, blank=True, editable=False,
                                           verbose_name=_lazy("Напомнили закончить"))

    class Meta:
        verbose_name = _lazy("отметка прихода и ухода")
        verbose_name_plural = _lazy("Табель")
        ordering = ["-started_at"]
        constraints = [
            models.UniqueConstraint(fields=["employee"], condition=models.Q(ended_at__isnull=True),
                                    name="work_period_one_open"),
            models.CheckConstraint(
                condition=models.Q(ended_at__isnull=True)
                | models.Q(ended_at__gt=models.F("started_at")),
                name="work_period_ends_after_start",
            ),
        ]
        indexes = [models.Index(fields=["partner", "started_at"], name="work_period_partner_start")]

    def __str__(self) -> str:
        return venue_label(self, f"{self.employee.user} {self.started_at:%Y-%m-%d %H:%M}")


class Payroll(WorkPeriod):
    """«Персонал» → «Зарплата» in Admin (PQ-066, step 4): the page of the
    payroll; counted by ``apps/employees/payroll.py``, nothing is stored."""

    class Meta:
        proxy = True
        verbose_name = _lazy("зарплата")
        verbose_name_plural = _lazy("Зарплата")


class WorkPeriodEdit(PartnerBoundModel):
    """A manager's correction of a work period, with its reason (owner
    2026-12-11: the history stays)."""

    period = models.ForeignKey(WorkPeriod, on_delete=models.CASCADE, related_name="edits",
                               verbose_name=_lazy("Отметка"))
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+", verbose_name=_lazy("Кто исправил"),
    )
    started_before = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Пришёл, было"))
    ended_before = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Ушёл, было"))
    started_after = models.DateTimeField(verbose_name=_lazy("Пришёл, стало"))
    # None — the mark stays open: only its start was put right (review 2026-12-11).
    ended_after = models.DateTimeField(null=True, blank=True, verbose_name=_lazy("Ушёл, стало"))
    reason = models.CharField(max_length=200, verbose_name=_lazy("Причина"))

    class Meta:
        verbose_name = _lazy("исправление табеля")
        verbose_name_plural = _lazy("Исправления табеля")
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.reason
