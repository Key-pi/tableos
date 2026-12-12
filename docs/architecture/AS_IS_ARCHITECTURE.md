# Botera Shop — архитектура как она есть

**Статус:** поведение, которое реализовано сейчас, сверено с кодом ветки
`clean-project-rules` 2026-11-14 (сверка документации после PQ-031–PQ-052:
каналы заказа, возвраты, языки, сервис ботов, сети, Mini App, каталог, Admin,
нагрузка, схема зала). Документ описывает, что код делает
сегодня, а не задуманный дизайн. Задуманный дизайн — в
[`TARGET_ARCHITECTURE.md`](TARGET_ARCHITECTURE.md); открытые дефекты — в
[`../audits/ARCHITECTURE_AUDIT.md`](../audits/ARCHITECTURE_AUDIT.md).

**Ссылки на код:** в виде `path:symbol`, а не по номерам строк, чтобы ссылки
переживали обычные правки. Ссылки с номерами строк в реестре аудита относятся
к базовому коммиту аудита `b17ce5b` и сохранены как историческое
доказательство.

## Граница системы и процессы

Botera Shop (во внутренних именах — `tableos`) — модульный монолит на
Django 5: одна база PostgreSQL, Redis, процесс polling aiogram и воркеры
Celery. SQLite — только явный локальный режим (`DJANGO_USE_SQLITE=true`);
его поведение блокировок не соответствует PostgreSQL.

```mermaid
flowchart LR
  TG[Пользователи Telegram] --> BOT[процесс polling aiogram]
  BOT --> DJ[доменные модули Django]
  ADMIN[Django Admin] --> DJ
  DJ --> PG[(PostgreSQL)]
  DJ -->|on_commit .delay| REDIS[(брокер Redis)]
  BEAT[Celery beat] --> REDIS
  REDIS --> CELERY[воркер Celery]
  CELERY --> DJ
  CELERY --> TG
```

| Процесс | Точка входа | Ответственность | Модуль настроек по умолчанию |
|---|---|---|---|
| Django web/Admin | `core/wsgi.py`, `core/asgi.py`, `core/urls.py` | демо-страница, `/admin/` (с `/admin/language/` и `/admin/point/<точка>/`), `/health/`, Mini App и экран кухни `/app/` (`webapp/urls.py`), запасная раздача `/media/` | `core.settings.production` |
| Management-команды, `runserver` | `manage.py` | миграции, наполнение демо-данными, `runbot`, `ensure_admin`, `create_business` | `core.settings.local` |
| Telegram-бот | `manage.py runbot` → `bot/supervisor.py:BotSupervisor` | сервис ботов: polling всех исправных активных `BotInstance`, список перечитывается раз в минуту; в одном процессе или с `--processes N` в N процессах, каждый бот ровно в одном (`bot/services/runtime.py:configs_for_shard`). `bot/main.py:run_polling` — только эмулятор и нагрузочный тест | `core.settings.local` (через `manage.py`) |
| Воркер Celery | `celery -A core.celery worker` → `core/celery.py` | уведомления персонала и гостей, сообщения о возврате, рассылки, метрики, снимок нагрузки | `core.settings.local` |
| Celery beat | `celery -A core.celery beat` | из `CELERY_BEAT_SCHEDULE`: `process-scheduled-broadcast-campaigns` (1 мин), `record-system-snapshot` (1 мин), `recover-stalled-broadcast-campaigns` (5 мин), `cancel-expired-transfer-orders` (5 мин), `expire-idle-table-sessions` (5 мин), `refresh-daily-partner-metrics` (15 мин), `forget-old-network-message-points` (1 день) | `core.settings.local` |
| PostgreSQL 16, Redis 7 | `docker-compose.yml` | долговечные данные; брокер и хранилище результатов Celery | — |

`docker-compose.yml` объявляет `db`, `redis` (оба с healthcheck), разовый
`init` (`infrastructure/docker/init.sh`: проверка `BOT_TOKEN_ENCRYPTION_KEY`,
`migrate`, `seed_baseline_demo --keep-existing`, если `DEMO_SEED` не
`false`; демо — четыре заведения с разными настройками: сеть Night Owl из
двух точек, одна со всеми модулями, кафе Riverstone и магазин растений
«Зелена полиця», `apps/partners/management/demo_data.py`), затем `web` (Django `runserver`), `worker` (очередь `default`,
`WORKER_CONCURRENCY` процессов), `broadcasts` (очередь `broadcasts`, один
процесс `--pool=solo`), `beat` и `bot` (`manage.py runbot --wait --processes ${BOT_PROCESSES:-1}`); они
стартуют только после успешного `init`. Хосты базы и Redis внутри Docker
подставляет сам compose (`db`, `redis`), рабочая копия смонтирована в `/app`.
Наружу открыт только порт web (8000); база и Redis доступны с компьютера
только с `infrastructure/docker/compose.ports.yml`.
`beat` и сервис `bot` должны работать ровно в одном экземпляре (несколько
процессов бота — только через `--processes` внутри одного сервиса). Пошаговый запуск —
`docs/engineering/DEVELOPMENT.md`. Все процессы, кроме веба, по умолчанию
берут `core.settings.local` (`DEBUG=True`), если `DJANGO_SETTINGS_MODULE` не
задан явно.

Нагрузочный стенд — `infrastructure/loadtest/` (имитатор Telegram Bot API,
виртуальные гости и персонал, история за год); как запускать и последние
цифры — `docs/engineering/LOAD_TESTING.md`. В рабочем окружении он не
участвует: его `site/sitecustomize.py` подключается только через
`infrastructure/loadtest/env.sh`.

Admin — на языке пользователя (uk/ru/en, PQ-040, [LANGUAGES.md](LANGUAGES.md)):
- подписи моделей, полей и вариантов — `verbose_name` в моделях, по-русски
  в коде (`tests/core/test_admin_language.py`), переводы — в
  `locale/{uk,en}/LC_MESSAGES/django.po`;
- разделы — `AppConfig.verbose_name`;
- строки темы Unfold — `locale/{ru,uk}/LC_MESSAGES/theme.po`; `django.mo`
  собирает `infrastructure/scripts/messages.py compile`, gettext не нужен;
- язык пользователя — `core/middleware.py:UserLanguageMiddleware`, проверка —
  `tests/core/test_admin_i18n.py`.

Продакшен (AA-038, `docs/engineering/DEPLOYMENT.md`): `docker-compose.prod.yml`
задаёт `core.settings.production` всем процессам. Модуль отказывается
стартовать со слабыми значениями (`_refuse`) и включает HTTPS-only, HSTS,
whitenoise и кэш в Redis. Сервисы:

- `init` — `check --deploy` и миграции, без демо;
- `web` — `collectstatic` и gunicorn на `127.0.0.1` (`WEB_WORKERS`, по
  умолчанию 3); фото меню отдаёт Caddy на хосте;
- `worker`, `broadcasts`, `beat`, `bot`;
- `redis` с паролем;
- `backup` — `infrastructure/docker/backup.sh`, суточный `pg_dump`.

Образ ставит зависимости из `requirements.lock` и в продакшене работает от
пользователя `app`. Вход в Admin ограничен: после 5 неверных паролей
учётная запись закрыта на 15 минут (`core/security/login_throttle.py`,
`core/urls.py`). CI — GitHub Actions (`.github/workflows/tests.yml`, раздел
«Тесты и проверки»).

Очереди: `default` и `broadcasts`; в `broadcasts` направляется только
`notifications.send_broadcast_campaign`. Поскольку `CELERY_TASK_QUEUES`
объявлены, воркер без `-Q` слушает обе очереди. В Docker их слушают разные
сервисы (`worker` и `broadcasts`), чтобы рассылка не задерживала рабочие
уведомления (AA-044). Отправка в Telegram из воркера идёт через одно
постоянное соединение на процесс
(`apps/notifications/telegram_transport.py`): бот и HTTP-сессия живут в
отдельном потоке с собственным циклом событий, доставка лишь передаёт туда
запрос; ошибки Telegram возвращаются как прежде.

## Модули приложения и их зона

Установленные приложения по порядку: `unfold`, Django contrib, `bot`,
`webapp` (адаптер Mini App, без моделей), затем `partners`, `users`, `tables`,
`menu`, `orders`, `billing`, `bonuses`, `employees`, `notifications`,
`analytics`, `poster` (`apps/integrations/poster`, подключение к кассе Poster,
PQ-058). В `core` — общие базовые классы,
ограничение Admin по партнёру, Celery, шифрование, логирование и настройки.

| Область | Хранимые понятия | Где реальная оркестрация | Примечания |
|---|---|---|---|
| Партнёры | `Partner`, `Network`, `BotInstance`, `PartnerBotSettings`, `OpeningHours`, `BotText`, `NetworkGuestChoice`, `BotMessagePoint`, `NetworkWallet`, `BusinessRequest` | `clean()` моделей (`Partner.clean` отклоняет неизвестные часовые пояса), `BotInstance.set_token`, `partners/opening_hours.py`, `partners/networks.py` (точки сети, точка обновления, бот точки), `partners/languages.py` и `bot_texts.py` (языки, свои тексты), `partners/mini_app.py`, `partners/services.py:record_bot_runtime_states` | `PartnerBotSettings` хранит флаги модулей, их настройки и реквизиты для перевода; подписи кнопок и сообщения — каталог текстов и `BotText` (PQ-040). Часовой пояс по умолчанию `Europe/Kyiv`. Часы работы — интервалы через полночь, свои у самовывоза и доставки (PQ-038). |
| Пользователи и личность | `User`, глобальный `TelegramAccount`, партнёрский `GuestProfile`, `AdminAccessProfile`, `AdminSectionPermission`, `AdminLoginLink` (одноразовая ссылка входа в Admin из бота, PQ-045) | `users/services.py:get_or_create_guest_profile`, `find_guest_by_customer_code`, `create_anonymous_guest` | Одна Telegram-личность → один профиль гостя на партнёра; у анонимного гостя визита Telegram нет (PQ-052). Телефон, адрес и получатель гостя хранятся в профиле. Меню и стартовая страница Admin — `users/admin_navigation.py`, `admin_dashboard.py`. |
| Столы | `Hall`, `Table`, `TableVisit`, `TableSession`, `Reservation` | `tables/services.py` (активация, визиты, стол с планшета), `tables/floor_plan.py` (схема и статусы), `tables/reservations.py` (бронь) | Активация по QR, визиты стола, закрытие только после расчёта. `timed_out` выставляет beat `tables.expire_idle_table_sessions` (PQ-008); `expires_at` есть, но ничто его не выставляет. Бронь с гостем по коду, сообщения гостю и напоминание (PQ-056). |
| Меню | `MenuCategory`, `MenuBadge`, `MenuItem`, `MenuItemPhoto`, `MenuItemAttribute`, `MenuItemVariant`, `ModifierGroup`, `Modifier`, `StockItem`, `StockMovement`, `StockDocument` (прокси `StockReceipt`, `StockWriteOff`, `StockInventory`, `StockProduction`), `StockDocumentLine`, `TechCard`, `TechCardLine`, `MenuImport` | чтение — `menu/repositories.py`, `menu/catalog.py` (дерево, расписание); выбор и цена — `menu/options.py:resolve_choice`; остатки — `menu/stock.py`; документы склада — `menu/warehouse.py`; себестоимость по техкартам — `menu/tech_cards.py`; переводы — `menu/translations.py`; фото — `menu/photos.py`; меню из файла и выгрузка — `menu/menu_import.py`, `menu/menu_files.py` (PQ-065); остальное — Admin | Цена должна быть положительной (`menu_item_price_positive`). Отметки каналов: `available_at_table`, `available_for_pickup`, `available_for_delivery`, `available_for_shipping`; `MenuItem.is_sold_in(channel)`. Подробно — [CATALOG.md](CATALOG.md). |
| Заказы | `Cart`, `CartItem`, `Order`, `OrderItem`, `OrderStatusHistory`, `KitchenScreen`, `OrderStationReady` | `orders/services.py`; удалённые каналы — в `billing/remote_orders.py`; экран кухни и бара — `orders/kitchen.py` | Корзина, создание заказа по каналу (стол / самовывоз / доставка / отправка), заказ на стол с планшета, машина статусов, подтверждение получения гостем. `Order.channel`, `Order.requested_for`, `Order.payment_timing`, `Order.request_key`, `Order.REMOTE_CHANNELS` (старое имя `PREPAID_CHANNELS` — синоним). |
| Счета | `BillingRequest`, `Bill`, `BillOrder`, `BillItem`, `Payment`, `BillAdjustment`, `Refund`, `RefundLine`, `BillSplitShare` | ядро — `billing/services.py`; стол — `billing/table_bills.py`; удалённые каналы — `billing/remote_orders.py`; кнопки персонала для бота, Mini App и Admin — `billing/staff_actions.py`; деление — `billing/bill_split.py`, `billing/visit_settlement.py` | Создание и расширение счёта, оплата деньгами и бонусами, изменения и аннулирование, возвраты, действия после оплаты, деление поровну и редактор расчёта стола (PQ-009). |
| Бонусы | `BonusProgram`, `BonusTransaction` | `bonuses/services.py`, `bonuses/strategies.py` | Баланс на основе журнала с проверкой сверки (в сети с общими бонусами — по всем точкам). Быстрая продажа — заказ «На кассе» (`billing/counter_sales.py`, PQ-054); старые `WalkInSale` удалены миграцией `bonuses.0013` (строки журнала бонусов остались). Модуля нет (PQ-001): без работающей программы у заведения (`bonuses/selectors.py:bonuses_work_at`) гостю не показываются код для бонусов, баланс и кнопка «Бонусы» в боте и баланс в Mini App, а списание недоступно. |
| Сотрудники | `EmployeeProfile`, `EmployeeRate`, `StaffInvite`, `StaffShift`, `WorkPeriod`, `WorkPeriodEdit`, `Payroll` (прокси, страница «Зарплата») | `employees/selectors.py:get_staff_employee_by_telegram`, `employees/invites.py` (приглашения), `employees/network_staff.py` (копии персонала сети), `employees/schedule.py` (график смен, PQ-066), `employees/timesheet.py` (табель) | Профиль создаёт Admin или подтверждённое приглашение (PQ-046). Смены ставят владелец и менеджер в Admin «График смен»; смены сотрудника не пересекаются, напоминание — накануне в 18:00; приход и уход — «Начать / Закончить смену» в боте и на рабочем экране, табель с исправлениями по причине; с модулем заказы, вызовы и запросы счёта уходят тем, кто на смене, владельцу и менеджерам — всегда, никого на смене — всем (`timesheet.py:only_on_shift`); с настройкой «Официанты по столам» (PQ-067) в смене отмечаются столы и залы официанта (`StaffShift.tables`, `StaffShift.halls`), и события стола идут его официанту на смене; «Персонал» → «Зарплата» — часы × ставка, процент с оплат сотрудника, минус возвраты у того, кто заработал процент, за любой период и файлом Excel (`employees/payroll.py`); ставка и процент — с даты, по истории ставок (`employees/rates.py`), прошлые периоды не пересчитываются; у владельца и менеджера сети ставка одна — копия на другой точке платится по ставке основной ([STAFF_SCHEDULE.md](STAFF_SCHEDULE.md)). |
| Уведомления | `NotificationPreference`, `GuestCall`, `StaffNotification`, `BroadcastCampaign`, `BroadcastDelivery` | `notifications/services.py`, `tasks.py`, `telegram_transport.py` | Вся отправка в Telegram из воркера — здесь. |
| Аналитика | `PartnerDailyMetric`, `TrafficSource`, `SourceVisit`, `SystemSnapshot` | `analytics/services.py`, `analytics/sources.py`, `analytics/selectors.py` (отчёт сети), `analytics/dashboard.py` (стартовая страница), `analytics/system_load.py` (нагрузка), `analytics/stock_reports.py` (маржа по позициям) | Отчёт за день для персонала по запросу (с разбивкой по каналам заказа); снимок метрик раз в 15 минут; источники переходов (PQ-031); снимок нагрузки раз в минуту (PQ-051); отчёты склада в Admin «Отчёты» (PQ-064, шаг 6: маржа, движение, потери, что закупить — `menu/stock_reports.py`). |
| Poster (PQ-058, шаги 1–7б и предоплата v2 из [POSTER.md](POSTER.md)) | `PosterConnection`, `PosterRef`, `PosterOrderPush`, `PosterWebhookEvent`, `PosterGuestDiscount`, `PosterInstallation` | `integrations/poster/client.py` (запросы к API Poster через `httpx`, обмен кода OAuth на токен); подключение — `integrations/poster/services.py` (начало входа в сессии, возврат Poster `integrations/poster/views.py:oauth_callback` на `/integrations/poster/oauth/callback/`, без нажатия в Admin — установка из каталога: `PosterInstallation` и страница `/integrations/poster/install/` (`views.py:install`), владелец связывает её с заведением после входа (`services.py:link_installation`, шаг 8.3б), заведения нет — заявка (`services.py:request_installation`), «Заявки из Poster» и связь — у платформы (`admin.py:PosterInstallationAdmin`, шаг 8.3в), выбор точки, отключение); меню — `integrations/poster/menu_sync.py:sync_menu` (кнопка «Обновить меню», сразу после подключения, ночью — задача `poster.sync_all_menus`); какие поля меню принадлежат Poster — `integrations/poster/selectors.py`; склад Poster (владелец 2026-12-10) — настройка `PosterConnection.hide_out_of_stock`, выключена: товары и размеры без остатка на складах точки скрываются, снова есть — в продаже, остаток Botera у позиций из Poster не считается (`integrations/poster/stock_sync.py:sync_stock`, `set_stock_mode`; после меню и по вебхуку `stock` не чаще раза в минуту — `poster.sync_stock_due`); залы и столы из Poster (v3.1) — сразу после меню, `integrations/poster/floor_sync.py:sync_floor`, если включены столы: номер стола Botera (ключ QR) сохраняется, план, название и размеры — Poster (в Admin и на схеме — только чтение, `tables/admin.py:PosterFloorMixin`); настройки стола (v3.2) — `PosterConnection.table_accept` («ждёт „Прийняти“» или «сразу в чек»), официант заказов со стола — из сотрудников Poster с доступом к кассе (`integrations/poster/services.py:refresh_waiters`, `choose_waiter`), иначе кто подключил Poster (`selectors.py:table_waiter`); заказ со стола (v3.3) — после коммита сигнал `orders/signals.py:table_order_placed` → та же очередь `PosterOrderPush`, «Создать чек» (`POST /api/orders`, `integrations/poster/orders.py:build_table_order`) на стол Poster, каждый заказ — свой чек; статусы и деньги стола (v3.4) — касса ведёт заказ стола (`register_holds`): его нет в счетах Botera (`billing/table_bills.py:get_table_billable_orders`, `billing/visit_settlement.py`, отказ `billing/services.py:create_bill_from_orders`), «Прийняти» — «Принят», закрытый чек — свой счёт заказа источника «Касса (POS)», оплаченный без сотрудника и кешбэка (`billing/table_bills.py:record_table_register_payment`), отклонён — отмена (`cancel_table_order_by_register`), удалён — возврат «На кассе» или отмена (`undo_table_order_by_register`); меню стола (v3.5) — у заведения со столами из Poster свои позиции, варианты и добавки Botera на столе не продаются (`selectors.py:own_menu_hidden` для `table`, `poster_tables_on`; оформление и планшет персонала проверяют то же), строка про кассу в «Новый заказ» (`orders/services.py:_table_register_note`, `selectors.py:table_register_accept`), причина «ведёт касса Poster», почему стол не закрывается (`tables/services.py:_register_holds_reason`); вебхуки — `/integrations/poster/webhook/` (`integrations/poster/views.py:webhook`, подпись и входящий журнал — `integrations/poster/webhooks.py`, задача `poster.process_webhook`; приложение удалено в Poster — заведения аккаунта отключаются, `integrations/poster/webhooks.py:_app_removed`; изменение меню — обновление через минуту после последней правки, `poster.sync_menu_after_changes`); заказы самовывоза и доставки — на кассу онлайн-заказом (`integrations/poster/orders.py`: слушатель сигнала `billing/signals.py:remote_order_placed`, очередь `PosterOrderPush`, задачи `poster.push_order` и `poster.recover_order_pushes`); статусы и закрытый чек из Poster — `integrations/poster/statuses.py` (потерянный вебхук догоняет beat `poster.recheck_open_orders`; задача `poster.sync_order_state`: принят, отклонён, оплата по закрытому чеку — `billing/remote_orders.py:record_register_payment`, `cancel_remote_order_by_register`, «Завершён» — `orders/services.py:complete_order_from_register`); оформление в режиме Poster (шаг 7) — что берёт касса читают меню и оформление (`integrations/poster/selectors.py:register_takes`, `own_menu_hidden`): самовывоз и доставка только с оплатой при получении и без бонусов (`billing/remote_orders.py:payment_modes_for`, `get_remote_quote`, `place_remote_order`), «Меню в боте» (`PosterConnection.menu_mode`, `integrations/poster/services.py:set_menu_mode`) — свои позиции, варианты и добавки Botera там не продаются (`menu/catalog.py:not_sold_in`, `sold_in_channels`, `menu/repositories.py`, `menu/options.py:catalog_choices`) или продаются, а заказ с ними остаётся в Botera; персонал (шаг 7): «Новый заказ» — со строкой «Заказ уходит в Poster» (`integrations/poster/selectors.py:goes_to_register`), у заказа, который ведёт касса (`register_holds`, в списках — `with_register_mark`), в боте, Mini App и Admin только «Готово» и «В пути» (`orders/services.py:staff_statuses_for`, `billing/staff_actions.py:staff_order_actions`), принять, отменить, оплату, завершение и возврат (`billing/services.py:refund_bill_lines`, `register_refunds`) сервисы от сотрудника не принимают; касса закончила с заказом (чек удалён или отклонён) — он снова у Botera; перевод заранее (v2, PQ-061) — на кассу оплаченным, «Прийняти» подтверждает перевод (`billing/remote_orders.py:confirm_transfer_by_register`), пока касса ведёт заказ — сотрудник перевод не подтверждает и не отклоняет, таймер не отменяет, возврат перевода — сотрудник; скидка Poster в боте (v2.4) — скидка гостя по телефону `integrations/poster/loyalty.py:guest_discount` (хранится в `PosterGuestDiscount`; бот спрашивает вне общего потока базы — `bot/handlers/remote_checkout.py:_check_client_discount`), «без скидки» позиции — `PosterRef.no_discount` из меню, `integrations/poster/selectors.py:no_discount_items`; в расчёте и заказе — `integrations/poster/selectors.py:client_discount`, `billing/remote_orders.py:_register_discount` (по строке до копейки, кратно количеству — `billing/remote_orders.py:_line_discount`), `OrderItem.discount_amount`, `Order.discount_amount`, счёт — скидкой и `BillAdjustment` «Скидка клиента Poster»; перевод заранее — на кассу цены со скидкой | Адаптер к кассе заведения, для заказа и оплаты не обязателен (ADR-0010). Токен — шифром, как у ботов (`PosterConnection.set_access_token`), ни на одной странице Admin. Логин Poster из ответа OAuth проверяется до запроса: на этот адрес уходит секрет приложения. Ключ входящего вебхука — хеш полей события вместе с `data` (Poster шлёт несколько событий одного объекта в одну секунду). `httpx` пишет адрес запроса с токеном в журнал на INFO — его журнал поднят до WARNING (`core/logging/config.py`). Меню: Poster читается до транзакции, запись — под блокировкой строки `PosterConnection`; цены позиций и вариантов — в копейках, добавок — в гривнах; удалённое в Poster скрывается; стоп-лист Botera переживает синхронизацию (`PosterRef.hidden_in_poster` — что Poster сказал в прошлый раз). Вебхук: подпись md5 с секретом приложения, без неё — 403 и ничего не пишется; заведение — по подписанному логину `account`, а не по `account_number`; повтор события — одна строка и одна задача (уникальный ключ). Заказ на кассу: billing про Poster не знает (сигнал после коммита, `send_robust` — сбой интеграции не ломает заказ); не передаётся то, чего касса не берёт (бонусы, позиции и добавки не из Poster) — `failed` и сообщение персоналу (`notifications/services.py:notify_staff_about_order_problem`); неясная ошибка — повтор, но сначала поиск своего онлайн-заказа по метке среди вебхуков `incoming_order`. Закрытый чек (PQ-059): остаток счёта Botera — оплата способом кассы без сотрудника, источник «poster» и номер чека, без кешбэка (`record_payment(award_cashback=False)`); деньги считает касса (PQ-061, 2026-11-24): взяла меньше счёта — оплата её суммой и `BillAdjustment` «Разница с чеком кассы» (скидка счёта), больше — по счёту Botera и пометка; сумма — точная, без округления наличных (`round_sum`, PQ-061, 2026-12-08; округление — `PosterOrderPush.poster_rounding`); чек удалён (возврат или отмена на кассе) — `billing/remote_orders.py:undo_remote_order_by_register`: деньги кассы — `Refund` «На кассе» без сотрудника (`refund_bill_lines(by_register=True)`, сотрудник этот способ не выбирает), неоплаченный — отмена; перевод заранее касса не возвращает — «верните перевод» персоналу; итог чека и «Требует внимания» — в `PosterOrderPush`; без оплаты или денег, деньги приняты в Botera, отменённый заказ — пометка и одно сообщение персоналу. |
| Mini App | — (адаптер, как бот) | `webapp/views.py` (гость), `webapp/staff_*.py` (рабочий экран), `webapp/kitchen_views.py` (экран кухни) | Вызывает те же сервисы, что бот; подробно — [MINI_APP.md](MINI_APP.md). |

### Модули заведения

Каждый модуль — переключатель в `PartnerBotSettings` (Admin: «Настройки» →
«Настройки бота»), включается отдельно (PQ-033). Зависимости проверяет
`apps/partners/models.py:PartnerBotSettings.clean`. У нового заведения все модули
выключены (PQ-053): владелец включает нужные сам, пока ни одного нет — на стартовой
странице Admin шаг «Включите нужные модули». У заведений, созданных раньше,
значения не менялись (миграция `partners.0033` меняет только значение по
умолчанию, SQL у неё пустой). Бот без строки настроек
(`bot/services/content.py:BotContent.defaults`) берёт те же значения из модели.
Демо включает модули явно.
Новый переключатель
добавлять в эту таблицу — иначе падает `tests/core/test_docs.py`.

| Переключатель | В Admin | По умолчанию | Требует | Подробно |
|---|---|---|---|---|
| `module_menu_enabled` | Меню | выкл. | — | [CATALOG.md](CATALOG.md) |
| `module_showcase_enabled` | Расширенная витрина | выкл. | — | [CATALOG.md](CATALOG.md) |
| `module_options_enabled` | Варианты и добавки | выкл. | — | [CATALOG.md](CATALOG.md) |
| `module_stock_enabled` | Склад (остатки позиций — его простой режим; товары и ингредиенты, приходы, списания, инвентаризации, PQ-064) | выкл. | — | [CATALOG.md](CATALOG.md) |
| `module_tech_cards_enabled` | Техкарты (состав, себестоимость и наценка; работает и без «Склада», PQ-064) | выкл. | меню | [CATALOG.md](CATALOG.md) |
| `module_tables_enabled` | Столы и QR-сессии | выкл. | — | [B3_2_VISITS_AND_BILL_CHANGES.md](B3_2_VISITS_AND_BILL_CHANGES.md) |
| `module_floor_plan_enabled` | Схема зала | выкл. | столы | [FLOOR_PLAN.md](FLOOR_PLAN.md) |
| `module_table_orders_enabled` | Заказ на стол с планшета | выкл. | схема зала, заказы | [FLOOR_PLAN.md](FLOOR_PLAN.md) |
| `module_reservations_enabled` | Бронь столов | выкл. | схема зала | [FLOOR_PLAN.md](FLOOR_PLAN.md) |
| `module_pickup_enabled` | Самовывоз | выкл. | хотя бы один способ оплаты; для перевода — реквизиты | [PICKUP.md](PICKUP.md) |
| `module_delivery_enabled` | Доставка | выкл. | как самовывоз | [DELIVERY.md](DELIVERY.md) |
| `module_shipping_enabled` | Отправка почтой | выкл. | как самовывоз; хотя бы одна служба и один вариант оплаты пересылки | [SHIPPING.md](SHIPPING.md) |
| `module_cart_enabled` | Корзина | выкл. | меню, заказы | этот документ, «Сессия гостя, меню, корзина и заказ» |
| `module_orders_enabled` | Заказы | выкл. | меню; столы, самовывоз, доставка или отправка | этот документ, «Сессия гостя, меню, корзина и заказ» |
| `module_billing_enabled` | Счета и оплаты | выкл. | заказы (запрос счёта гостем — при столах) | [B3_2_VISITS_AND_BILL_CHANGES.md](B3_2_VISITS_AND_BILL_CHANGES.md), [REFUNDS.md](REFUNDS.md) |
| `module_staff_call_enabled` | Вызов персонала | выкл. | столы | этот документ, «Уведомления и рассылки» |
| `module_quick_sale_enabled` | Быстрые продажи | выкл. | меню | продажа на кассе ([COUNTER_SALE.md](COUNTER_SALE.md)) |
| `module_reports_enabled` | Отчёт дня | выкл. | — | этот документ, модуль «Аналитика» |
| `module_webapp_enabled` | Mini App (меню и заказ в приложении) | выкл. | корзина, `WEBAPP_BASE_URL` | [MINI_APP.md](MINI_APP.md) |
| `module_staff_screen_enabled` | Рабочий экран персонала (Mini App) | выкл. | `WEBAPP_BASE_URL` | [MINI_APP.md](MINI_APP.md) |
| `module_kitchen_screen_enabled` | Экран кухни и бара | выкл. | заказы | [MINI_APP.md](MINI_APP.md) |
| `module_staff_schedule_enabled` | Графики сотрудников (смены в Admin, «Мой график» в боте и на рабочем экране, напоминание накануне, табель, уведомления тем, кто на смене, зарплата, PQ-066) | выкл. | — | [STAFF_SCHEDULE.md](STAFF_SCHEDULE.md) |

### Фактические зависимости импорта

Целевая схема разрешает только `tables → users` и запрещает `core → apps`.
Сейчас в коде такие прямые зависимости (продакшен-модули без тестов и
миграций, включая импорты внутри функций; пересчитано разбором AST
2026-11-14):

```text
bot           -> все доменные приложения
webapp        -> все доменные приложения и bot (права персонала, тексты)
analytics     -> billing, bonuses, employees, menu, orders, partners, tables, users
billing       -> bonuses, employees, menu, notifications, orders, partners, tables, users, poster (selectors.py: что берёт касса)
orders        -> billing, employees, menu, notifications, partners, tables, users, poster (selectors.py: заказ ведёт касса — кнопки персонала; заказ к столу — сигнал `orders/signals.py` после коммита, слушает poster)
tables        -> billing, bonuses, notifications, orders, partners, users, poster (Admin столов и схемы: поля из Poster только для чтения)
notifications -> billing, employees, menu, orders, partners, tables, users
bonuses       -> menu, orders, partners, users
partners      -> analytics, bonuses, employees, menu, notifications, orders, tables, users (Admin, сети, наполнение демо-данными)
menu          -> orders, partners, users, poster (Admin меню: поля из Poster только для чтения; selectors.py: свои позиции и добавки при «Только меню Poster»)
employees     -> partners, users
users         -> analytics, orders, partners (только меню и стартовая страница Admin)
poster        -> billing (сигнал заказа), menu, notifications, orders, partners, tables, users (меню, залы и столы из Poster, заказы на кассу, сообщение персоналу, права владельца, разделы прав Admin)
core          -> partners, users (core/admin_mixins.py); orders, partners, tables (core/urls.py)
```

В `billing` зависимость от `tables` есть только у `table_bills.py`; ядро
`billing/services.py` вызывает его единственным импортом внутри функции
после оплаты (ADR-0009). `apps.notifications.services ↔
apps.notifications.tasks` — цикл, разорванный только импортами внутри
функций; принят в B5. `core → apps` остаётся в двух адаптерах:
`core/admin_mixins.py` (ограничению Admin нужны модели партнёров) и
`core/urls.py` (демо-страница, которая вне `DEBUG` отвечает только `ok` и не
раскрывает счётчики). Оба — принятые исключения-адаптеры (AA-031).

## Работа бота и маршрутизация

`bot/main.py:create_dispatcher` регистрирует внешние middleware обновлений
`LoadCounterMiddleware` (счётчик нагрузки, PQ-051) и `PartnerRuntimeMiddleware`
и подключает роутеры в порядке `start`, `points`, `session`, `menu`, `order`,
`remote_checkout`, `profile`, `billing`, `guest_call`, `staff_refunds`,
`staff_invites`, `staff`. aiogram останавливается на первом подходящем
обработчике, поэтому порядок — это поведение.

1. `runbot` запускает сервис ботов `bot/supervisor.py:BotSupervisor`
   (PQ-041, PQ-042). Раз в минуту (`--reload-interval`, по умолчанию 60 с) он
   читает список (`bot/services/runtime.py:scan_bot_configs`) и проверяет
   каждый активный `BotInstance` отдельно. Бот с шаблонным, некорректным,
   нерасшифровываемым или повторяющимся токеном и бот в режиме webhook
   пропускаются, остальные работают. Новый бот начинает отвечать, а
   выключенный останавливается на следующей проверке. Бот со сменённым
   токеном перезапускается. Сервис перезапускать не нужно. Каждый бот
   опрашивается своим циклом `getUpdates`. Первый запрос — с `timeout=0`,
   чтобы сразу подтвердить токен. Обновления всех ботов идут в один
   диспетчер (`feed_update`), по задаче на обновление. Сбой одного бота
   других не задевает. Если Telegram отвечает «Unauthorized» (токен отозван),
   останавливается только этот бот. Его не пробуют снова, пока в Admin не
   сохранят другой токен. «Conflict» (токен опрашивает ещё одна программа)
   и сетевые ошибки повторяются с паузой. Что нашёл сервис, пишется в
   `BotInstance.runtime_state` и `runtime_checked_at`
   (`apps/partners/services.py:record_bot_runtime_states`, только
   изменения). Владелец видит это в Admin → Боты, колонка «Состояние».
   Без `--wait` команда выходит с ошибкой, если в её части нет ни одного
   исправного бота. С `--wait` (так запускает Docker) сервис стартует и
   ждёт, пока бот появится в Admin. Бот приостановленного партнёра
   запускается и получает ответ из п. 2 (PQ-013). Строгая
   `load_active_bot_configs` (ошибка при любом неисправном боте) осталась
   для эмулятора, нагрузочного теста и проверок демо-данных.
   С `--processes N` команда запускает N дочерних `runbot --shard-index K
   --shard-count N` и сама только следит за ними: каждый берёт ботов, у
   которых `bot_instance_id mod N = K` (`configs_for_shard`), поэтому бот
   опрашивается ровно одним процессом при любом порядке и составе ботов.
   Если дочерний процесс завершился сам, команда останавливает остальных и
   выходит с ошибкой (Docker перезапускает сервис); по `SIGTERM` останавливает
   всех и выходит нормально. Причина (нагрузочный тест 2026-10-25, AA-043):
   все обращения бота к базе идут через один поток `sync_to_async`, процесс
   занимает одно ядро.
2. На **каждое обновление** `bot/middlewares/partner_runtime.py` за одно
   обращение к потоку базы (`_start_of_update`) заново загружает
   `BotInstance` с `Partner` и настройками одним запросом
   (`bot/services/context.py:load_update_bot`), решает, бот ли это сети
   (`bot/services/network.py:network_update_point`), проверяет партнёра
   (`checked_partner`) и язык (нагрузочный тест 2026-11-05: раньше бот
   читался дважды и было три перехода в поток). Обновление отключённого экземпляра
   бота молча отбрасывается; приостановленный партнёр получает
   `Работа бота приостановлена, ожидайте обновлений.` (сообщением или
   всплывающим ответом на callback). Опрос выключенного бота сервис
   останавливает на следующей проверке, приостановленного — продолжает.
   Обработчики этого же обновления,
   вызывая `resolve_partner_for_bot_token`, получают уже проверенного
   партнёра без запроса (`partner_for_this_update`, AA-047); следующее
   обновление проверяет заново.
   Затем middleware определяет язык человека и свои тексты заведения
   (`bot/services/language.py:language_context`, PQ-040) и выполняет
   обработчик внутри `core.i18n.texts(...)`; подробно —
   [LANGUAGES.md](LANGUAGES.md). Уведомления персоналу и гостю собираются
   на языке получателя (`apps/partners/languages.py:speaking_to_employee`,
   `speaking_to_guest`); Admin — на языке пользователя
   (`core/middleware.py:UserLanguageMiddleware`, переключатель в шапке —
   `apps/users/views.py:set_admin_language`), по умолчанию украинский.
3. Обработчики снова вызывают `resolve_partner_for_bot_token` и строят
   `bot/services/content.py:BotContent`: модули — из `PartnerBotSettings`,
   кнопки и сообщения — из каталога на языке обновления со своими текстами
   владельца (`apps/partners/bot_texts.py`, `BotText`, PQ-040).
4. Действия reply-клавиатуры сопоставляются по точному тексту через
   `bot/filters/content.py:PartnerButtonFilter` — с подписью кнопки на любом
   языке (каталог и свои тексты заведения из контекста обновления), без
   запросов к базе. `BotText.clean` отклоняет пустую, многострочную и
   совпадающую с другой кнопкой того же языка подпись.
5. Обработчики персонала определяют исполнителя через
   `bot/handlers/staff.py:_resolve_staff_employee_by_telegram_id` →
   `employees/selectors.py:get_staff_employee_by_telegram`, что требует
   активного `EmployeeProfile`, активного `User` и `User.partner`, равного
   партнёру бота. Каждый callback персонала заново определяет исполнителя и
   проверяет нужное право (`_can_manage_billing`, `_can_view_tables`,
   `_ensure_open_orders_allowed`, `_ensure_quick_sale_allowed`). Права
   сочетают `User.role` с флагами модулей партнёра; общие для бота и
   рабочего экрана Mini App — `bot/services/staff_rights.py`.
6. Экраны персонала (PQ-044): в рабочий режим ведут `/staff` и кнопка
   «🧑‍🍳 Рабочий режим» на клавиатуре (`GuestAction.STAFF` — только
   активному сотруднику заведения, `bot/services/navigation.py`). Каждый
   раздел — одно сообщение, которое меняется на месте: список заказов,
   уведомлений, столов, счетов по 8 строк со страницами
   (`bot/keyboards/staff.py:page_slice`, `pager_row`, callback
   `<раздел>:p:<n>`), карточка открывается по нажатию и ведёт назад
   («← К заказам», «← К счетам», `staffhome`). Гость в карточках —
   `GuestProfile.staff_label` (имя, @username, код), не Telegram ID. У
   нового заказа с переводом заранее в списке «💳 Проверить оплату», а не
   «Взять в работу». Уведомление о смене статуса не приходит сотруднику,
   который её сделал (`_create_staff_notifications_for_status_change`,
   `actor_user`). Вызов персонала — `notifications.GuestCall` (одна строка на
   нажатие гостя, уведомления сотрудников ссылаются на неё): под
   уведомлением «🏃 Иду» (`staffcalltake:`), первый нажавший берёт вызов,
   гостю — «… идёт к вам», у остальных их сообщение дописывается «✓ Идёт:
   <имя>» (`StaffNotification.telegram_message_id`, задача
   `notifications.announce_guest_call_taken`).

Все сообщения бота отправляются в `ParseMode.HTML` (свойства бота по
умолчанию в `bot/main.py` и `notifications/services.py:_send_telegram_messages`).
С B3.1 значения свободного текста (заведение, меню, гость, сотрудник,
комментарии, подписи) экранируются через `bot/utils/html.py:escape_html` в
боте и `notifications/services.py:_escape_html` в уведомлениях; шаблоны
партнёра — доверенная разметка с экранированными подставляемыми значениями;
текст рассылки отправляется как разметка, написанная партнёром.

## Основные сценарии домена

### Сессия гостя, меню, корзина и заказ

Каталог (PQ-049, `docs/architecture/CATALOG.md`): подкатегории в два уровня
(`MenuCategory.parent`, дерево — `apps/menu/catalog.py:catalog_tree` для бота
и Mini App); расписание категории — вне времени видна, но не продаётся
(`first_not_on_sale` при добавлении в корзину, заказе по кодам и оформлении
за столом и удалённого заказа); модуль «Расширенная витрина»
(`module_showcase_enabled`): порция, старая цена, метки (`MenuBadge` и
готовые), ещё фото (`MenuItemPhoto`), характеристики (`MenuItemAttribute`),
артикул и штрихкод. Формы категории и позиции в Admin знают точку сотрудника
до проверки (`apps/menu/admin.py:venue_form`), поэтому проверки «родитель из
этой точки» и «уникально в точке» срабатывают в форме. Модуль «Варианты и
добавки» (`module_options_enabled`): варианты позиции со своей ценой
(`MenuItemVariant`) и группы добавок (`ModifierGroup`, `Modifier`) на позициях
или категориях; что выбрано и сколько стоит, решает одна функция
`apps/menu/options.py:resolve_choice` — для бота, Mini App, корзины,
оформления и быстрой продажи. Та же позиция с другим выбором — другая строка
корзины (`CartItem.choice_key`); строки корзины меняются по своему id. Имя
строки заказа включает выбор, цена — его сумму (`OrderItem.variant`,
`OrderItem.modifiers` — для отчётов и остатков), поэтому счёт, экран кухни и
возвраты не менялись. При оформлении выбор проверяется заново
(`apps/orders/services.py:stale_choice_message`). Модуль «Остатки»
(`module_stock_enabled`, позиции с `track_stock`; у позиции с вариантами —
остаток варианта): заказ списывает при оформлении
(`apps/menu/stock.py:reserve_for_order` из `create_order`), отмена
возвращает (`release_order` из `transition_order_status`), корзина не берёт
больше, чем есть (`check_room`), продажа на кассе списывает и может уйти ниже
нуля (`reserve_for_order`, канал `counter`), возврат кладёт на склад только с отметкой
персонала (`refund_bill_lines(restock=True)`, `refund_can_restock`). Каждое
изменение — `StockMovement` с остатком после; остаток лежит в товаре склада
строки (`StockItem`, склад, шаг 1, PQ-064; `MenuItem.stock_item`,
`MenuItemVariant.stock_item`); гость видит только «нет в наличии» и
«осталось мало» (`state_of`), персонал — число. При «Складе» и «Техкартах»
(склад, шаг 4) порция с техкартой списывает её ингредиенты вместо своего
товара (`_wanted`, `tech_cards.selling_by_cards`); с настройкой
`tech_cards_hide_short` блюдо без ингредиентов на порцию гостю «нет в
наличии» и онлайн не оформляется (`tech_cards.mark_dishes`), касса продаёт.
Полуфабрикат (склад, шаг 5) — товар склада со своей техкартой на партию
(`TechCard.product`, `output`); его готовят заранее документом
«Приготовление» (`warehouse.py:post_document`), сырьё может уйти в минус.
Каждое движение остатка помнит себестоимость единицы своего момента и
среднюю после (`StockMovement.unit_cost`, `cost_after`, склад, шаг 6) — по ним
отчёты склада в «Отчётах». У заведения на Poster склад ведёт Poster: с
настройкой `PosterConnection.hide_short_dishes` (склад, шаг 7) блюдо
скрывается, когда ингредиента на складе Poster не хватает на порцию
(`integrations/poster/stock_sync.py`, техкарта — `PosterRef.recipe`). Admin: новое
число на странице позиции — пересчёт (`count_stock`), сохранение остального
поле остатка не пишет; «Движение остатков» — только чтение. Переводы
каталога (шаг 4): у категорий, позиций, вариантов, групп добавок, добавок,
характеристик и своих меток — `translations` по языкам; владелец заполняет их
в Admin для включённых языков гостей, кроме основного
(`apps/menu/admin.py:TranslatedAdminMixin`, `TranslatedInlineMixin`); гость
видит перевод (`apps/menu/translations.py:translated`), строки корзины и
своих заказов — на своём языке (`line_names_in`), персонал, экраны кухни,
счета и Admin — сохранённое имя на основном языке. Меню из файла (PQ-065):
«Позиции меню» → «Меню из файла» — Excel или CSV по шаблону, который даёт
выгрузка; предпросмотр, затем «Загрузить» один раз
(`apps/menu/menu_import.py:apply_import`); позиция совпадает по артикулу,
без него — по категории и названию; позиции из Poster не трогаются, при
«Только меню Poster» загрузки нет. Подробно — [CATALOG.md](CATALOG.md).

1. `/start table_<номер>_<токен>` → `tables/services.py:activate_table_session`
   (в боте `visit_choice="ask"`). Каждая сессия принадлежит **визиту стола**
   (`TableVisit`, ADR-0007): одна компания за столом; у стола может быть
   несколько активных визитов. Если за столом уже есть другая компания с
   сидящим гостем, бот спрашивает «Подсесть к компании (с HH:MM, гостей: N)»
   или «Начать новый визит» (callback-и `tv:j:<визит>` / `tv:n:<стол>`, UUID
   в hex); гость, уже сидящий в активном визите стола, остаётся в нём.
   Вызовы сервиса по умолчанию используют `auto` (подсесть к компании за
   столом, иначе начать новую). Начало визита, пока открыт другой визит
   стола, уведомляет персонал (`StaffNotification` категории `table_visit`).
   Активация блокирует `GuestProfile → Table → свои сессии гостя →
   TableVisit`; стол — `FOR NO KEY UPDATE`, чтобы не задерживать проверку
   внешних ключей на стол в чужой транзакции при фиксации (AA-040). Затем
   активация закрывает предыдущую активную сессию гостя у партнёра
   **независимо от неоплаченных заказов** (PQ-007), создаёт новую сессию и
   применяет бонусные программы `VISIT` с ключом идемпотентности
   `table_session:<id>:program:<id>`. Частичное уникальное ограничение
   `unique_active_table_session_per_partner_guest` гарантирует одну активную
   сессию на гостя и партнёра. Визит закрывается сам, когда в нём никто не
   сидит и он рассчитан (нет неоплаченных заказов и открытого счёта);
   `close_table_visit` — команда персонала. Пустая сессия истекает сама
   (PQ-008, `tables/services.py:expire_idle_table_sessions`, beat каждые
   5 минут): без заказов (отменённые не в счёт) и без открытого запроса счёта,
   если `PartnerBotSettings.table_session_idle_minutes` (240 по умолчанию,
   от 15 минут до 72 часов, «За столом») ничего не происходило — последнее из начала сессии и изменений её
   корзины, заказов и запросов счёта. Сессия становится `timed_out`, визит
   закрывается, если в нём больше никто не сидит; корзина гостя сохраняет
   позиции. Блокировки: активные корзины гостя → сессия → визит; оформление за
   столом тоже начинает с корзины и после её блокировки перепроверяет, что
   сессия ещё открыта (иначе «отсканируйте QR-код ещё раз»).
2. Команды корзины в `orders/services.py` блокируют активную `Cart` гостя.
   Сначала гость выбирает способ заказа (PQ-043): скан QR стола или кнопка
   способа (клавиатура, `pick:<способ>` под меню и после /start) задают
   `Cart.channel` (`switch_cart_channel_for_telegram_user` убирает позиции,
   которые в этом способе не продаются — `MenuItem.available_at_table` /
   `available_for_pickup` / …). Выбранный способ —
   `ordering_channel_for_telegram_user`; пока он `None`, меню только для
   просмотра, а `add_menu_item_for_telegram_user` отвечает «Сначала
   выберите, как получите заказ» (сам выбирается только единственный способ
   при выключенных столах). Меню показывает только позиции и категории
   выбранного способа, оформление идёт по нему. Корзина стола принадлежит
   сессии: корзина с позициями старой сессии забрасывается, пустая
   переносится; корзина стола, чей гость ушёл, остаётся с позициями, но
   без выбранного способа. Корзина удалённого способа к сессии не
   привязывается; за столом из неё можно вернуться к столу
   (`cart:mode:table`). Без сессии корзина существует, только если заведение
   предлагает удалённые способы.
   `unique_active_cart_per_partner_guest` допускает одну активную корзину на
   гостя и партнёра.
3. Оформление → `create_order`: проверяет, что гость, стол, сессия и каждая
   позиция меню принадлежат партнёру, фиксирует названия позиций и цены из
   корзины, пишет `OrderStatusHistory` и создаёт строки `StaffNotification`,
   которые отправляются через `transaction.on_commit`. При оформлении за
   столом (`checkout_active_cart_for_telegram_user`) заново проверяются
   способ заказа, расписание категории, выбор вариантов и добавок, а
   остаток — в `create_order`; стоп-лист позиции (`is_available`) — только
   при добавлении в корзину — так решил владелец (AA-051). Удалённое оформление
   (`remote_orders.py:_active_cart`) перепроверяет и стоп-лист.
4. Смена статуса персоналом идёт через `transition_order_status`: заказ
   заново загружается с `select_for_update()` и проверяется по
   `ORDER_STATUS_TRANSITIONS`: `new → accepted|canceled`,
   `accepted → preparing|ready|canceled`, `preparing → ready|canceled`,
   `ready → delivering|completed|canceled`, `delivering → completed|canceled`.
   Завершение выставляет `received_at`.
5. **Самовывоз** (`Order.channel = pickup`, [PICKUP.md](PICKUP.md)):
   оформление корзины самовывоза выполняет
   `apps/billing/remote_orders.py:place_remote_order` — телефон обязателен,
   только в часы работы (`OpeningHours`), личный счёт выставляется сразу,
   бонусы по желанию; гость платит заранее переводом на
   `PartnerBotSettings.transfer_payment_details`. Персонал (владелец,
   менеджер, кассир) подтверждает (оплата `transfer`, статус `accepted`) или
   отклоняет (счёт аннулируется с причиной `payment_not_received`, бонусы
   возвращаются, статус `canceled`); неоплаченный заказ с переводом
   заранее иначе принять нельзя.
   **Способы оплаты** (PQ-033, [PAYMENT_OPTIONS.md](PAYMENT_OPTIONS.md)) —
   настройки модуля: `PartnerBotSettings.<модуль>_pay_transfer` /
   `<модуль>_pay_on_receipt`; `remote_orders.py:payment_modes_for` отдаёт
   включённые, гость выбирает (способ заказа без доступной оплаты гостю не
   показывается — `remote_orders.py:way_payable`), выбор пишется в `Order.payment_timing`
   (`prepaid` / `on_receipt`). Заказ с оплатой при получении принимается
   как обычно; персонал отмечает оплату
   (`record_payment_on_receipt`: `cash` или `terminal`) или отказ гостя
   (`cancel_unpaid_remote_order`: счёт аннулируется с причиной
   `guest_refused`, бонусы возвращаются).
   **Часы и уведомления по модулю** (PQ-038): у самовывоза и доставки могут
   быть свои часы (`OpeningHours.scope`; без своих — общие, без общих —
   всегда открыто; `partners/opening_hours.py:intervals_for`,
   `remote_orders.py:available_slots(channel=…)`); время заказа (PQ-063) —
   «Как можно скорее» или выбранные день и время в часах модуля
   (`billing/order_time.py:time_options`; шаг, ближайшее время, дни
   вперёд и заказ, когда закрыто, — `PartnerBotSettings.<модуль>_time_*`,
   `_lead_minutes`, `_days_ahead`, `_when_closed`; выбор пишется в
   `Order.requested_for`, проверяется `remote_orders.py:check_time_slot`;
   [PICKUP.md](PICKUP.md)); сотрудник получает
   уведомления о заказах только выбранных способов
   (`EmployeeProfile.notify_channel_*`,
   `orders/services.py:_staff_notification_recipients`); с модулем графиков —
   только на смене, кроме владельца и менеджеров (PQ-066,
   `employees/timesheet.py:only_on_shift`); с «Официантами по столам» —
   официанту, у которого этот стол в смене (PQ-067).
   **Неоплаченные заказы** (PQ-036): `place_remote_order` под блокировкой
   гостя отказывает, если у него уже `PartnerBotSettings.remote_unpaid_orders_limit`
   открытых неоплаченных удалённых заказов (`open_unpaid_remote_orders`;
   0 — без лимита, по умолчанию 2); заказ с переводом заранее, оплату
   которого никто не подтвердил за `transfer_wait_minutes` (по умолчанию 60,
   не меньше 15, 0 — выключено), отменяет задача beat
   `billing.cancel_expired_transfer_orders` — кроме заказа, который ведёт
   касса Poster: там перевод подтверждает кассир (v2, PQ-061).
   **Доставка** (`Order.channel = delivery`, [DELIVERY.md](DELIVERY.md), PQ-032)
   идёт тем же путём, плюс адрес: текст обязателен
   (`remote_orders.py:save_guest_delivery_address`), геолокация по желанию
   (`save_guest_delivery_location`); последний адрес хранится в
   `GuestProfile.delivery_*`, снимок — в `Order.delivery_*`. Цена — по
   `PartnerBotSettings.delivery_fee` / `delivery_free_from`, проверяется
   `delivery_min_order` (`remote_orders.py:delivery_fee_for`); по зонам
   (PQ-063, шаг 2) — цена, порог, минимум и время зоны гостя: круги
   `partners.DeliveryZone` от точки заведения, зона — самый маленький круг с
   точкой гостя (`billing/delivery_zones.py:find_zone`,
   `remote_orders.py:delivery_price`), точка гостя обязательна, вне зон
   заказа нет; точка заведения — карта в Admin
   (`partners/forms.py:PartnerBotSettingsForm`), гостя — геолокация в боте
   или карта в Mini App (`webapp/views.py:location_view`); цена доставки
   — строка заказа `OrderItem.kind = delivery_fee` без позиции меню (ограничение
   `order_item_menu_item_matches_kind`), поэтому счёт, бонусы и отчёты её
   видят без отдельной логики. У персонала после `ready` — `delivering`
   («🚚 В пути»), затем `completed` («✅ Доставлено»)
   (`orders/services.py:get_available_staff_actions`).
   **Отправка почтой** (`Order.channel = shipping`, [SHIPPING.md](SHIPPING.md),
   PQ-034) — тот же путь без времени и часов работы: служба
   (`Order.Carrier`, включённые в `PartnerBotSettings.shipping_<служба>`) и
   получатель текстом (`remote_orders.py:save_guest_shipping_carrier`,
   `save_guest_shipping_destination`; последние — в `GuestProfile.shipping_*`,
   снимок — в `Order.shipping_*`); пересылка на выбор из включённых
   (`Order.shipping_cost`: `carrier` — платит получатель на почте, строки нет;
   `fixed` — строка «Пересылка» `OrderItem.kind = delivery_fee` по
   `shipping_fee` / `shipping_free_from`), минимальный заказ
   `shipping_min_order`. Оплата при получении у отправки — только
   наложенный платёж (`Payment.Method.COD`), его отмечают только у
   отправленного или полученного заказа, как оплату доставки у «в пути»
   (`remote_orders.py:PAID_AWAY_CHANNELS`, владелец 2026-11-10). После `ready` персонал вводит
   ТТН ответом на сообщение бота (`remote_orders.py:mark_order_shipped`:
   блокировка заказа, `Order.tracking_number`, переход в `delivering`;
   `transition_order_status` не пускает отправку в `delivering` без ТТН);
   гость получает ТТН, ссылку на отслеживание и кнопку «Получил(а)».
   **Возвраты** (PQ-037, [REFUNDS.md](REFUNDS.md)) — по оплаченному счёту любого
   канала: `billing/services.py:refund_bill_lines` (право как на изменение
   счёта; блокировки `Bill → BillItem → GuestProfile → Order`) пишет `Refund`
   и `RefundLine` (строка — один раз), увеличивает `Bill.refunded_amount`,
   возвращает долю списанных бонусов (`reversal`, `bill_refund`), снимает
   долю кешбэка не ниже баланса (`refund_cashback`), отменяет заказ, у
   которого возвращены все строки (кроме завершённого), и после коммита
   сообщает гостю. Бот — `bot/handlers/staff_refunds.py`, Admin — действие
   строк счёта. Отчёт дня вычитает возвраты.
   **Продажа на кассе** (`Order.channel = counter`, [COUNTER_SALE.md](COUNTER_SALE.md),
   PQ-054) — продавец проводит её сам одним действием
   (`billing/counter_sales.py:sell_at_counter`): заказ сразу `completed` и его,
   личный счёт, оплата наличными или картой (`record_payment`) и/или бонусами
   (`pay_bill_with_bonuses`); гость — по коду или анонимный гость продажи;
   остатки могут уйти ниже нуля; кешбэк — по программам «Покупка на кассе»
   (`bonuses/selectors.py:purchase_event_for`); повтор по `Order.request_key`
   возвращает ту же продажу. Рабочий экран Mini App («Наличные» / «Карта») и
   бот персонала («💵 Наличные» / «💳 Карта», `staffsale:pay:<способ>:<сумма>`).
6. Подтверждение получения гостем (`confirm_order_received_by_guest`)
   блокирует заказ и переводит его в `completed` из любого статуса из
   `GUEST_RECEIPT_CONFIRMABLE_STATUSES` (все нефинальные, включая `new`;
   решение владельца PQ-029). Без активного стола гость может подтвердить
   только свою отправку почтой (PQ-034). Это единственный переход по инициативе гостя;
   история записывает его как действие гостя.

### Счета и расчёт

Счета разделены по каналам (ADR-0009): ядро, не знающее каналов, —
`apps/billing/services.py` (счета из заказов, оплаты, бонусы, изменения,
аннулирование); расчёт канала «стол» — `apps/billing/table_bills.py` (выбор
визита, счета стола, запросы счёта гостем, действия после оплаты счёта
стола); удалённые каналы (перевод заранее или оплата при получении) —
`apps/billing/remote_orders.py`.
Ядро не импортирует `apps.tables`.

1. Запрос счёта гостем (`create_billing_request_for_telegram_user`) либо
   готовит черновик личного или общего счёта (`auto_prepared`), либо
   записывает запрос на особое деление (`open`) для персонала. Персонал
   также может собрать общий или личные счета по столу из бота или Admin.
2. Подходящие заказы выбираются **по визиту стола** (с B3.2 часть B):
   `get_table_billable_orders(visit_id=…)` возвращает невыставленные и
   неотменённые заказы этого визита (`visit_id=None` — старые заказы без
   визита). `create_bill_from_orders` отклоняет заказы разных визитов и
   сохраняет `Bill.visit`; `attach_orders_to_bill` принимает только заказы
   визита счёта. Запросы гостя используют визит гостя; счета стола от
   персонала и Admin — явный визит или единственный активный визит стола
   (`resolve_table_visit_for_billing`; при нескольких активных визитах выбирает
   персонал). Кнопка гостя «Запросить счёт» следует за визитом гостя.
3. `create_bill_from_orders` блокирует `Order → OrderItem`;
   `attach_orders_to_bill` — `Bill → OrderItem`.
   `BillItem.unique_active_order_item_bill_allocation` допускает одно
   **активное** распределение на `OrderItem`. С B3.2 часть A сотрудник с
   правом от владельца (или сам владелец) может убирать строки
   (`remove_bill_lines`), аннулировать счёт без денежных оплат (`void_bill`,
   применённые бонусы возвращаются записью журнала `reversal`, запросы
   счёта открываются снова) и отменять заказ в счёте (`cancel_order`).
   Убранные строки остаются неактивными для истории; каждое изменение —
   `BillAdjustment`. Счёт с применёнными бонусами можно только аннулировать;
   итог никогда не ниже оплаченного деньгами; заказы в оплаченных счетах
   отменить нельзя. Создание счёта блокирует заказы через
   `select_for_update(of=("self",))`, потому что PostgreSQL отклоняет
   `FOR UPDATE` по nullable-join `table` (AA-033).
4. `record_payment` блокирует счёт, отклоняет способ «бонусы»,
   неположительные суммы и суммы больше остатка, затем ставит
   `partially_paid` или `paid`. `pay_bill_with_bonuses` блокирует
   `Bill → Order → GuestProfile`, проверяет сверку журнала и баланса,
   применяет лимит партнёра при курсе 1 бонус = 1 грн и пишет оплату
   `bonuses`, только когда счёт покрыт полностью. `Bill.paid_amount` учитывает
   только денежные оплаты.
   Поровну на N частей (PQ-009, шаг 1, [BILL_SPLIT.md](BILL_SPLIT.md)):
   `apps/billing/bill_split.py` — `Bill.split_parts`, каждая часть —
   `record_payment(split_part=…)`; неоплаченные части делят остаток поровну,
   последняя берёт копейки; ограничение `unique_paid_split_part_per_bill`;
   только экран персонала. Редактор расчёта стола (PQ-009, шаг 3):
   `apps/billing/visit_settlement.py` раскладывает строки визита по гостям и
   в «Общее» (`services.create_bill_from_lines`; «Общее» — счёт `split` с
   `BillSplitShare`: чья часть), счета без денег пересобирает
   (`BillAdjustment` вида `relayout`), гость платит своё одним нажатием
   (`pay_for_guest`). Заказ оплачен, когда оплачены все счета с его
   строками; кешбэк — тому, кто платит (`services._award_bill_cashback`).
5. Когда счёт становится `paid`, `_process_post_payment_updates` ещё внутри
   транзакции оплаты: блокирует заказы счёта, завершает заказы в `ready` и
   `delivering`, выставляет `paid_at`, начисляет программы `ORDER_COMPLETED`
   один раз на заказ (ключ `order_paid:<order_id>:program:<id>`), отмечает
   запросы счёта обработанными и, если включено
   `PartnerBotSettings.auto_close_table_session_after_payment`, вызывает
   `table_bills.after_table_bill_paid` → `_close_settled_sessions_of_bill`:
   кандидаты — только сессии, которым принадлежат заказы этого счёта;
   у полностью рассчитанного кандидата ожидающие запросы отмечаются
   обработанными, и он закрывается; остальные сессии остаются открытыми.
   Этот шаг никогда не бросает исключение в оплату (PQ-027, исправлено в
   B3.1).

Фактический порядок блокировок оплаты:
`Bill → Order → GuestProfile → BillingRequest → TableSession → TableVisit`.
Изменение счёта: `Bill → BillItem → GuestProfile → Order`.
Принятие вызова персонала («🏃 Иду»): только строка `GuestCall`
(`notifications/services.py:take_guest_call`); кто взял — читается после
блокировки, не присоединённым (после ожидания PostgreSQL перечитывает только
заблокированную строку).

### Лояльность

`GuestProfile.loyalty_balance` — кэшированная проекция неизменяемого журнала
`BonusTransaction`. Каждое изменение блокирует строку гостя, отказывает, если
кэшированный баланс расходится с журналом (`assert_bonus_balance_reconciled`),
и затем синхронизирует его. Ключи идемпотентности с привязкой к источнику
уникальны в пределах партнёра. Продажа на кассе (PQ-054,
[COUNTER_SALE.md](COUNTER_SALE.md)) — заказ и счёт: бонусы по желанию
списываются оплатой счёта до денег, кешбэк — программы `MANUAL_PURCHASE`
(«Покупка на кассе», `bonuses/selectors.py:purchase_event_for`). Кешбэк за
оплаченный счёт — тому, кто платит (PQ-009, шаг 3): гостю счёта или гостям
частей «Общего»; общий счёт без гостя — гостю каждого заказа; начисление
помнит счёт, возврат снимает у получившего. У программ кешбэка есть база
начисления (`BonusProgram.accrual_base`, PQ-030): `full_total` (по умолчанию)
— со всей покупки; `money_paid` — за вычетом части, оплаченной бонусами: для
оплаченного заказа (и продажи на кассе) — его доля
бонусов счёта (`apps/billing/services.py:_bill_bonus_share_by_order`,
пропорционально его строкам в счёте, остаток — последнему заказу).
Минимальная сумма заказа сравнивается с полным итогом. `expires_at`
записывается при начислении, но бонусы ничто не сжигает. Management-команда
`apply_manual_purchase_bonus` начисляет без ключа источника, поэтому
повторный запуск начисляет снова.

Общие бонусы сети (PQ-047, этап 3, [NETWORKS.md](NETWORKS.md)). У сети с
`Network.bonus_mode = shared` журнал остаётся у точки операции, а тратится
один баланс. Это сумма журналов человека по всем точкам сети
(`apps/bonuses/services.py:bonus_balance`, `_network_ledger_balance`).
Сверка и синхронизация после блокировки гостя точки блокируют строку
`NetworkWallet` человека в сети. Порядок: `GuestProfile → NetworkWallet`,
поэтому две точки не потратят один баланс одновременно. Код гостя из любой
точки сети находит его в любой другой
(`apps/users/services.py:find_guest_by_customer_code`).

### Источники переходов (PQ-031)

Владелец создаёт в Admin (`apps/analytics/admin.py:TrafficSourceAdmin`,
раздел Analytics) источник с названием; код подставляется сам и после
создания не меняется. Ссылка `t.me/<бот>?start=src_<код>` показывается там
же. `bot/handlers/start.py:start_handler` получает профиль гостя через
`users/services.py:get_or_create_guest_profile_with_created` и, если параметр
`/start` — ссылка источника (`analytics/sources.py:parse_source_payload`),
вызывает `analytics/sources.py:record_source_visit` и показывает обычное
приветствие (не QR стола). Каждый переход — строка `SourceVisit`; переход,
создавший профиль гостя в заведении, помечен `is_new_guest` (первый
источник), частичное уникальное ограничение
`unique_acquiring_source_visit_per_guest` оставляет такой переход один на
гостя. Неизвестный, чужой или выключенный код игнорируется. В Admin список
источников показывает переходы и новых гостей за выбранный период; журнал
переходов — только для чтения.

### Подключение бизнеса одной командой (PQ-045)

`python manage.py create_business --name … --owner-telegram-id …
[--bot-token …] [--owner-name …] [--phone …] [--timezone …]`
(`apps/partners/management/commands/create_business.py`; без `--bot-token`
токен спрашивается скрыто, чтобы не остался в истории оболочки). Сценарий —
`apps/partners/onboarding.py:create_business`:

1. До транзакции: название, формат токена, Telegram ID, часовой пояс;
   затем `getMe` у Telegram (`fetch_bot_username`) — сеть вне транзакции.
   Бот с тем же именем уже подключён — отказ с названием заведения.
2. Одна транзакция: `Partner` сразу «Работает» (код — из названия, для
   кириллицы — из имени бота, занятый получает `-2`, `-3`…),
   `PartnerBotSettings` (все модули выключены, PQ-053), `BotInstance`
   (polling, токен шифруется), `TelegramAccount` владельца (уже есть — тот
   же), свой `User` владельца `tg<id>-<код точки>` без пароля,
   `EmployeeProfile` и `AdminAccessProfile` владельца (набор прав
   «Владелец», вход в Admin). Владелец другого бизнеса получает отдельный
   вход, как приглашённый сотрудник. Гонка двух команд за один бот —
   уникальное имя бота, `IntegrityError` → отказ, ничего не остаётся.
3. После коммита — `notifications.send_new_business_notice`: владельцу
   платформы через бот платформы (`PLATFORM_BOT_TOKEN`,
   `PLATFORM_OWNER_TELEGRAM_ID`; пусто — никому) «Новый бизнес»: название,
   бот, владелец и его Telegram ID, ссылка на заведение в Admin, на языке
   платформы (`send_new_business_notice_now`).

Бот подхватывает супервизор в течение минуты (PQ-042). API для будущего
Hub — вместе с Hub (владелец, 2026-11-19); он вызовет тот же
`create_business`.

**Регистрация в боте платформы (шаг 3, владелец 2026-12-12: «Бот платформы
в Shop, потом переедет в Hub», «Создаёт в @BotFather и присылает токен, мы
ведём по шагам»).** Бот платформы (`PLATFORM_BOT_TOKEN`) опрашивает первый
процесс ботов (`bot/supervisor.py:start_platform_bot`) своим диспетчером
(`bot/platform_bot.py`, тексты — на языке Telegram человека, шаги — в
памяти процесса). Диалог (`bot/handlers/platform_signup.py`): /start —
что это, «🚀 Подключить бизнес» и «🔐 Admin — <название>» по каждому своему
бизнесу (одноразовая ссылка, как в «Рабочем режиме», только своему
бизнесу — `onboarding.py:owner_profile`); название; шаги в @BotFather;
токен — сообщение с ним сразу удаляется из чата, `getMe` — через
`asyncio.to_thread`. Правила — `apps/partners/onboarding.py:sign_up_business`:
первый бизнес человека (`SELF_SIGNUP_BUSINESSES`, по умолчанию 1; копии
владельца сети не считаются) создаётся сразу тем же `_create`, что и у
команды; следующий — `BusinessRequest` (токен зашифрован, одна ждущая
заявка на бота — частичный уникальный индекс), владельцу платформы — сообщение
с «✅ Разрешить» / «✖️ Отклонить»; решает только `PLATFORM_OWNER_TELEGRAM_ID`
(`decide_business_request`): разрешение заново спрашивает `getMe` (токен
мог смениться) и создаёт бизнес, решение — один раз, токен заявки
стирается; человеку — сообщение на его языке. Блокировка: `TelegramAccount`
человека (`no_key`), пока считаются его бизнесы — две регистрации разом не
пройдут лимит обе (тест на PostgreSQL); решение — `BusinessRequest`.

**Вход в Admin по одноразовой ссылке (шаг 2, решено 2026-11-19).** В
«Рабочем режиме» бота кнопка «🔐 Войти в Admin»
(`bot/handlers/staff_admin_login.py`) — владельцу и сотрудникам, которым
владелец дал Admin (`AdminAccessProfile.can_access_admin`); копия
владельца или менеджера сети входит своим собственным входом
(`apps/users/admin_login.py:admin_login_user`). `issue_admin_login_link`
хранит только SHA-256 ссылки (`AdminLoginLink.token_hash`), срок — 15 минут.
Адрес — `core/site.py:site_address` (`WEBAPP_BASE_URL`, иначе первый
`DJANGO_CSRF_TRUSTED_ORIGINS`). Страница `admin/enter/<ссылка>/`
(`apps/users/views.py:admin_enter`) на GET только показывает заведение,
человека и «Войти» — предпросмотр ссылки её не тратит; POST
(`redeem_admin_login_link`) под блокировкой строки ссылки проверяет, что
она не использована и не устарела и что Admin ещё открыт этому человеку
(`admin_partner_ids`), отмечает `used_at`, входит без пароля и открывает
точку, из бота которой пришла ссылка. Пароль в Admin по-прежнему можно
задать: на странице пользователя у поля «Пароль» кнопка «Задать пароль» /
«Сбросить пароль» (`apps/users/forms.py:PasswordWithButtonWidget`; копия
виджета в Unfold для Django 5.2 эту кнопку теряла — владелец, 2026-11-19).

### Приглашения сотрудников (PQ-046)

Сотрудника добавляет владелец или менеджер, без суперпользователя.
Сценарии — `apps/employees/invites.py`, адаптеры — бот
(`bot/handlers/staff_invites.py`) и Admin
(`apps/employees/admin.py:StaffInviteAdmin`, раздел «Сотрудники»).

1. В «Рабочем режиме» кнопка «👥 Пригласить сотрудника» (владельцу и
   менеджеру) → роль → `create_staff_invite`. Роли — менеджер, кассир,
   официант, кальянщик; владельца пригласить нельзя (PQ-035). Право
   проверяет `roles_invitable_by` (активный пользователь и профиль этого
   заведения, роль владельца или менеджера). Строка `StaffInvite` хранит
   случайный код (`secrets.token_urlsafe(16)`), роль, кто выдал и срок —
   24 часа. Ссылка `t.me/<бот>?start=inv_<код>` показывается в боте с
   кнопкой «📤 Переслать ссылку». В Admin её показывает страница
   приглашения.
2. `bot/handlers/start.py:start_handler` узнаёт `inv_…`
   (`parse_invite_payload`) и вызывает `claim_staff_invite`. Под
   блокировкой приглашения проверяется: не отменено, не использовано другим
   человеком, не истекло, человек ещё не сотрудник (тогда ссылка остаётся
   ему). Статус становится `claimed`. Повторное нажатие тем же человеком
   второй раз выдавшего не спрашивает. Выдавшему приходит «👥 Новый
   сотрудник» с кнопками `staffinv:y:<hex>` / `staffinv:n:<hex>`, на его
   языке.
3. `decide_staff_invite` (бот или действие Admin) снова проверяет право в
   этот момент. Решает выдавший или владелец, и только пока у него
   остаётся право на эту роль. При подтверждении создаётся `User`
   (`tg<id>-<заведение>`, роль приглашения, без пароля, без доступа к
   Admin) и `EmployeeProfile` с этим Telegram. Бывший неактивный сотрудник
   того же Telegram восстанавливается с новой ролью, дубля нет. Человеку
   приходит сообщение и клавиатура с кнопкой «Рабочий режим» — на его
   языке. При отклонении приходит отказ. Отправка — после коммита; ошибка
   Telegram решение не откатывает.

Порядок блокировок: `StaffInvite → EmployeeProfile` (возвращаемый бывший
сотрудник). Гонки двух нажатий и двух подтверждений проверены на PostgreSQL
(`tests/apps/employees/test_invites.py:ClaimRaceTests`). Удалять приглашения в
Admin нельзя — их отменяет действие «Отменить ссылку».

### Уведомления и рассылки

- Договор доставки (ADR-0008, B4): ни один вызов Telegram не выполняется
  внутри транзакции базы. Уведомления персонала и обновления статуса заказа
  для гостя ставятся через `transaction.on_commit` и доставляются **хотя бы
  один раз**: временные ошибки Telegram выбрасывают `RetryableDeliveryError`,
  и задача повторяется (`acks_late`); уже `sent` уведомление персонала
  пропускается, а неактивный или отписавшийся сотрудник/пользователь ничего
  не получает.
- Вызовы персонала гостем (`request_staff_assistance`) адресуются ролям по
  `User.role` и используют паузу «проверить, затем создать» по недавним
  уведомлениям того же стола.
- Рассылки доставляются **не больше одного раза** на гостя и кампанию:
  `send_broadcast_campaign` блокирует кампанию, ставит её в `scheduled` и
  ставит задачу после коммита. Задача записывает аудиторию строками
  `BroadcastDelivery`, захватывает пачку (`pending → sending`, skip-locked),
  заново проверяет допуск (отписан/заблокировал → `skipped`), отправляет без
  открытой транзакции и сохраняет каждый итог (`sent`, `failed` или
  `unknown` при неоднозначной ошибке сети или сервера), затем ставит
  следующую пачку или завершает кампанию.
  `recover_stalled_broadcast_campaigns` (beat) переводит захваты старше
  30 минут в `unknown` и продолжает или завершает зависшие кампании.
  Счётчики считаются по строкам доставки.

### Схема зала (PQ-052, шаг 1)

Модуль `module_floor_plan_enabled` (требует столы): залы `Hall` — сетка
клеток, у `Table` — зал, клетка, размер и форма. Пишет их только
`apps/tables/floor_plan.py:save_hall_layout` — зал целиком, с проверкой
границ партнёра, сетки и наложений, под блокировкой строки зала
(`Hall → Table`). `table_states` считает статус каждого стола по активному
визиту: зовут (незанятый вызов не старше 3 часов), просят счёт (открытый
запрос), гости, свободен; плюс гости, начало визита и сколько стол должен.
Admin: «Схема зала» (`HallAdmin`, список залов заменён схемой) — «Сейчас» со
статусами (обновляется каждые 15 с) и «Расставить» для права менять столы;
Mini App персонала: вкладка «Столы» рисует схему, если модуль включён
(`tables_view` → `plan`); число столов, где зовут или просят счёт, приходит
в состоянии экрана (`table_alerts`, в версии) и горит на вкладке «Столы».
Подробно: `FLOOR_PLAN.md`.

Шаг 2 — заказ на стол с планшета (модуль `module_table_orders_enabled`):
`apps/orders/services.py:create_staff_table_order` проверяет сотрудника
(официант, кассир, менеджер, владелец этого заведения) и модуль, строит
строки по правилам заказа гостя за столом (`resolve_staff_order_lines`),
открывает сессию через `apps/tables/services.py:open_staff_table_session`
(новый визит у свободного стола или выбранная компания; устаревший экран —
`StaleTablePage`; блокировки как у активации) и сразу принимает заказ.
Для кого (PQ-009, шаг 2): выбранный гость компании (`session_id`), гость по
коду или ещё один гость без бота (`new_guest`); по умолчанию — первый гость
без бота. Гости компании — `apps/tables/services.py:visit_guests` («Гость 1»,
«Гость 2»), число людей — `TableVisit.guests_count` и `visit_headcount`
(не меньше гостей в списке), [FLOOR_PLAN.md](FLOOR_PLAN.md).
`GuestProfile.telegram_account` бывает пустым — анонимный гость визита
(`users/services.py:create_anonymous_guest`): без рассылок, сообщений о
статусе, бонусов, не находится по коду. Его не видно (PQ-055): в Admin
«Гости» — только люди (`users/admin.py:GuestProfileAdmin.get_queryset`;
ссылка из заказа открывает его карточку без кода), в отчёте дня — «Гость без
бота» вместо кода (`analytics/services.py:_guest_label`), в счётчике
активных гостей дня (`refresh_partner_daily_metric`) не считается; так же
анонимный гость продажи на кассе. Повтор по `Order.request_key`
возвращает тот же заказ. Mini App: `webapp/staff_table_orders.py`.

Шаг 3 — бронь (модуль `module_reservations_enabled`, требует схему):
`apps/tables/models.py:Reservation` (время, длительность, `ends_at`, гости,
имя, телефон, комментарий, статус «Ждём»/«Пришли»/«Не пришли»/«Отменена»,
визит). Пишет только `apps/tables/reservations.py`: создание и перенос под
блокировкой строки стола с проверкой пересечения (`Table (no_key) →
Reservation`), «Пришли» — визит через `open_staff_table_session` или
привязка к уже сидящей компании по подтверждению, «Не пришли» (после
времени) и «Отменить». Бронируют официант, кассир, менеджер, владелец этого
заведения. `table_states` показывает свободный стол «reserved» за час до
брони и «late» через 15 минут, `table_alerts` с `reservations=True` добавляет
опоздавшие брони в тот же запрос. Mini App: `webapp/staff_reservations.py`
(список дня, сохранение, действия); Admin: `ReservationAdmin` (форма через
сервис, кнопки действий).

Бронь гостя с ботом (PQ-056): необязательный код клиента
(`Reservation.guest`). Имя и телефон, если их не ввели, берутся из профиля
(имя и фамилия Telegram, `GuestProfile.phone`); неизвестный код — отказ.
Форма Mini App показывает гостя по коду сразу, как «Продажа»
(`reservations.booking_guest`).
«Пришли» сажает этого гостя (`open_staff_table_session(guest=…)`, с
`visit_id` — к уже сидящей компании); без кода — анонимный гость визита.
Блокировки «Пришли» с гостем: `GuestProfile → Table (no_key) → Reservation`,
как у активации по QR. После коммита бот пишет гостю
(`notifications.send_reservation_notice`): подтверждение при брони и
смене гостя, «Бронь изменена» при новом времени или столе
(`PartnerBotSettings.reservation_confirm_guest`), напоминание за
`reservation_reminder_minutes` до времени (beat `tables.remind_reservations`,
`Reservation.reminded_at` — один раз; перенос обнуляет). Об отмене не пишет.

### Нагрузка платформы (PQ-051)

Страница «Нагрузка» в меню «Платформа» Admin — только для суперпользователя
(`apps/analytics/admin.py:SystemSnapshotAdmin`, `platform_only`; заведение
получает 403 и не видит пункт). Каждый процесс сайта и бота считает запросы и
обновления с их временем в памяти (`core/middleware.py:LoadCounterMiddleware`
— первая прослойка, без статики, `/media/` и `/health/`;
`bot/middlewares/load_counter.py` — первая прослойка диспетчера) и не чаще
раза в 10 секунд добавляет их в хеш минуты в Redis (`core/load_counter.py`,
`botera:load:<минута>`, живёт 15 минут); без Redis счёт теряется, запрос
идёт как обычно. В тестах счётчик выключен (`LOAD_COUNTER_ENABLED`). Раз в
минуту beat `analytics.record_system_snapshot` пишет `SystemSnapshot`
(`system_load.py:take_snapshot`): процессор — по разнице тиков `/proc/stat`
с прошлым снимком, память, загрузка и диск машины, соединения, размер базы и
самый долгий запрос PostgreSQL, длина очередей Celery и счётчики прошлой
целой минуты; снимок на минуту один, старше 8 дней удаляются. Страница
(`load_report`) показывает последний снимок, ботов, работающих партнёров
(`system_load.py:active_partners` — по точкам: нагрузку дают точки, сеть из
трёх точек — три) против `PLATFORM_CAPACITY_PARTNERS` (35 — нагрузочный тест
2026-11-05),
заказы сегодня (`PartnerDailyMetric`), предупреждения красным (снимка нет
больше 3 минут — стоят worker или beat; процессор, память, диск, соединения,
долгий запрос, очередь, сломанные боты, 80% потолка партнёров) и графики
Unfold за сутки (точка — 10 минут) или неделю (точка — час); обновляется сама
раз в минуту. Предупреждения страницы в Telegram не уходят; ошибки — уходят
(ниже).

**Ошибки — владельцу платформы в Telegram** (PQ-039, владелец 2026-12-12, до
бота Hub): `core/logging/error_reports.py:TelegramErrorHandler` на корневом
логгере каждого процесса (веб, бот, Celery — `CELERY_WORKER_HIJACK_ROOT_LOGGER`
выключен) превращает запись `ERROR` в сообщение бота платформы
(`PLATFORM_BOT_TOKEN` → `PLATFORM_OWNER_TELEGRAM_ID`): что случилось, где
(страница без строки запроса, бот по @имени — это заведение, фоновая задача,
модуль), строка нашего
кода, когда — на языке платформы. Токены, пароли, e-mail, телефоны и
значения из ошибок базы вырезаются (`scrub`). Одинаковая ошибка — не чаще
раза в `ERROR_REPORT_WINDOW` (30 мин), следующее сообщение говорит, сколько
раз она повторилась; счётчики — в кэше (Redis), без него — в памяти
процесса. Отправляет один поток процесса вне запроса и транзакции, очередь
ограничена; неудачная отправка — предупреждение, не новый отчёт. В тестах
выключено (`ERROR_REPORTS_ENABLED`). Тесты: `tests/core/test_error_reports.py`.

## Владение данными, партнёры и права

Большинство доменных моделей наследуют
`core/database/models.py:PartnerBoundModel`, который добавляет только внешний
ключ `partner`. Правила базы, связывающего связанные строки с одним
партнёром, нет (AA-002, PQ-020). Проверки на уровне приложения есть в
`create_order`, сервисах бонусов, блокировках счетов в пределах `partner_id`
и в поиске объектов ботом через партнёра.

`core/admin_mixins.py:ScopedAdminMixin` ограничивает списки, права на
объекты, выбор FK/M2M и сохранение inline по `AdminAccessProfile.partner`
пользователя, прячет фильтр списка и поле `partner` от пользователей
арендатора и сопоставляет разделы Admin с правами CRUD и чувствительными
правами. Суперпользователь не ограничивается. С B3.1 `UserAdmin` арендатора
не показывает суперпользователей, а в `OrderAdmin` поля `guest`, `table` и
`table_session` только для чтения.

Admin построена на Unfold целиком (шаг 1 приведения Admin в порядок,
PQ-050): все страницы — `core/admin_mixins.py:BoteraModelAdmin` (его
наследует `ScopedAdminMixin`), inline — `unfold.admin.TabularInline` /
`StackedInline`, у объявленных вручную полей форм — виджеты Unfold.
Меню слева — по задачам заведения, а не по приложениям Django
(`apps/users/admin_navigation.py:sidebar`, `UNFOLD["SIDEBAR"]`): «Сегодня»,
«Заказы и счета», «Меню», «Склад» (модуль «Склад», право раздела «Склад»;
набор прав «Кладовщик» видит только его, PQ-064), «Гости и бонусы»,
«Маркетинг», «Персонал», «Отчёты», «Настройки». Пункт виден, если открыть страницу позволяют её права
(`has_module_permission`), а страница модуля — пока модуль включён
(`PartnerBotSettings.module_*_enabled`). Рядом с пунктом, куда можно добавить
запись, — «+» (`add_link`, есть право `add`; рисует
`templates/unfold/helpers/app_list.html` — копия шаблона Unfold 0.110 с этой
добавкой). У «Заказов» — число новых, у «Счетов» — открытых запросов счёта.
Служебные таблицы (`ScopedAdminMixin.service_table`: строки и история
заказа, корзины, строки, связи и изменения счетов, запросы счёта, сессии и
визиты столов, доставки рассылок, уведомления персонала, настройки сообщений
гостей) не в меню и не на главной заведения; права на них прежние, они
открываются вкладками своей страницы (`admin_navigation.py:tabs`,
`UNFOLD["TABS"]`) — вкладка видна, если её можно открыть. Карточка
заведения и настройки бота (`single_record`) открываются сразу формой своей
записи. Колонка «Заведение» (`partner_columns`) в списках заведения не
показывается. Суперпользователь видит ещё группу «Платформа» (служебные
таблицы, Telegram-аккаунты, группы) и «Все приложения».

Poster (PQ-058, шаги 1–3 и 7): «Настройки» → «Poster» — карточка подключения
без токена и без кнопок «Сохранить» (форма ничего не пишет), рядом вкладка
«Заказы в Poster». Владельцу заведения или сети — кнопки «Подключить Poster» /
«Подключить заново» (POST на `connect/`), «Это точка «…»», «Обновить меню»
(пока подключение работает; итог и замечания — сообщениями), переключатель
«Меню в боте» («Показывать и свои позиции Botera» / «Показывать только меню
Poster», шаг 7; пока Poster работает — пометка, что самовывоз и доставка
без бонусов Botera, а заказ с переводом приходит на кассу оплаченным и
«Прийняти» подтверждает перевод, v2) и «Отключить
Poster» (`ObjectActionsMixin`, сервисы `integrations/poster/services.py` и
`integrations/poster/menu_sync.py`); выбранная точка сразу загружает меню
(`integrations/poster/views.py:bring_menu`). Пока заведение работает с Poster,
у категорий, позиций, групп добавок из Poster поля Poster только для чтения с
пометкой «приходят из Poster», варианты и добавки таких строк не добавляются
и не удаляются (`apps/menu/admin.py:PosterFieldsMixin`,
`PosterRowsInlineMixin`); стоп-лист позиции работает; в списке позиций — колонка «Из Poster» (`integrations/poster/selectors.py:with_poster_mark`). Карточка подключения для заведения — с названиями точек, без сырых ответов Poster (тариф, список точек — только платформе). Соответствия объектов
и входящие вебхуки видит только платформа.

Стартовая страница заведения («Сегодня», шаг 2, PQ-050) —
`apps/users/admin_dashboard.py:dashboard` (`UNFOLD["DASHBOARD_CALLBACK"]`),
рисует `templates/admin/index.html`; счёт — только чтение,
`apps/analytics/dashboard.py`. «Требует внимания», деньги первыми: переводы
ждут подтверждения (через сколько первый отменится по
`transfer_wait_minutes`), гости ждут счёт (`BillingRequest` «открыт» и «счёт
подготовлен»), оплата при получении не отмечена (заказ «в пути» или
«завершён», `paid_at` пуст), новые заказы (без ждущих перевода; красным —
если самый давний ждёт больше 10 минут), посылки без ТТН, остатки (ниже нуля,
нет в наличии, мало — `apps/menu/stock.py:items_in_stock_state`, фильтр
«Остаток» в списке позиций), бот не отвечает (выключен или сервис ботов его не
запустил), экраны кухни без работающего экрана. Каждая карточка ведёт в список
ровно того, что посчитано. «Сегодня» — `build_daily_operations_report` (как
отчёт дня в боте): выручка, средний чек (как в `PartnerDailyMetric`), заказы,
покупки, гостей за столами и чек на гостя (если за столами кто-то был),
открытые заказы и счета. Покупка (PQ-009, шаг 2): визит стола — одна,
сколько бы счетов его ни оплатили; любой другой оплаченный счёт — одна
(`DailyOperationsReport.purchases_count`); средний чек — выручка на покупку;
гостей за столами — люди визитов, начатых за день (`visit_headcount`); чек на
гостя — деньги канала «стол» на них. То же — в отчёте дня Mini App и бота и в
`PartnerDailyMetric` (`sales_count` — покупки, `table_guests`,
`average_per_guest`). Быстрые действия и «Что ещё настроить»
(бот, модули — пока ни один не включён, меню, реквизиты, способы оплаты, часы,
столы, сотрудники, адрес и телефон — `setup_steps`). Каждая часть видна только тому, кто может открыть
страницу, куда она ведёт, и пока включён её модуль; реквизиты — только
владельцу. Счётчик «Счета» в меню считает те же запросы. Платформа видит
стартовую страницу Unfold, как раньше.

Кнопки действий (шаг 3, PQ-050) — `core/admin_mixins.py:ObjectActionsMixin`:
над страницей записи блок «Что сделать» (`templates/admin/botera/object_actions.html`),
каждая кнопка — POST на `<id>/act/` с CSRF; сервер проверяет право изменять
запись (`has_change_permission`), что запись этой точки (`get_object`) и что
кнопка всё ещё доступна (иначе «страница устарела», ничего не меняется), и
вызывает сервис владельца; отказ сервиса показывается сообщением. Заказ —
`apps/orders/admin.py:order_admin_actions`: ровно кнопки карточки бота и
Mini App (`staff_order_actions`, подписи — `describe_order_action`, общие
для Mini App и Admin; подписи статусов — одна копия
`apps/billing/staff_actions.py:STATUS_LABELS` для бота, Mini App и Admin);
«Отправлен» спрашивает ТТН; отмену заказа в счёте ведёт форма с причиной
(`mark_as_canceled`, PQ-028). В списке заказов колонка «Следующий шаг» сразу
после номера: первая кнопка вперёд (до того, как заказ у гостя, — его шаг,
потом деньги; отказы — только на странице заказа); кнопка отправляет форму
списка и возвращает к тому же списку (`?from=list`, только свой адрес).
Счёт — кнопки карточки счёта бота (`staff_bill_actions`: выдать, бонусами,
наличными, картой на остаток), «Убрать позиции» и «Возврат по строкам» ведут
в строки счёта, «Аннулировать» — в форму с причиной (`bill_change_rights`,
`user_can_adjust_bills`). Позиция меню — «В стоп-лист» / «Вернуть в меню»
(`is_available`) на странице и в строке списка.

Формы и подписи (шаг 4, PQ-050). В Admin заведения запись называет себя без
имени заведения (`core/labels.py`, включает
`core/middleware.py:VenueLabelsMiddleware` для запросов Admin не от
платформы): «Заказ #…», «Счёт #…», «Стол 5», гость — как его видит персонал
(`GuestProfile.staff_label`), категория — своим путём; платформа, бот, задачи
и журналы видят прежние полные подписи. Настройки бота — вкладками по тому,
что настраивает владелец (`apps/partners/admin.py:BOT_SETTINGS_GROUPS`:
каталог, заказы, за столом, самовывоз, доставка, почта, перевод, экраны,
языки и бот); настройки модуля видны, пока включён его переключатель
(`BOT_SETTINGS_SHOWN_WHEN` → `conditional_fields` Unfold, сразу при
переключении), сами переключатели модулей видны всегда; скрытое поле при
сохранении не теряется. Настройки бота заведение не добавляет и не удаляет.
Заказ и счёт: поля группами, части — вкладками; заказ показывает только
часть своего способа заказа (`OrderAdmin.FIELD_CHANNELS`: стол, время к
которому, адрес доставки, отправка); строки заказа и счёта, оплаты,
возвраты, изменения и история видны заведению на странице (раньше — только
платформе: права моделей Django для заведений не используются) — только для
чтения (`core/admin_mixins.py:RecordsInlineMixin`), второстепенные —
вкладками страницы. Позиция меню: «Где продаётся», «Витрина», «Остатки»,
«Переводы» — вкладками, фото и характеристики — вкладками страницы; способ
заказа, который заведение не включило, в форме и списке не показывается
(`CHANNEL_MODULES`), его отметка сохраняется. Список заказов заведения: номер,
следующий шаг, способ заказа, статус, сумма, гость; стол — пока включены
столы. Модуль заведения для страницы — `ScopedAdminMixin.module_on`
(одно чтение настроек на запрос). Счёт заведение в Admin
не удаляет — ни со страницы, ни «удалить выбранные» (`allow_partner_delete =
False` у `BillAdmin`, владелец 2026-11-10; продажа на кассе — тоже счёт): счёт
аннулируется с причиной, оплаченный — возврат; удалить может платформа.

Сети заведений (PQ-047, этап 1, [NETWORKS.md](NETWORKS.md)). Точка остаётся
партнёром. `Partner.network` объединяет точки, `AdminAccessProfile.extra_partners`
даёт менеджеру другие точки той же сети. Какие точки открывает человек,
решает `apps/partners/networks.py:admin_partner_ids`: владельцу сети — все,
остальным — своя плюс выданные. Открытую точку
`core/admin_mixins.py:current_admin_partner_id` берёт из сессии и
перепроверяет на каждом запросе. Переключатель — в шапке Admin. Сервисы,
которые проверяли «пользователь из этого заведения», теперь спрашивают
`acts_for_partner` / `owns_partner`: изменение счетов, подтверждение
перевода и ТТН, приглашения. Отчёт по сети — `NetworkAdmin.report_view`
по `PartnerDailyMetric`. Один бот на сеть (этап 2): у бота с
бота сети (`Network.bot`) точку обновления выбирает middleware
(`bot/services/network.py:network_update_point`). Порядок: точка сообщения
кнопки (`BotMessagePoint`), ссылка или выбор гостя, сохранённый выбор
(`NetworkGuestChoice`), единственная точка; иначе бот спрашивает. Дальше
обновление идёт как у собственного бота точки. Уведомления точки без своего
бота идут через бота сети (`bot_for_partner`) и начинаются с «📍 <точка>».
Рассылка «Всем гостям сети» (`BroadcastCampaign.whole_network`) и источник
«Для всей сети» (`TrafficSource.whole_network`) описаны в NETWORKS.md, шаг 2б.
Владелец сети и менеджер с выданными точками работают в боте всех своих
точек: `apps/employees/network_staff.py:sync_network_staff` держит в каждой
такой точке копию их профиля сотрудника (`EmployeeProfile.mirrored_from`),
сигналы `apps/employees/signals.py` вызывают синхронизацию при изменении
сети, доступа к Admin или своего профиля. Адрес точки (`Partner.address`)
владелец задаёт в карточке заведения.

Фото позиций меню (PQ-048, [MINI_APP.md](MINI_APP.md)). Владелец загружает фото
в Admin (`MenuItem.image`, JPG/PNG/WebP, предел `MENU_PHOTO_MAX_BYTES`), без фото
берётся ссылка (`MenuItem.photo_url`). При загрузке фото ужимается до WebP с
длинной стороной до 1200 px (`apps/menu/photos.py:compress_menu_photo`,
`MenuItem.save`), прежний файл удаляется; загруженные раньше —
`manage.py compress_menu_photos`. Файлы лежат в `MEDIA_ROOT` (в продакшене —
папка хоста `MEDIA_DIR`), каждый под новым случайным именем. В продакшене их
отдаёт Caddy по `/media/` (DEPLOYMENT.md, обязательно);
`core/media.py:serve_media` — запасной путь для разработки (только картинки
внутри `MEDIA_ROOT`, долгий кэш).

Telegram Mini App для гостя (PQ-048, этап 1, [MINI_APP.md](MINI_APP.md)) —
адаптер `webapp/`, как бот и Admin: страница `/app/<бот>/` и JSON API, которое
вызывает те же сервисы корзины, заказа и оплаты, что и бот. Каждый запрос
несёт `initData` Telegram; `webapp/auth.py:validate_init_data` проверяет
подпись токеном этого бота и срок (сутки), `webapp/context.py:guest_request` —
бота, точку (у бота сети — выбор гостя), её статус и модуль
`module_webapp_enabled`. Mini App предлагается только при `WEBAPP_BASE_URL`
на HTTPS (`apps/partners/mini_app.py`): кнопкой меню чата (ставит и снимает
сервис ботов, сверяясь с тем, что показывает Telegram, —
`getChatMenuButton`) и первой кнопкой в сообщении меню бота.
Этап 2 — рабочий экран персонала `/app/<бот>/staff/`, свой модуль
`module_staff_screen_enabled` (не зависит от гостевого Mini App и корзины)
(`webapp/staff_views.py`): открытые заказы и вызовы, обновление раз в 8 с
(пока ничего не изменилось — короткий ответ `unchanged` по отпечатку
`_state_version`),
те же действия, что в карточке заказа бота
(`apps/billing/staff_actions.py:staff_order_actions`, подписи —
`describe_order_action`; у заказа, который ведёт касса Poster, — только
«Готово» и «В пути», PQ-058, шаг 7), через те же сервисы;
сотрудник проверяется на каждом запросе (`webapp/staff_context.py`). По правам
рабочего режима (`bot/services/staff_rights.py`) — счета, столы, изменение и
аннулирование счёта, возвраты (`webapp/staff_billing.py`), быстрая продажа и
отчёт дня (`webapp/staff_sales.py`).
Этап 3 — экран кухни и бара `/app/screen/` без Telegram
(`webapp/kitchen_views.py`, модуль `module_kitchen_screen_enabled`): общий
планшет по ссылке из Admin (`KitchenScreen`, хранится хеш секрета), принятые
заказы точки, «Взять в работу» и «Готово» через
`apps/orders/kitchen.py` → `transition_order_status`; при разделённых бар и
кухне (`MenuCategory.station`) каждый экран отмечает свою часть
(`OrderStationReady`), заказ «Готов», когда отмечены все; блокировка — строка
заказа; место без работающего экрана считается «не указано»
(`covered_stations`). Продажа на кассе с экрана проводится один раз на ключ
(`Order.request_key`, [COUNTER_SALE.md](COUNTER_SALE.md)).

## Состояния и защиты, которые реально соблюдаются

| Понятие | Механизм перехода | Долговечная защита или блокировка сейчас |
|---|---|---|
| Статус заказа | `transition_order_status`; `cancel_order`; подтверждение гостем; завершение после оплаты; подтверждение/отклонение перевода, оплата при получении и отказ гостя (самовывоз, доставка) | Перезагрузка под блокировкой; таблица переходов персонала и явное правило подтверждения гостем; отмена заказа с активными строками счёта отклоняется; неоплаченный заказ с переводом заранее (`payment_timing = prepaid`) не принимается |
| Сессия стола | `activate_table_session`, `close_table_session_if_settled`, автозакрытие после оплаты, истечение пустой сессии (`expire_idle_table_sessions`, PQ-008) | Частичная уникальность активной сессии на гостя; блокировки (истечение — корзина → сессия → визит, тест на PostgreSQL) |
| Визит стола | активация (подсесть/новый/auto), автоматическое закрытие пустого рассчитанного визита, `close_table_visit` | Блокировка строки стола сериализует создание визита и присоединение; блокировка строки визита перед присоединением и закрытием |
| Корзина | сервисы корзины, оформление, смена способа заказа | Частичная уникальность активной корзины на гостя; блокировка строки корзины |
| Счёт | сервисы создания, расширения, выставления, оплаты, изменения, аннулирования; деление поровну (`bill_split.py`) | Блокировка счёта; одно активное распределение на позицию заказа; изменения с аудитом; аннулирование освобождает распределения; часть разделённого счёта оплачивается один раз (`unique_paid_split_part_per_bill`) |
| Запрос счёта | `mark_billing_request_processed`, `cancel_billing_request` | Перезагрузка под блокировкой; `processed` и `canceled` — финальные |
| Оплата | `record_payment`, `pay_bill_with_bonuses`, `confirm_transfer` | Блокировка счёта; сумма положительна и ≤ остатка; Admin не может править существующие оплаты |
| Журнал бонусов | сервисы бонусов, оплата счёта бонусами | Блокировка гостя; проверка сверки; ключ идемпотентности уникален в пределах партнёра |
| Рассылка | сервис и задача уведомлений | Блокировка кампании; строка `BroadcastDelivery` на получателя, захват skip-locked, повторно не отправляется (B4, ADR-0008) |
| Остаток позиции | `apps/menu/stock.py` (заказ, отмена, продажа на кассе, возврат, пересчёт) | Остаток — в товаре склада строки (`StockItem`); строки меню, затем товары склада блокируются последними, `no_key`; каждое изменение — `StockMovement`; отмена и возврат не возвращают больше, чем заказ взял |
| Приглашение сотрудника | `apps/employees/invites.py` | Блокировка приглашения: одноразовое, 24 часа; `StaffInvite → EmployeeProfile` |
| Смена сотрудника | `apps/employees/schedule.py` | Смены одного сотрудника не пересекаются: `EmployeeProfile` (`no_key`) → его смены; смена другому сотруднику — оба по id одним запросом; смену с отметками табеля не удалить; напоминание — один раз, захват `reminded_at` условным `UPDATE` |
| Табель | `apps/employees/timesheet.py` | Одна открытая отметка у сотрудника (`work_period_one_open`), `EmployeeProfile` (`no_key`) → отметки; автозакрытие и напоминание — условным `UPDATE`; исправление — только с причиной, `WorkPeriodEdit` хранит было и стало (у открытой отметки — только приход, «стало» без ухода) |
| Бронь стола | `apps/tables/reservations.py` | Блокировка строки стола перед проверкой пересечения (`Table → Reservation`); «Пришли» с гостем по коду — сначала его строка (`GuestProfile → Table → Reservation`); «не пришли» только после времени; напоминание захватывается `reminded_at` один раз |

Admin показывает поля жизненного цикла, производные и журнальные поля только
для чтения у заказов, корзин, счетов, распределений, оплат, сессий, балансов
гостей и бонусных транзакций; разрешённые операции — действия, вызывающие
сервисы-владельцы.

## Тесты и проверки

- 2335 тестов после регистрации бизнеса в боте платформы (PQ-045, шаг 3, ветка `self-signup`), зелёные на SQLite и на PostgreSQL 16.
  Тесты блокировок выполняются только на PostgreSQL и на SQLite
  пропускаются, среди них: параллельные воркеры рассылки
  (`tests/apps/notifications/test_delivery.py`); параллельная смена статуса заказа
  (`tests/apps/orders/test_concurrency.py`); параллельные сканы QR, два гостя
  сканируют пустой стол, оплата визита во время присоединения гостя,
  блокировка стола против проверки внешнего ключа (AA-040)
  (`tests/apps/tables/test_concurrency.py`); параллельное распределение по счёту,
  оплата бонусами, последняя оплата, аннулирование против оплаты и отмена
  против выставления счёта (`tests/apps/billing/test_concurrency.py`); два
  сотрудника вводят ТТН одной посылки
  (`tests/apps/billing/test_shipping_concurrency.py`); автоотмена против
  подтверждения перевода (`tests/apps/billing/test_unpaid_concurrency.py`); два
  возврата одной строки (`tests/apps/billing/test_refund_concurrency.py`); две
  оплаты одной части разделённого счёта (`tests/apps/billing/test_bill_split.py`); два
  новых гостя одной компании разом (`tests/apps/tables/test_visit_guests.py`);
  два заведения разом выбирают одну точку Poster
  (`tests/apps/integrations/poster/test_connection.py`); две синхронизации
  меню Poster одного заведения разом
  (`tests/apps/integrations/poster/test_menu_sync.py`); один вебхук Poster
  дважды разом и одна задача вебхука у двух воркеров
  (`tests/apps/integrations/poster/test_webhooks.py`); одна передача заказа
  в Poster у двух воркеров (`tests/apps/integrations/poster/test_orders.py`);
  два обновления статуса одного заказа из Poster разом — одна оплата
  (`tests/apps/integrations/poster/test_statuses.py`, для перевода заранее —
  `tests/apps/integrations/poster/test_prepaid.py`);
  два кассира берут одного гостя разом и два гостя платят за «Общее» разом
  (`tests/apps/billing/test_visit_settlement.py`); планы
  запросов открытых заказов и счетов используют частичные индексы (AA-045,
  `tests/apps/orders/test_open_indexes.py`); два человека расставляют один
  зал, два нажатия на один свободный стол, две брони одного стола, «Пришли»
  для гостя брони, пока он сканирует QR, и два запуска напоминаний о брони
  (`tests/apps/tables/test_floor_plan.py`,
  `tests/apps/orders/test_staff_table_orders.py`,
  `tests/apps/tables/test_reservations.py`,
  `tests/apps/tables/test_reservation_guest.py`). Тест
  миграции (`tests/apps/tables/test_visit_migration.py`) прогоняет заполнение
  визитов назад и вперёд.
- Документация сверяется с кодом в каждом полном прогоне:
  `tests/core/test_docs.py` (`infrastructure/scripts/check_docs.py`) —
  ссылки на код и документы, якоря, недокументированные модели, задачи,
  команды, модули, обработчики и переменные окружения, форма инструкций,
  число тестов.
- Записанные прогоны — в
  [`../engineering/TESTING.md`](../engineering/TESTING.md).
- CI — GitHub Actions (`.github/workflows/tests.yml`): на каждый пуш и pull
  request два параллельных задания, SQLite и PostgreSQL 16 (с Redis 7), —
  `manage.py check`, `makemigrations --check`, `check_docs.py` и весь набор;
  Python 3.12, как в `infrastructure/docker/Dockerfile`. Ruff в CI не
  запускается: 13 старых замечаний и другая версия в окружении (AA-053).
  Полные прогоны перед коммитом по-прежнему обязательны — CI их не заменяет,
  а страхует.

## Цифры кодовой базы на 2026-11-19

533 отслеживаемых Python-файла (около 85 800 строк), 133 пронумерованные
миграции, 145 тестовых модулей. Крупнейшие нетестовые модули:
`bot/handlers/staff.py` (3897 строк), `apps/billing/services.py` (1636),
`apps/notifications/services.py` (1580), `apps/orders/services.py` (1536),
`apps/billing/remote_orders.py` (1179), `bot/keyboards/staff.py` (1050),
`apps/partners/management/commands/seed_baseline_demo.py` (1006). Инвентарь
на момент аудита 2026-07-27 сохранён в
[`../audits/CODEBASE_INVENTORY.md`](../audits/CODEBASE_INVENTORY.md).
