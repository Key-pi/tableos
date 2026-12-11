# Botera Shop — фоновые задачи и внешняя доставка

**Статус:** текущие регистрации и целевой договор надёжности.

## Зарегистрированные задачи

Autodiscovery Celery регистрирует такие собственные задачи:

| Задача | Источник | Очередь | Запуск | Повтор | Идемпотентность сейчас |
|---|---|---|---|---|---|
| `notifications.deliver_staff_notification` | `apps/notifications/tasks.py` | `default` | `on_commit` после создания строки `StaffNotification` | `autoretry_for=Exception`, нарастающая пауза, максимум 5; `acks_late`, `reject_on_worker_lost` | уже `sent` пропускается; текст уже на языке сотрудника (строка создаётся на сотрудника, PQ-040); заново проверяются активность сотрудника/пользователя и согласие на уведомления; временные ошибки Telegram выбрасывают `RetryableDeliveryError` (хотя бы один раз, PQ-015) |
| `notifications.send_guest_order_status_update` | `apps/notifications/tasks.py` | `default` | `on_commit` после смены статуса заказа, если гость разрешил уведомления | так же | заново проверяется настройка; текст собирается на языке гостя (`speaking_to_guest`, PQ-040); повтор только при временной ошибке, после успешной отправки ничего не выбрасывается |
| `notifications.announce_guest_call_taken` | `apps/notifications/tasks.py` | `default` | `on_commit` после того, как сотрудник принял вызов («🏃 Иду», `take_guest_call`) | так же, как у уведомлений | гостю «… идёт к вам» — один раз: после успешной отправки ставится `GuestCall.guest_told_at`, повтор её пропускает (падение между отправкой и записью может повторить сообщение — хотя бы один раз, ADR-0008); сообщения остальных сотрудников правятся по `telegram_message_id`, ошибка правки (старое или удалённое сообщение) пропускается |
| `notifications.send_guest_refund_notice` | `apps/notifications/tasks.py` | `default` | `on_commit` после возврата (`refund_bill_lines`, PQ-037) | так же, как у уведомлений | сообщение гостю счёта о сумме, способе и бонусах на его языке; повтор только при временной ошибке (хотя бы один раз, ADR-0008); гостю без Telegram (анонимный гость визита) не отправляется |
| `notifications.send_reservation_notice` | `apps/notifications/tasks.py` | `default` | `on_commit` после брони, её переноса и захвата напоминания (`apps/tables/reservations.py`: `create_reservation`, `update_reservation`, `remind_due_reservations`, PQ-056) | так же, как у уведомлений | гостю брони с кодом клиента — «Бронь подтверждена» / «Бронь изменена» / «Напоминаем о брони»: заведение, стол, день и время, гостей, на его языке (`apps/notifications/services.py:send_reservation_notice_now`); только пока бронь «Ждём» и у гостя есть Telegram; повтор только при временной ошибке (хотя бы один раз, ADR-0008) |
| `notifications.send_new_business_notice` | `apps/notifications/tasks.py` | `default` | `on_commit` после создания бизнеса (`apps/partners/onboarding.py:create_business`, команда `create_business`, PQ-045) | так же, как у уведомлений | владельцу платформы через бот платформы (`PLATFORM_BOT_TOKEN`, `PLATFORM_OWNER_TELEGRAM_ID`; пусто — ничего) «Новый бизнес»: название, бот, владелец и его Telegram ID, ссылка в Admin, на языке платформы (`apps/notifications/services.py:send_new_business_notice_now`); повтор только при временной ошибке (хотя бы один раз, ADR-0008) |
| `notifications.send_broadcast_campaign` | `apps/notifications/tasks.py` | `broadcasts` | `on_commit` из `send_broadcast_campaign`; ставит себя на каждую пачку | так же | строки `BroadcastDelivery`: захват `pending → sending` (skip-locked), отправка вне транзакций, запись каждого результата; `sending` повторно не захватывается (не больше одного раза, PQ-014); рассылка «Всем гостям сети» — одна строка на человека по всей сети, через бота сети (PQ-047, NETWORKS.md) |
| `notifications.process_scheduled_broadcast_campaigns` | `apps/notifications/tasks.py` | `default` | beat, каждую минуту | нет | `send_broadcast_campaign` блокирует строку кампании и пропускает поставленные, отправляемые и отправленные |
| `notifications.recover_stalled_broadcast_campaigns` | `apps/notifications/tasks.py` | `default` | beat, каждые 5 минут | нет | просроченные захваты (30 мин) → `unknown`; кампании в `sending` с ожидающими строками и без свежего захвата ставятся заново; законченные — завершаются |
| `billing.cancel_expired_transfer_orders` | `apps/billing/tasks.py` | `default` | beat, каждые 5 минут | нет (повтор безопасен) | удалённые заказы с переводом заранее, оплату которых никто не подтвердил за `PartnerBotSettings.transfer_wait_minutes`, отменяются (`remote_orders.py:expire_unconfirmed_transfer`: блокировки `Bill → Order`, перепроверка, счёт аннулируется с `payment_not_received`, бонусы возвращаются); приостановленные партнёры не трогаются (PQ-036); заказ, который ведёт касса Poster, — тоже: перевод подтверждает кассир (v2, PQ-061) |
| `tables.expire_idle_table_sessions` | `apps/tables/tasks.py` | `default` | beat, каждые 5 минут | нет (повтор безопасен) | активные сессии стола без заказов (отменённые не в счёт) и без открытого запроса счёта, где дольше `PartnerBotSettings.table_session_idle_minutes` ничего не происходило, становятся `timed_out`; визит закрывается, если в нём никто не сидит (`apps/tables/services.py:expire_idle_table_sessions`: блокировки «корзины гостя → сессия → визит», перепроверка под блокировкой) (PQ-008) |
| `tables.remind_reservations` | `apps/tables/tasks.py` | `default` | beat, каждые 5 минут | нет (повтор безопасен) | брони «Ждём» с гостем, у которого есть Telegram, чьё время наступит в пределах `PartnerBotSettings.reservation_reminder_minutes` (0 — не напоминать; модуль «Бронь» включён): каждая захватывается `UPDATE … reminded_at WHERE reminded_at IS NULL` и только тогда ставит в очередь `notifications.send_reservation_notice` — два запуска не напомнят дважды; перенос времени или стола обнуляет `reminded_at` (`apps/tables/reservations.py:remind_due_reservations`, PQ-056) |
| `employees.remind_shifts` | `apps/employees/tasks.py` | `default` | beat, каждые 5 минут | нет (повтор безопасен) | смены заведений с модулем «Графики сотрудников», которые начнутся в ближайшие двое суток: с 18:00 накануне по времени заведения до начала смены каждая захватывается `UPDATE … reminded_at WHERE reminded_at IS NULL` и только тогда ставит в очередь сообщение «Смена» сотруднику (`StaffNotification`, категория «График»); новое время начала обнуляет `reminded_at` (`apps/employees/schedule.py:remind_due_shifts`, PQ-066) |
| `employees.close_forgotten_periods` | `apps/employees/tasks.py` | `default` | beat, каждые 5 минут | нет (повтор безопасен) | открытые отметки табеля заведений с модулем «Графики сотрудников»: через час после конца смены по графику (без смены — через 12 часов) сотруднику напоминание «Закончить смену», через 4 часа (без смены — через 16) отметка закрывается концом смены (без смены — на 12-м часу) с `auto_closed`; каждое — один раз, условным `UPDATE` (`ended_at IS NULL`, `end_reminded_at IS NULL`) (`apps/employees/timesheet.py:close_forgotten_periods`, PQ-066, шаг 2) |
| `analytics.refresh_daily_partner_metrics` | `apps/analytics/tasks.py` | `default` | beat, каждые 15 минут | нет | `update_or_create` на партнёра и день; текущий день и один раз предыдущий — после полуночи по времени заведения |
| `analytics.record_system_snapshot` | `apps/analytics/tasks.py` | `default` | beat, каждую минуту | нет (снимок на минуту, повтор заменяет его) | страница «Нагрузка» платформы (PQ-051): `system_load.py:take_snapshot` читает `/proc` (вся машина), PostgreSQL (`pg_stat_activity`, размер базы), длину очередей `default` и `broadcasts` в Redis и счётчики запросов и обновлений бота за прошлую минуту (`core/load_counter.py`), удаляет снимки старше 8 дней; если задача не выполняется, страница сама предупреждает, что фоновые задачи стоят |
| `partners.forget_old_message_points` | `apps/partners/tasks.py` | `default` | beat, раз в сутки | нет (повтор безопасен) | удаляет отметки «сообщение бота сети → точка» старше 90 дней (`BotMessagePoint`, PQ-047); кнопка такого сообщения потом действует для выбранной гостем точки |
| `poster.push_order` | `apps/integrations/poster/tasks.py` | `default` | `on_commit` после `PosterOrderPush` (`apps/integrations/poster/orders.py:queue_order` — слушатель сигнала `apps/billing/signals.py:remote_order_placed`, PQ-058, шаг 5); повтор после неясной ошибки — `countdown` 1, 2, 5, 10 минут | свой: до 5 попыток, затем `failed` и сообщение персоналу | строка захватывается под блокировкой (`pending`/`unknown` → `sending`), вторая задача той же строки ничего не делает; перед повтором после неясной ошибки — поиск своего онлайн-заказа по метке `Botera #<код>` среди вебхуков `incoming_order` журнала, найденный не отправляется второй раз; запросы к Poster — вне транзакции |
| `poster.sync_order_state` | `apps/integrations/poster/tasks.py` | `default` | `on_commit` из `poster.process_webhook` для вебхука онлайн-заказа или чека заказа Botera (PQ-058, шаг 6); Poster не ответил — повтор через 1, 2, 5 минут (`countdown`) | свой, до 3 раз | читает онлайн-заказ и чек вне транзакции; принят → «Принят», отклонён → отмена и аннулирование счёта, закрытый чек с оплатой → оплата остатка счёта Botera и «Завершён» (PQ-059), без оплаты — пометка и одно сообщение персоналу, удалён — возврат «На кассе» или отмена (PQ-061); перевод заранее (v2): принят → перевод подтверждён и «Принят», закрытый чек → «Завершён», отклонён или удалён — «верните перевод» персоналу (`apps/integrations/poster/statuses.py:sync_order_state`); каждое действие перепроверяется под своими блокировками, повтор и парные вебхуки ничего не делают дважды |
| `poster.recheck_open_orders` | `apps/integrations/poster/tasks.py` | `default` | beat, каждые 5 минут | нет (повтор безопасен) | потерянный вебхук (PQ-061): ставит `poster.sync_order_state` на заказы, открытые в Botera, о которых Poster молчит 10 минут, в течение 2 дней после отправки, не больше 200 за раз; не трогает законченные кассой (чек удалён или отклонён, онлайн-заказ отклонён), без Poster и приостановленные (`apps/integrations/poster/statuses.py:recheck_open_orders`) |
| `poster.recover_order_pushes` | `apps/integrations/poster/tasks.py` | `default` | beat, каждые 5 минут | нет (повтор безопасен) | `pending` дольше 2 минут и `unknown` дольше 15 минут — снова в очередь; `sending` дольше 10 минут — `unknown` (сначала поиск, потом отправка) и в очередь (`apps/integrations/poster/orders.py:recover_pushes`) |
| `poster.sync_all_menus` | `apps/integrations/poster/tasks.py` | `default` | beat, раз в сутки в 04:17 по Киеву (`crontab`) | нет (повтор безопасен) | ставит `poster.sync_menu` на каждое работающее подключение к Poster (PQ-058, шаг 3), кроме приостановленных заведений |
| `poster.process_webhook` | `apps/integrations/poster/tasks.py` | `default` | `on_commit` после записи подписанного вебхука Poster (`apps/integrations/poster/webhooks.py:receive`, PQ-058, шаг 4) | нет | строка `PosterWebhookEvent` под блокировкой, уже обработанная пропускается (повтор задачи безопасен); подключения — по подписанному логину; изменение меню помечает подключения (`menu_changed_at`) и ставит `poster.sync_menu_after_changes` через 60 секунд после коммита; изменение склада (`stock`) у заведения со «Скрывать то, чего нет на складе Poster» — `poster.sync_stock_due` через 60 секунд, если чтение ещё не ждёт (`stock_sync_due_at`); заказы и чеки — шаги 5–6 |
| `poster.sync_menu_after_changes` | `apps/integrations/poster/tasks.py` | `default` | из `poster.process_webhook`, `countdown` 60 секунд | нет | обновляет меню (`poster.sync_menu`), только если после этого изменения в Poster не было нового (`webhooks.menu_quiet`): после серии правок — одна синхронизация |
| `poster.sync_stock` | `apps/integrations/poster/tasks.py` | `default` | `on_commit` после «Скрывать то, чего нет на складе Poster» (`apps/integrations/poster/stock_sync.py:set_stock_mode`, владелец 2026-12-10) | нет (повтор безопасен) | читает склад точки Poster вне транзакции и скрывает товары и размеры без остатка, возвращает снова появившиеся (`stock_sync.py:sync_stock`); выключенная настройка — ничего; ошибка Poster — в «Последней ошибке» подключения |
| `poster.sync_stock_due` | `apps/integrations/poster/tasks.py` | `default` | из `poster.process_webhook` на вебхук `stock`, `countdown` 60 секунд | нет | одно чтение склада (`poster.sync_stock`) на все изменения за минуту; затем снимает `PosterConnection.stock_sync_due_at` (`webhooks.stock_read`) — следующее изменение ставит новое чтение: не чаще раза в минуту, даже когда склад меняет каждая продажа |
| `poster.sync_menu` | `apps/integrations/poster/tasks.py` | `default` | из `poster.sync_all_menus`; кнопка «Обновить меню» и подключение обновляют меню сразу, без задачи | нет: ошибку Poster записывает в `PosterConnection.last_error`, следующая ночь пробует снова | меню заведения из Poster (`apps/integrations/poster/menu_sync.py:sync_menu`): запросы к Poster — до транзакции, запись — под блокировкой строки `PosterConnection`, две синхронизации одного заведения идут друг за другом; то же меню второй раз ничего не меняет; удалённое в Poster скрывается, а не удаляется |

`_send_telegram_messages` относит каждый результат к одному из видов:
отправлено; точная ошибка (`Forbidden` к тому же помечает аккаунт
заблокировавшим бота, `BadRequest`); неоднозначная ошибка (сеть, ошибка
сервера, непредвиденное исключение), когда Telegram мог доставить
сообщение. Рабочие уведомления повторяют неоднозначные ошибки; рассылки
записывают их как `unknown` и не отправляют снова (ADR-0008).

Старая шпаргалка не упоминала обработку запланированных кампаний; этот
список сверен с кодом.

## Текущее поведение (с B4)

Бизнес-данные коммитятся до постановки фоновой работы
(`transaction.on_commit`), и ни один вызов Telegram не выполняется внутри
транзакции базы. Рассылка при старте записывает аудиторию строками
`BroadcastDelivery`; счётчики кампании (`delivered_count`, `failed_count`,
`unknown_count`) считаются по этим строкам. Повторный запуск кампании
доходит только до тех, кому ещё не пытались отправить. Задачи, поставленные
старым отправителем с курсором (до B4), продолжают с курсора; кампания до
B4 на середине без курсора помечается как неудачная, а не отправляется
повторно.

Нужные процессы, все объявлены в `docker-compose.yml`: `web`, `worker`
(очередь `default`), `broadcasts` (очередь `broadcasts`, один процесс — с
2026-10-26, AA-044), ровно один `beat`, ровно один сервис `bot`
(`manage.py runbot --wait --processes N`), PostgreSQL и Redis; перед ними разово
выполняется `init` (миграции и демо-данные). Без beat не работают
запланированные рассылки, восстановление зависших рассылок, автоотмена
неподтверждённых переводов, закрытие пустых сессий стола, напоминания о
брони, метрики дня, снимок нагрузки (страница «Нагрузка» сама предупреждает,
что фоновые задачи стоят) и чистка отметок сообщений бота сети.

## Целевой договор задачи

| Шаг | Требование |
|---|---|
| Сохранить намерение | Сервис-источник сохраняет и коммитит долговечную работу или ссылку на неё с версией. |
| Поставить | `on_commit` ставит задачу только когда долговечное состояние уже есть. |
| Захватить | Задача захватывает единицу работы (кампания/получатель) с арендой или ключом идемпотентности в короткой транзакции. |
| Доставить | Ввод-вывод Telegram и сети — вне этой транзакции. |
| Записать | Короткая следующая транзакция записывает попытку, результат, ошибку и счётчики. |
| Повторить | Повтор основан на наблюдаемой ошибке и не создаёт заново уже выполненную доставку получателю. |
| Восстановить | Падения, повторы и параллельные воркеры сходятся согласно утверждённой гарантии доставки. |

B4 реализует этот договор только записью доставки на получателя; общей
шины событий или продукта outbox не вводилось (ADR-0008).

## Эксплуатационные проверки

- Проверять имена всех задач после любого переноса модуля: autodiscovery
  Celery — динамический потребитель.
- Проверять настройки брокера и хранилища результатов и маршрутизацию
  очередей воркеров в реальном окружении.
- Зафиксировать, кто отвечает за планировщик и как часто он запускает
  рассылки.
- Оповещать о повторяющихся ошибках, растущем `unknown_count` и кампаниях,
  которые долго остаются в `sending` (восстановление должно завершить или
  продолжить их за минуты).
- Никогда не вызывать Telegram, паузу перед повтором или длинный цикл
  рассылки внутри транзакции базы.

## Матрица тестов

Покрыто `tests/apps/notifications/test_delivery.py` (B4); пункт 2 выполняется
только на PostgreSQL.

1. постановка только после коммита;
2. один получатель/кампания захватывается двумя воркерами;
3. повтор задачи после временной ошибки провайдера;
4. падение после отправки провайдеру, но до записи результата;
5. получатель, отключённый или отписавшийся к моменту доставки;
6. запланированная кампания обнаруживается один раз на расписание;
7. сохранение состояния заказа не откатывается из-за ошибки доставки
   уведомления.
