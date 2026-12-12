---
paths:
  - "apps/analytics/system_load.py"
  - "core/load_counter.py"
  - "apps/partners/management/**"
  - "infrastructure/**"
  - "core/settings/**"
  - "docker-compose*.yml"
  - ".github/**"
---

# Платформа: нагрузка, подключение бизнеса, запуск

Подробно: `docs/engineering/LOAD_TESTING.md`, `DEPLOYMENT.md`,
`docs/product/ECOSYSTEM_DIRECTION.md`.

- **Нагрузка (PQ-051):** страница «Нагрузка» — только для платформы
  (`apps/analytics/system_load.py`), снимок раз в минуту, хранится 8 дней,
  графики за сутки и неделю; предупреждения — только на странице. Ошибки
  сервера — владельцу платформы в Telegram через бот платформы
  (`core/logging/error_reports.py`, PQ-039, до Hub): без токенов и данных
  гостей, одинаковые — раз в 30 минут со счётчиком; отправка — вне запроса. Партнёры считаются по точкам: нагрузку
  дают точки, сеть из трёх точек — три.
- Счётчик запросов и обновлений (`core/load_counter.py`) не должен мешать
  запросу: в памяти, в Redis не чаще раза в 10 с, ошибки глотает.
- Потолок партнёров — `PLATFORM_CAPACITY_PARTNERS` (из `LOAD_TESTING.md`).
- **Подключение бизнеса (PQ-045):** регистрация — сейчас в боте платформы
  Shop (`bot/handlers/platform_signup.py`, владелец 2026-12-12), потом
  переедет в общий бот Hub (отдельный сервис для Shop и Master); бизнес
  работает сразу, владельцу платформы — сообщение; пока бесплатно. Сам
  человек создаёт `SELF_SIGNUP_BUSINESSES` бизнесов (1), следующие — заявка
  `BusinessRequest`, «Разрешить» владельца платформы
  (`onboarding.py:sign_up_business`, `decide_business_request`). Бот платформы
  опрашивает только первый процесс ботов; его токен нигде больше не
  опрашивать. Создание бизнеса —
  `apps/partners/onboarding.py:create_business` (команда `create_business`;
  API для Hub — вместе с Hub, владелец 2026-11-19, тот же сервис); `getMe` —
  до транзакции; владельцу платформы — `notifications.send_new_business_notice`
  через `PLATFORM_BOT_TOKEN` / `PLATFORM_OWNER_TELEGRAM_ID`. Вход в Admin —
  кнопкой «🔐 Войти в Admin» в боте, ссылка на 15 минут, владельцу и тем,
  кому он дал Admin (решено 2026-11-19, `apps/users/admin_login.py`): хранить
  только хеш, GET не тратит ссылку, право — заново при входе. Список «что ещё настроить» —
  `apps/analytics/dashboard.py:setup_steps`.
- Демо-данные: `seed_baseline_demo`, заведения —
  `apps/partners/management/demo_data.py`; токены и Telegram ID — только из
  `.env` (`DEMO_*`), в коде и документах — заглушки. У нового заведения все
  модули выключены (PQ-053), поэтому демо включает свои модули явно
  (`demo_data.py:SETTINGS`); тест, которому нужно обычное заведение со столами,
  берёт `tests/modules.py:TABLE_VENUE_MODULES`. Данные, которые должны дойти
  и до базы с `--keep-existing` (графики `SHIFTS`, склад `INGREDIENTS` /
  `TECH_CARDS`, зоны `DELIVERY_ZONES`, бренд `BRAND_COLORS`), — один раз,
  пока у заведения их нет (признак переживает правки тестировщика), и через
  сервисы или проверку модели.
- CI — `.github/workflows/tests.yml` (подробно — `docs/engineering/TESTING.md`,
  «GitHub Actions»): SQLite и PostgreSQL 16 с Redis 7, Python 3.12 как в
  `infrastructure/docker/Dockerfile`; ключ Fernet создаётся на запуск, секретов
  у задания нет и не добавлять без согласия владельца; Ruff в CI нет (AA-053).
- Продакшен: `docker-compose.prod.yml`, `core.settings.production`,
  зависимости — `requirements.lock` через pip-compile; обновлять зависимости —
  только с согласия владельца.
