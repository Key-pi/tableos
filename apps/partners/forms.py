import json
import re
from decimal import Decimal

from django import forms
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from unfold.widgets import (
    UnfoldAdminPasswordToggleWidget,
    UnfoldAdminSelectWidget,
    UnfoldAdminTextareaWidget,
    UnfoldAdminTextInputWidget,
)

from apps.partners.bot_texts import GROUP_LABELS, editable_texts
from apps.partners.models import BotInstance, BotText, DeliveryZone, PartnerBotSettings, text_key
from core.i18n import _, gettext_in, placeholders
from core.i18n import gettext_lazy as _lazy


class BotInstanceAdminForm(forms.ModelForm):
    username = forms.CharField(
        label=_lazy("Имя бота (без @)"),
        required=True,
        widget=UnfoldAdminTextInputWidget,
        help_text=(
            _lazy(
                "Имя бота в Telegram без @, например smoke_lounge_bot. По нему строятся ссылки "
                "для QR-кодов столов.",
            )
        ),
    )
    raw_token = forms.CharField(
        label=_lazy("Токен бота"),
        required=False,
        widget=UnfoldAdminPasswordToggleWidget(render_value=True),
        help_text=_lazy("Вставьте токен от @BotFather. Он хранится зашифрованным."),
    )

    class Meta:
        model = BotInstance
        fields = (
            "partner",
            "display_name",
            "username",
            "raw_token",
            "mode",
            "webhook_url",
            "is_active",
        )

    def clean_username(self) -> str:
        username = BotInstance.normalize_username(self.cleaned_data["username"])
        if not username:
            raise forms.ValidationError(_("Укажите имя бота."))
        if not BotInstance.looks_like_valid_username(username):
            raise forms.ValidationError(
                _("Имя бота Telegram без @, например smoke_lounge_bot.")
            )
        return username

    def clean(self):
        cleaned_data = super().clean()
        raw_token = cleaned_data.get("raw_token", "").strip()
        is_active = cleaned_data.get("is_active", False)
        mode = cleaned_data.get("mode")

        if raw_token and not BotInstance.looks_like_valid_token(raw_token):
            self.add_error(
                "raw_token",
                _("Токен не похож на настоящий. Вставьте токен от @BotFather целиком."),
            )

        if mode == BotInstance.Mode.WEBHOOK and is_active:
            self.add_error(
                "mode",
                _("Режим webhook пока не поддерживается — выберите polling."),
            )

        if not self.instance.pk and not raw_token:
            self.add_error("raw_token", "Bot token is required when creating a bot instance.")

        if is_active and not raw_token and not self.instance.has_usable_token:
            self.add_error(
                "raw_token",
                "A real bot token is required before you can activate this bot instance.",
            )
        return cleaned_data

    def save(self, commit: bool = True) -> BotInstance:
        instance = super().save(commit=False)
        raw_token = self.cleaned_data.get("raw_token", "").strip()
        if raw_token:
            instance.set_token(raw_token)
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class BotTextForm(forms.ModelForm):
    """The owner's own wording of one catalog text in one language (PQ-040)."""

    scope_partner_id = None  # set by the admin for a venue's own staff

    msgid = forms.ChoiceField(label=_lazy("Текст в каталоге"), widget=UnfoldAdminSelectWidget)

    class Meta:
        model = BotText
        fields = ("partner", "language", "msgid", "text")
        widgets = {"text": UnfoldAdminTextareaWidget(attrs={"rows": 4})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        texts = editable_texts()
        current = self.instance.msgid if self.instance.pk else None
        choices = [
            (msgid, f"{_(GROUP_LABELS[group])} · {_short(msgid)}")
            for msgid, group in sorted(texts.items(), key=lambda item: (item[1], item[0]))
        ]
        if current and current not in texts:
            choices.insert(0, (current, _("(нет в каталоге) {short}", short=_short(current))))
        self.fields["msgid"].choices = choices
        msgid = self.initial.get("msgid") or current
        if msgid:
            names = sorted(placeholders(msgid))
            hint = _("Подстановки: ") + ", ".join(f"{{{name}}}" for name in names) if names else ""
            translations = " · ".join(
                f"{code}: {gettext_in(code, msgid)}" for code in ("uk", "ru", "en")
            )
            self.fields["text"].help_text = " ".join(filter(None, [hint, translations]))

    def _post_clean(self):
        if self.scope_partner_id is not None:
            self.instance.partner_id = self.scope_partner_id
        super()._post_clean()

    def clean(self):
        cleaned = super().clean()
        partner_id = self.scope_partner_id or getattr(cleaned.get("partner"), "id", None)
        language, msgid = cleaned.get("language"), cleaned.get("msgid")
        if partner_id and language and msgid:
            duplicate = BotText.objects.filter(
                partner_id=partner_id, language=language, key=text_key(msgid)
            ).exclude(id=self.instance.id)
            if duplicate.exists():
                raise forms.ValidationError(
                    _("Для этого текста и языка уже есть свой вариант — измените его.")
                )
        return cleaned


POINT_RE = re.compile(r"^\s*(-?\d{1,3}(?:\.\d+)?)\s*[,;\s]\s*(-?\d{1,3}(?:\.\d+)?)\s*$")


class MapPointWidget(UnfoldAdminTextInputWidget):
    """«широта, долгота» with a map under it (``partners/point-map.js``):
    a click or the dragged pin fills the field; pasted coordinates (from
    Google Maps too) move the pin. The zones' rings are drawn around it."""

    class Media:
        css = {"all": ("vendor/leaflet-1.9.4/leaflet.css",)}
        js = ("vendor/leaflet-1.9.4/leaflet.js", "partners/point-map.js")


class BrandColorWidget(UnfoldAdminTextInputWidget):
    """«#RRGGBB» with a colour picker, «Цвета Telegram» to clear it, and a
    preview of the menu in a light and a dark Telegram (PQ-068,
    ``partners/brand-preview.js``). The logo is taken from the field next to
    it; the venue's name from ``data-venue``."""

    class Media:
        js = ("partners/brand-preview.js",)

    def __init__(self, attrs=None):
        super().__init__(attrs={"placeholder": "#E30613", "maxlength": 7, "data-brand": "1",
                                **(attrs or {})})

    def render(self, name, value, attrs=None, renderer=None):
        field = super().render(name, value, attrs, renderer)
        texts = {
            "telegram": _("Цвета Telegram"), "light": _("Светлая тема"),
            "dark": _("Тёмная тема"), "menu": _("Меню"), "add": _("В корзину"),
            "cart": _("Корзина · 2 · 180 грн"), "chip": _("Самовывоз"),
            "item": _("Лате"), "price": "90 грн",
        }
        preview = format_html(
            '<div data-brand-preview data-texts="{}" data-logo="{}" data-venue="{}" '
            'style="margin-top:10px"></div>',
            json.dumps(texts, ensure_ascii=False), self.attrs.get("data-logo", ""),
            self.attrs.get("data-venue", ""),
        )
        return mark_safe(field + preview)  # noqa: S308 — both parts are escaped above


def parse_point(value: str) -> tuple[Decimal, Decimal] | None:
    match = POINT_RE.match(value or "")
    if match is None:
        return None
    latitude, longitude = (Decimal(part).quantize(Decimal("0.000001")) for part in match.groups())
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    return latitude, longitude


class PartnerBotSettingsForm(forms.ModelForm):
    """Bot settings, plus the venue's point for delivery zones (PQ-063)."""

    delivery_origin = forms.CharField(
        required=False,
        label=_lazy("Точка заведения"),
        help_text=_lazy(
            "Откуда считаются зоны доставки. Нажмите на карте или перетащите метку; можно "
            "вставить координаты «широта, долгота» из Google Maps.",
        ),
        widget=MapPointWidget(attrs={"data-point-map": "1", "placeholder": "50.450100, 30.523400"}),
    )

    class Meta:
        model = PartnerBotSettings
        fields = ()  # Admin gives the fields: its fieldsets
        widgets = {"brand_color": BrandColorWidget}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        instance = self.instance
        if instance.delivery_origin_latitude is not None:
            self.initial.setdefault(
                "delivery_origin",
                f"{instance.delivery_origin_latitude}, {instance.delivery_origin_longitude}",
            )
        radii = (
            [float(radius) for radius in DeliveryZone.objects.filter(settings=instance)
             .order_by("radius_km").values_list("radius_km", flat=True)]
            if instance.pk else []
        )
        self.fields["delivery_origin"].widget.attrs["data-zones"] = json.dumps(radii)
        if "brand_color" in self.fields:  # the preview shows the stored logo and the name
            attrs = self.fields["brand_color"].widget.attrs
            attrs["data-logo"] = instance.brand_logo.url if instance.brand_logo else ""
            attrs["data-venue"] = instance.partner.name if instance.partner_id else ""

    def clean_delivery_origin(self):
        value = (self.cleaned_data.get("delivery_origin") or "").strip()
        if not value:
            return None
        point = parse_point(value)
        if point is None:
            raise forms.ValidationError(_(
                "Координаты — «широта, долгота», например 50.450100, 30.523400.",
            ))
        return point

    def clean(self):
        cleaned_data = super().clean()
        zones_on = cleaned_data.get("delivery_zones_enabled")
        if (zones_on and cleaned_data.get("module_delivery_enabled")
                and "delivery_origin" not in self.errors
                and cleaned_data.get("delivery_origin") is None):
            self.add_error("delivery_origin", _(
                "Для доставки по зонам отметьте точку заведения на карте.",
            ))
        return cleaned_data

    def save(self, commit=True):
        latitude, longitude = self.cleaned_data.get("delivery_origin") or (None, None)
        self.instance.delivery_origin_latitude = latitude
        self.instance.delivery_origin_longitude = longitude
        return super().save(commit)


def _short(text: str, limit: int = 90) -> str:
    flat = " ⏎ ".join(line for line in text.splitlines() if line)
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"
