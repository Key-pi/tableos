import sys
from datetime import timedelta
from pathlib import Path

from celery.schedules import crontab
from kombu import Queue

from core.logging.config import LOGGING
from core.settings.env import app_settings

BASE_DIR = Path(__file__).resolve().parents[2]

SECRET_KEY = app_settings.secret_key
DEBUG = app_settings.debug
ALLOWED_HOSTS = app_settings.allowed_hosts
CSRF_TRUSTED_ORIGINS = app_settings.csrf_trusted_origins

INSTALLED_APPS = [
    "unfold",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "bot.apps.BotConfig",
    "webapp.apps.WebAppConfig",
    "apps.partners.apps.PartnersConfig",
    "apps.users.apps.UsersConfig",
    "apps.tables.apps.TablesConfig",
    "apps.menu.apps.MenuConfig",
    "apps.orders.apps.OrdersConfig",
    "apps.billing.apps.BillingConfig",
    "apps.bonuses.apps.BonusesConfig",
    "apps.employees.apps.EmployeesConfig",
    "apps.notifications.apps.NotificationsConfig",
    "apps.analytics.apps.AnalyticsConfig",
    "apps.integrations.poster.apps.PosterConfig",
]

MIDDLEWARE = [
    # First: the platform's load page counts every request and its time (PQ-051).
    "core.middleware.LoadCounterMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # After authentication: the Admin speaks the user's language (PQ-040).
    "core.middleware.UserLanguageMiddleware",
    # A venue's Admin names records without the venue (admin step 4, PQ-050).
    "core.middleware.VenueLabelsMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "core.urls"
WSGI_APPLICATION = "core.wsgi.application"
ASGI_APPLICATION = "core.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
            # {% load botera_i18n %}{% tr "…" %} — catalog texts in templates.
            "libraries": {"botera_i18n": "core.templatetags.botera_i18n"},
        },
    }
]

DATABASES = {"default": app_settings.database_config}

AUTH_USER_MODEL = "users.User"

LANGUAGE_CODE = app_settings.language_code
# Bot and Admin languages (PQ-040): texts in code are Russian, catalogs in
# locale/<language>/LC_MESSAGES (infrastructure/scripts/messages.py).
LANGUAGES = [("uk", "Українська"), ("ru", "Русский"), ("en", "English")]
LOCALE_PATHS = [BASE_DIR / "locale"]
# Tests assert the Russian texts of the code; other languages are tested
# explicitly (core/test_runner.py).
TEST_RUNNER = "core.test_runner.BoteraTestRunner"
TIME_ZONE = app_settings.timezone
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"
# Telegram Mini App (PQ-048): public HTTPS address of the site.
WEBAPP_BASE_URL = app_settings.webapp_base_url.rstrip("/")
PLATFORM_BOT_TOKEN = app_settings.platform_bot_token.strip()
PLATFORM_OWNER_TELEGRAM_ID = (
    int(app_settings.platform_owner_telegram_id)
    if app_settings.platform_owner_telegram_id.strip().isdigit() else None
)
# Photos of menu items uploaded in Admin (PQ-048).
MENU_PHOTO_MAX_BYTES = 5 * 1024 * 1024
# The Botera application in Poster (ADR-0010, PQ-058): only from the environment.
POSTER_APPLICATION_ID = app_settings.poster_application_id.strip()
POSTER_APPLICATION_SECRET = app_settings.poster_application_secret.strip()
POSTER_REDIRECT_URI = app_settings.poster_redirect_uri.strip()

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LOGGING = LOGGING

UNFOLD = {
    "SITE_TITLE": "Botera Shop",
    "SITE_HEADER": "Botera Shop",
    "SITE_SYMBOL": "storefront",
    # PQ-040: each user picks their Admin language (saved as User.language).
    "SHOW_LANGUAGES": True,
    "LANGUAGE_FLAGS": {"uk": "🇺🇦", "ru": "🇷🇺", "en": "🇬🇧"},
    "LANGUAGES": {"action": "/admin/language/"},
    # PQ-047: a network's owner or manager switches venues here.
    "SITE_SUBHEADER": "apps.partners.admin_network.site_subheader",
    "SITE_DROPDOWN": "apps.partners.admin_network.site_dropdown",
    "ENVIRONMENT": "apps.partners.admin_network.header_badge",
    # Admin step 1 (2026-11-09): the menu by the venue's tasks, «+» next to
    # pages one adds to, related pages as tabs; every table by app — for the
    # platform only.
    "SIDEBAR": {
        "show_search": "apps.users.admin_navigation.show_all_applications",
        "show_all_applications": "apps.users.admin_navigation.show_all_applications",
        "navigation": "apps.users.admin_navigation.sidebar",
    },
    "TABS": "apps.users.admin_navigation.tabs",
    # Admin step 2: a venue's start page — «Требует внимания», «Сегодня».
    "DASHBOARD_CALLBACK": "apps.users.admin_dashboard.dashboard",
}

BOT_TOKEN_ENCRYPTION_KEY = app_settings.bot_token_encryption_key
# The platform's load page (PQ-051): requests and bot updates are counted
# (not in tests); the number of partners the load test showed one server
# holds — 35 on the 2026-11-05 stand (docs/engineering/LOAD_TESTING.md).
LOAD_COUNTER_ENABLED = "test" not in sys.argv
PLATFORM_CAPACITY_PARTNERS = 35
REDIS_URL = app_settings.redis_url
# PQ-039: the same error reaches the platform owner at most once in this many
# seconds; the next message says how many times it repeated
# (core/logging/error_reports.py).
ERROR_REPORT_WINDOW = 30 * 60
ERROR_REPORTS_ENABLED = "test" not in sys.argv  # tests switch it on themselves
# PQ-045, sign-up in the platform bot (owner 2026-12-12): how many businesses a
# person creates alone; the next ones wait for the platform owner's «Разрешить».
SELF_SIGNUP_BUSINESSES = 1

CELERY_BROKER_URL = app_settings.celery_broker_url or app_settings.redis_url
CELERY_RESULT_BACKEND = app_settings.celery_result_backend or app_settings.redis_url
CELERY_TASK_ALWAYS_EAGER = app_settings.celery_task_always_eager or "test" in sys.argv
CELERY_TASK_EAGER_PROPAGATES = app_settings.celery_task_eager_propagates
CELERY_TASK_IGNORE_RESULT = app_settings.celery_task_ignore_result
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TIMEZONE = TIME_ZONE
# A worker keeps the root logger of LOGGING: errors reach the platform owner (PQ-039).
CELERY_WORKER_HIJACK_ROOT_LOGGER = False
CELERY_TASK_DEFAULT_QUEUE = "default"
CELERY_TASK_QUEUES = (
    Queue("default"),
    Queue("broadcasts"),
)
CELERY_TASK_ROUTES = {
    "notifications.send_broadcast_campaign": {"queue": "broadcasts"},
}
CELERY_BEAT_SCHEDULE = {
    "process-scheduled-broadcast-campaigns": {
        "task": "notifications.process_scheduled_broadcast_campaigns",
        "schedule": timedelta(minutes=1),
    },
    "recover-stalled-broadcast-campaigns": {
        "task": "notifications.recover_stalled_broadcast_campaigns",
        "schedule": timedelta(minutes=5),
    },
    "expire-idle-table-sessions": {
        "task": "tables.expire_idle_table_sessions",
        "schedule": timedelta(minutes=5),
    },
    # PQ-056: the bot reminds a booking's guest before the time, once.
    "remind-reservations": {
        "task": "tables.remind_reservations",
        "schedule": timedelta(minutes=5),
    },
    # PQ-066: a shift reminded the evening before, once (apps/employees/schedule.py).
    "remind-shifts": {
        "task": "employees.remind_shifts",
        "schedule": timedelta(minutes=5),
    },
    # PQ-066, step 2: a forgotten «Закончить смену» — reminded, then closed.
    "close-forgotten-work-periods": {
        "task": "employees.close_forgotten_periods",
        "schedule": timedelta(minutes=5),
    },
    # PQ-036: unconfirmed transfers past the venue's wait are canceled.
    "cancel-expired-transfer-orders": {
        "task": "billing.cancel_expired_transfer_orders",
        "schedule": timedelta(minutes=5),
    },
    "forget-old-network-message-points": {
        "task": "partners.forget_old_message_points",
        "schedule": timedelta(days=1),
    },
    # The platform's load page (PQ-051): a snapshot a minute, kept 8 days.
    "record-system-snapshot": {
        "task": "analytics.record_system_snapshot",
        "schedule": timedelta(minutes=1),
    },
    "refresh-daily-partner-metrics": {
        "task": "analytics.refresh_daily_partner_metrics",
        "schedule": timedelta(minutes=15),
    },
    # PQ-058, step 5: orders to Poster that a lost task or a stopped worker left.
    "recover-poster-order-pushes": {
        "task": "poster.recover_order_pushes",
        "schedule": timedelta(minutes=5),
    },
    # PQ-061: open orders whose webhook Poster may have lost, read again.
    "recheck-poster-open-orders": {
        "task": "poster.recheck_open_orders",
        "schedule": timedelta(minutes=5),
    },
    # PQ-058, step 3: the menu of every venue on Poster, at night (Kyiv time).
    "sync-poster-menus": {
        "task": "poster.sync_all_menus",
        "schedule": crontab(hour=4, minute=17),
    },
}
