"""A business in one command (PQ-045, owner 2026-11-04 and 2026-11-19).

The venue, its bot settings (every module off, PQ-053), its bot and its
owner — a login of their own with Admin and the bot, no password — in one
transaction; the business works at once (``Partner.Status.ACTIVE``) and the
platform owner gets a message through the platform bot after the commit.
The token is checked with Telegram (``getMe``) before anything is written:
no network inside the transaction.

Adapters: ``create_business`` management command; the platform bot's
sign-up (``sign_up_business``, PQ-045 step 3, owner 2026-12-12: «Бот
платформы в Shop, потом переедет в Hub») — the same creation; the Botera Hub
API later (owner 2026-11-19: "потом с хабом сделаем") calls the same.

Sign-up: a person creates ``SELF_SIGNUP_BUSINESSES`` businesses alone (one by
default); the next one is a ``BusinessRequest`` the platform owner allows or
refuses (``decide_business_request``) — its token kept encrypted only until
then. The person's ``TelegramAccount`` is locked (``no_key``) while their
businesses are counted: two sign-ups at once do not both pass the limit.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify

from apps.employees.models import EmployeeProfile
from apps.partners.models import BotInstance, BusinessRequest, Partner, PartnerBotSettings
from apps.users.constants import AdminAccessPreset
from apps.users.models import AdminAccessProfile, TelegramAccount, User
from core.i18n import gettext as _
from core.site import site_address


class BusinessError(Exception):
    """The business was not created; the message says why, for a person."""


@dataclass(frozen=True)
class NewBusiness:
    partner: Partner
    bot: BotInstance
    owner: User


@dataclass(frozen=True)
class SignUp:
    """A sign-up: the business made, or the request waiting for the
    platform owner."""

    business: NewBusiness | None = None
    request: BusinessRequest | None = None


@dataclass(frozen=True)
class Decision:
    request: BusinessRequest
    business: NewBusiness | None = None


def fetch_bot_username(token: str) -> str:
    """Ask Telegram which bot a token belongs to (``getMe``)."""

    url = f"https://api.telegram.org/bot{token}/getMe"
    try:
        with urllib.request.urlopen(url, timeout=10) as response:  # noqa: S310
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        raise BusinessError(
            _("Telegram не принял токен бота (HTTP {code}): проверьте его в @BotFather.",
              code=exc.code)
        ) from exc
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise BusinessError(
            _("Не удалось связаться с Telegram, чтобы проверить токен бота. Попробуйте ещё раз.")
        ) from exc
    username = (payload.get("result") or {}).get("username") or ""
    if not payload.get("ok") or not username:
        raise BusinessError(_("Telegram не принял токен бота: проверьте его в @BotFather."))
    return username


def admin_link(partner: Partner) -> str:
    """The venue's page in Admin, at the site's public address."""

    return f"{site_address()}{reverse('admin:partners_partner_change', args=[partner.id])}"


def _connected_bot(username: str) -> BotInstance | None:
    return BotInstance.objects.select_related("partner").filter(username__iexact=username).first()


def _free_slug(name: str, username: str) -> str:
    # A Cyrillic name gives no Latin code: the bot's name is Latin and unique.
    base = (slugify(name) or slugify(username) or "business")[:40]
    slug, number = base, 1
    while Partner.objects.filter(slug=slug).exists():
        number += 1
        slug = f"{base}-{number}"
    return slug


def _checked(*, name, bot_token, owner_telegram_id, timezone_name) -> tuple[str, str]:
    name = (name or "").strip()
    if not name or len(name) > Partner._meta.get_field("name").max_length:
        raise BusinessError(_("Укажите название бизнеса (до 255 знаков)."))
    bot_token = (bot_token or "").strip()
    if not BotInstance.looks_like_valid_token(bot_token):
        raise BusinessError(_("Это не похоже на токен бота из @BotFather."))
    if not isinstance(owner_telegram_id, int) or owner_telegram_id <= 0:
        raise BusinessError(_("Telegram ID владельца — положительное число."))
    try:
        ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise BusinessError(_("Неизвестный часовой пояс: {name}.", name=timezone_name)) from exc
    return name, bot_token


def create_business(
    *,
    name: str,
    bot_token: str,
    owner_telegram_id: int,
    owner_name: str = "",
    phone: str = "",
    timezone_name: str = "Europe/Kyiv",
) -> NewBusiness:
    name, bot_token = _checked(name=name, bot_token=bot_token,
                               owner_telegram_id=owner_telegram_id, timezone_name=timezone_name)
    username = BotInstance.normalize_username(fetch_bot_username(bot_token))
    _refuse_taken(username)
    return _create(name=name, username=username, bot_token=bot_token,
                   owner_telegram_id=owner_telegram_id, owner_name=owner_name, phone=phone,
                   timezone_name=timezone_name)


def _refuse_taken(username: str) -> None:
    taken = _connected_bot(username)
    if taken is not None:
        raise BusinessError(_("Бот @{bot} уже подключён к «{venue}».",
                              bot=taken.username, venue=taken.partner.name))


def _create(*, name, username, bot_token, owner_telegram_id, owner_name="", phone="",
            timezone_name="Europe/Kyiv") -> NewBusiness:
    """The writing part of ``create_business``: checked values, the bot's
    name already known from Telegram."""

    owner_name = (owner_name or "").strip()
    try:
        with transaction.atomic():
            partner = Partner.objects.create(
                name=name, slug=_free_slug(name, username), timezone=timezone_name,
                contact_phone=(phone or "").strip(), status=Partner.Status.ACTIVE,
            )
            PartnerBotSettings.objects.create(partner=partner)
            bot = BotInstance(partner=partner, display_name=name, username=username,
                              mode=BotInstance.Mode.POLLING)
            bot.set_token(bot_token)
            bot.save()
            account, _created = TelegramAccount.objects.get_or_create(
                telegram_id=owner_telegram_id, defaults={"first_name": owner_name},
            )
            # A login per business, as for invited staff: the same person may
            # own another business with its own login.
            owner = User(
                username=f"tg{owner_telegram_id}-{partner.id.hex[:8]}", partner=partner,
                role=User.Role.OWNER, first_name=owner_name or account.first_name,
                last_name="" if owner_name else account.last_name,
            )
            owner.set_unusable_password()
            owner.save()
            EmployeeProfile.objects.create(partner=partner, user=owner, telegram_account=account)
            AdminAccessProfile.objects.create(
                user=owner, partner=partner, preset=AdminAccessPreset.OWNER,
                is_partner_owner=True, can_access_admin=True,
            )
            from apps.notifications.services import tell_platform_about_new_business

            tell_platform_about_new_business(partner.id)
    except IntegrityError as exc:
        # Another command took the bot (or the code) between the check and the save.
        raise BusinessError(_("Бот @{bot} уже подключён.", bot=username)) from exc
    owner.refresh_from_db()
    return NewBusiness(partner=partner, bot=bot, owner=owner)


# --- sign-up in the platform bot (PQ-045, owner 2026-12-12) -------------------


def signup_limit() -> int:
    return getattr(settings, "SELF_SIGNUP_BUSINESSES", 1)


def _owner_profiles():
    # A network's owner works at its other points as a copy: not a business of theirs.
    return EmployeeProfile.objects.filter(user__role=User.Role.OWNER, mirrored_from__isnull=True)


def _count_owned(account: TelegramAccount) -> int:
    return _owner_profiles().filter(telegram_account=account).values("partner").distinct().count()


def owned_businesses(telegram_id: int) -> list[Partner]:
    """The businesses this person owns, oldest first."""

    ids = _owner_profiles().filter(telegram_account__telegram_id=telegram_id).values("partner")
    return list(Partner.objects.filter(id__in=ids).order_by("created_at"))


def owner_profile(telegram_id: int, partner_id) -> EmployeeProfile | None:
    """The owner's staff profile of this business, if it is theirs."""

    return _owner_profiles().select_related("user", "partner").filter(
        telegram_account__telegram_id=telegram_id, partner_id=partner_id,
    ).first()


def check_sign_up(*, name: str, bot_token: str, telegram_id: int) -> tuple[str, str]:
    """The name and the token as written, before Telegram is asked."""

    return _checked(name=name, bot_token=bot_token, owner_telegram_id=telegram_id,
                    timezone_name="Europe/Kyiv")


def sign_up_business(*, name: str, bot_token: str, telegram_id: int, first_name: str = "",
                     last_name: str = "", language: str = "",
                     bot_username: str | None = None) -> SignUp:
    """A business the person signs up in the platform bot: made at once
    within ``signup_limit``, else a request for the platform owner.

    ``bot_username`` — what Telegram already said of the token
    (``fetch_bot_username``, asked by the bot off the database thread);
    without it Telegram is asked here, before anything is written."""

    name, bot_token = check_sign_up(name=name, bot_token=bot_token, telegram_id=telegram_id)
    username = BotInstance.normalize_username(bot_username or fetch_bot_username(bot_token))
    _refuse_taken(username)
    with transaction.atomic():
        account, _created = TelegramAccount.objects.get_or_create(
            telegram_id=telegram_id,
            defaults={"first_name": (first_name or "")[:255], "last_name": (last_name or "")[:255]},
        )
        account = TelegramAccount.objects.select_for_update(no_key=True).get(pk=account.pk)
        if _count_owned(account) < signup_limit():
            return SignUp(business=_create(name=name, username=username, bot_token=bot_token,
                                           owner_telegram_id=telegram_id))
        request = BusinessRequest(telegram_account=account, name=name, bot_username=username,
                                  first_name=(first_name or "")[:255],
                                  last_name=(last_name or "")[:255], language=language or "")
        request.set_token(bot_token)
        try:
            with transaction.atomic():
                request.save()
        except IntegrityError as exc:  # one request per bot waits (a partial unique index)
            raise BusinessError(_("Заявка на бота @{bot} уже ждёт решения.",
                                  bot=username)) from exc
    return SignUp(request=request)


def _check_decider(decided_by: int) -> None:
    platform_owner = str(getattr(settings, "PLATFORM_OWNER_TELEGRAM_ID", "") or "")
    if not platform_owner or str(decided_by) != platform_owner:
        raise BusinessError(_("Заявки решает только владелец платформы."))


def pending_request_token(*, request_id, decided_by: int) -> str:
    """The token of a request still waiting — for the bot to ask Telegram
    before ``decide_business_request``; "" when it is decided already."""

    _check_decider(decided_by)
    found = BusinessRequest.objects.filter(pk=request_id).first()
    if found is None:
        raise BusinessError(_("Заявка не найдена."))
    return found.token if found.status == BusinessRequest.Status.PENDING else ""


def decide_business_request(*, request_id, approve: bool, decided_by: int,
                            bot_username: str | None = None) -> Decision:
    """The platform owner allows (the business is made) or refuses a
    request; the token is dropped either way. Only once.

    Allowing asks Telegram again before writing (the token may have been
    changed in @BotFather); ``bot_username`` — its answer, asked by the bot
    off the database thread."""

    _check_decider(decided_by)
    found = BusinessRequest.objects.filter(pk=request_id).first()
    if found is None:
        raise BusinessError(_("Заявка не найдена."))
    if approve and found.status == BusinessRequest.Status.PENDING:
        username = BotInstance.normalize_username(
            bot_username or fetch_bot_username(found.token))
        if username.lower() != found.bot_username.lower():
            raise BusinessError(_(
                "Токен заявки теперь от другого бота (@{bot}) — попросите прислать заявку заново.",
                bot=username))
    with transaction.atomic():
        request = BusinessRequest.objects.select_for_update().select_related(
            "telegram_account").get(pk=request_id)
        if request.status != BusinessRequest.Status.PENDING:
            raise BusinessError(_("Эта заявка уже решена: {status}.",
                                  status=request.get_status_display()))
        business = None
        if approve:
            business = _create(name=request.name, username=request.bot_username,
                               bot_token=request.token,
                               owner_telegram_id=request.telegram_account.telegram_id)
            request.partner = business.partner
        request.status = (BusinessRequest.Status.APPROVED if approve
                          else BusinessRequest.Status.REJECTED)
        request.token_encrypted = ""
        request.decided_at = timezone.now()
        request.save(update_fields=["status", "token_encrypted", "partner", "decided_at",
                                    "updated_at"])
    return Decision(request=request, business=business)
