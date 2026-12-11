"""The venue's brand in the Mini App (PQ-068, owner 2026-12-11).

A brand colour for buttons, chosen tabs and the Telegram header, over the
guest's own Telegram theme (light or dark): the background and the text stay
the theme's, so the page is always readable. The text on the colour is black
or white, whichever reads better (``accent_text``). A logo in the header,
kept small as WebP (``compress_logo``). The staff screen uses the same
colours. Shown with the module «Mini App»; set in «Настройки бота».
"""

from __future__ import annotations

import re
import secrets
from io import BytesIO

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from PIL import Image, ImageOps, UnidentifiedImageError

from core.i18n import _

HEX_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")
LOGO_SIDE = 256
LOGO_MAX_BYTES = 2 * 1024 * 1024
LOGO_EXTENSIONS = ("jpg", "jpeg", "png", "webp")


def validate_color(value: str) -> None:
    if value and not HEX_COLOR.match(value):
        raise ValidationError(_("Цвет — в виде #RRGGBB, например #E30613."))


def validate_logo(logo) -> None:
    """Up to 2 MB and really a picture (not a file named .png)."""

    if logo.size > LOGO_MAX_BYTES:
        raise ValidationError(_("Логотип больше 2 МБ — уменьшите его."))
    if getattr(logo, "_committed", True):
        return  # already stored and checked
    try:
        logo.seek(0)
        with Image.open(logo) as opened:
            opened.verify()
    except (UnidentifiedImageError, OSError, SyntaxError) as exc:
        raise ValidationError(_("Это не картинка: JPG, PNG или WebP.")) from exc
    finally:
        logo.seek(0)


def logo_path(settings, filename: str) -> str:
    return f"brand/{settings.partner_id.hex}/{secrets.token_hex(8)}.webp"


def compress_logo(source) -> ContentFile:
    """WebP of the logo, upright by its EXIF, the long side at most LOGO_SIDE."""

    source.seek(0)
    with Image.open(source) as opened:
        image = ImageOps.exif_transpose(opened)
        has_alpha = image.mode in ("RGBA", "LA") or (
            image.mode == "P" and "transparency" in image.info
        )
        image = image.convert("RGBA" if has_alpha else "RGB")
        image.thumbnail((LOGO_SIDE, LOGO_SIDE), Image.Resampling.LANCZOS)
        buffer = BytesIO()
        image.save(buffer, "WEBP", quality=85, method=4)
    return ContentFile(buffer.getvalue(), name="logo.webp")


def _luminance(color: str) -> float:
    def channel(part: str) -> float:
        value = int(part, 16) / 255
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4

    red, green, blue = (channel(color[index:index + 2]) for index in (1, 3, 5))
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def accent_text(color: str) -> str:
    """Black or white on the colour — whichever contrasts more (WCAG)."""

    light = _luminance(color)
    on_black = (light + 0.05) / 0.05
    on_white = 1.05 / (light + 0.05)
    return "#000000" if on_black >= on_white else "#FFFFFF"


def brand_of(partner) -> dict | None:
    """The venue's brand for the Mini App, or None — Telegram's own colours."""

    from apps.partners.models import PartnerBotSettings

    settings = PartnerBotSettings.objects.filter(partner=partner).only(
        "brand_color", "brand_logo",
    ).first()
    if settings is None or not (settings.brand_color or settings.brand_logo):
        return None
    color = settings.brand_color
    return {
        "color": color,
        "text": accent_text(color) if color else "",
        "logo": settings.brand_logo.url if settings.brand_logo else "",
    }
