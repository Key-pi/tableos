---
paths:
  - "apps/**/*.py"
  - "webapp/**/*.py"
  - "tests/**/*.py"
---

# Порядок блокировок (не менять без причины)

Любое новое или изменённое `select_for_update` — тест на PostgreSQL и полный
прогон на PostgreSQL (SQLite блокировки игнорирует, AA-033).

- Оплата: `Bill → Order → GuestProfile → BillingRequest → TableSession → TableVisit`.
- Активация стола: `GuestProfile → Table → свои TableSession → TableVisit`
  (стол — `select_for_update(no_key=True)`, AA-040).
- Заказ на стол с планшета — как активация:
  `GuestProfile → Table (no_key) → свои TableSession → TableVisit`
  (`apps/tables/services.py:open_staff_table_session`). Гость уже в этой
  компании — его сессия берётся под блокировкой и остаётся; ещё один гость
  без бота (`new_guest`) — новая строка под блокировкой стола. «Гостей за
  столом» — условный `UPDATE` одного столбца визита, без блокировки
  (`set_visit_guests_count`).
- Истечение пустой сессии стола (PQ-008): активные корзины гостя →
  `TableSession` → `TableVisit` (`apps/tables/services.py:_expire_idle_session`).
  Оформление заказа за столом тоже сначала блокирует корзину и после этого
  перепроверяет, что сессия ещё `active` — так оно не проскочит в закрытую.
- Продажа на кассе (PQ-054) — как удалённый заказ: названный `GuestProfile` →
  новый заказ и строки остатков → `Bill` → `Order` → `GuestProfile` (уже
  удержан) (`apps/billing/counter_sales.py`); повтор — уникальный
  `Order.request_key`.
- Изменение счёта и возврат: `Bill → BillItem → GuestProfile → Order`.
- Редактор расчёта стола (PQ-009, шаг 3, `apps/billing/visit_settlement.py`):
  открытые счета визита по id → их `BillItem` → заказы и строки заказов
  (`create_bill_from_lines`) → дальше как оплата; сумма гостя считается
  только после блокировки счетов.
- Вызов персонала «Иду»: только `GuestCall` (`take_guest_call`).
- Приглашение сотрудника: `StaffInvite → EmployeeProfile`.
- Вход в Admin по одноразовой ссылке (PQ-045): только `AdminLoginLink`
  (`apps/users/admin_login.py:redeem_admin_login_link`).
- Регистрация в боте платформы (PQ-045, `apps/partners/onboarding.py`):
  `getMe` — до транзакции; `TelegramAccount` человека (`no_key`) → новые
  строки бизнеса или `BusinessRequest` (`sign_up_business`, тест на
  PostgreSQL); решение — `BusinessRequest` → новые строки бизнеса
  (`decide_business_request`).
- Экран кухни и бара «Готово»: только `Order` (до чтения `OrderStationReady`).
- Бонусы при общем балансе сети: `GuestProfile` (точки) → `NetworkWallet`.
- Схема зала: `Hall` (`no_key=True`) → `Table` (`floor_plan.save_hall_layout`).
- Бронь: `Table (no_key) → Reservation` (`apps/tables/reservations.py`);
  перенос на другой стол — оба стола по порядку id; «Пришли» затем открывает
  визит через `open_staff_table_session`. «Пришли» для гостя по коду
  (PQ-056): `GuestProfile → Table (no_key) → Reservation` — гостя первым, как
  активация по QR. Напоминание о брони — захват `reminded_at` условным
  `UPDATE`, без блокировки.
- Подключение к Poster (PQ-058): только строка `PosterConnection` заведения
  (`apps/integrations/poster/services.py`); запросы к Poster — до транзакции.
  Настройки стола (v3.2: `set_table_accept`, `refresh_waiters`,
  `choose_waiter`) — та же строка; сотрудники читаются до транзакции; выбор
  официанта сверяется со списком под блокировкой (тест на PostgreSQL).
  Установка из каталога (8.3б, `services.py:link_installation`): токен
  проверяется до транзакции, затем `PosterInstallation` → `PosterConnection`
  заведения; удаление приложения (`webhooks.py:_app_removed`) — так же:
  установки аккаунта, затем его подключения. Заявка (8.3в,
  `request_installation`) — только `PosterInstallation`, статус
  перепроверяется под блокировкой (тест на PostgreSQL).
  Одна точка Poster — одно заведение: проверка до сохранения и частичный
  уникальный индекс `poster_connection_active_spot_unique` на гонку двух
  заведений (их строки разные, блокировка не спасает).
  Меню из Poster (`apps/integrations/poster/menu_sync.py:sync_menu`): Poster
  читается до транзакции; затем `PosterConnection` → связанные `MenuItem` по
  id → их `MenuItemVariant` по id (`no_key`, как у заказа), потом остальное
  меню; ссылки читаются после блокировки — вторая синхронизация видит первую.
  Склад Poster (`apps/integrations/poster/stock_sync.py`): Poster читается
  до транзакции; затем `PosterConnection` → связанные `MenuItem` по id → их
  `MenuItemVariant` по id (`no_key`), как меню; включение и выключение
  настройки (`set_stock_mode`) — так же; чтение ждёт синхронизацию меню
  (тест на PostgreSQL). Следующее чтение после вебхука `stock` — поле
  `stock_sync_due_at` под блокировкой подключения в вебхуке, снимается
  условным `UPDATE`.
  Залы и столы из Poster (`apps/integrations/poster/floor_sync.py:sync_floor`,
  после меню, своей транзакцией): Poster читается до неё; затем
  `PosterConnection` → залы заведения по id → его столы по id (`no_key`, как
  схема зала); ссылки — после блокировки.
  Вебхук Poster (`apps/integrations/poster/webhooks.py:process`): строка
  `PosterWebhookEvent` → подключения аккаунта по id (`of=("self",)`; при
  удалении приложения — все неотключённые, `_app_removed`);
  статус события перепроверяется под блокировкой. Повтор события — уникальный
  `dedupe_key`, без блокировки. Заказ на кассу
  (`apps/integrations/poster/orders.py`): только строка `PosterOrderPush` —
  захват (`pending`/`unknown` → `sending`) и запись итога, каждое своей
  короткой транзакцией; запрос к Poster между ними, вне транзакции. Статус из
  Poster (`apps/integrations/poster/statuses.py`): чтение Poster вне
  транзакции; оплата по чеку — как любая оплата `Bill → Order`
  (`record_register_payment`), отмена — `Bill → Order`
  (`cancel_remote_order_by_register`), удалённый чек — `Bill`, затем как
  возврат или отмена (`undo_remote_order_by_register`), «Принят» — `Order`,
  у перевода заранее «Принят» и закрытый чек — `Bill → Order`, как оплата
  (`confirm_transfer_by_register`); закрытый чек стола (v3.4,
  `billing/table_bills.py:record_table_register_payment`) — сначала `Order`,
  под ним создаётся и оплачивается свой счёт кассы (`Order → Bill`, никто
  другой новый счёт не держит; второй вебхук ждёт и видит заказ оплаченным —
  тест на PostgreSQL), счёт кассы, созданный раньше, — `Bill → Order`;
  отклонение стола — `Order`, удалённый чек стола — `Bill`, затем как
  возврат; строка
  `PosterOrderPush` — отдельной короткой транзакцией, не вместе с ними.
  Скидка гостя (v2.4, `apps/integrations/poster/loyalty.py:guest_discount`):
  Poster спрашивается вне транзакции, затем `update_or_create` только своей
  строки `PosterGuestDiscount`; две проверки разом — уникальность «заведение
  + гость» (тест на PostgreSQL).
- Остатки: последними в транзакции — строки `MenuItem`/`MenuItemVariant`
  (сначала позиции, затем варианты, каждые по id), затем их `StockItem` по
  id, всё `no_key=True` (`apps/menu/stock.py:_lock`); ингредиенты
  техкарт (склад, шаг 4) — в том же `_lock_stock`, вместе с товарами, по id
  (`reserve_for_order`: `_lock_rows`, затем `_lock_stock`; тест на
  PostgreSQL); отмена и возврат — только `StockItem` (`_lock_stock`). Ссылка на товар склада не уникальна —
  её запись не меняет ключ строки меню. Документ склада (приход, списание,
  инвентаризация, приготовление, `apps/menu/warehouse.py:post_document`):
  `StockDocument` (`no_key`) → его `StockItem` по id (у приготовления — вместе
  с составом техкарт полуфабрикатов, одним `_lock_stock`; тест на PostgreSQL);
  статус — под блокировкой документа.
  Выбор товара склада позицией (`choose_stock_item`): строка меню (`no_key`)
  → прежний и выбранный `StockItem` по id (тест на PostgreSQL).
- Меню из файла (PQ-065, `apps/menu/menu_import.py:apply_import`):
  `MenuImport` → `Partner` заведения (`no_key`, одна загрузка заведения за
  раз; тест на PostgreSQL); строки меню не блокируются — пишутся только
  изменившиеся поля значениями из файла; статус загрузки — под блокировкой.
- Смена сотрудника (PQ-066, `apps/employees/schedule.py:save_shift`):
  `EmployeeProfile` (`no_key`) → его `StaffShift` (тест на PostgreSQL);
  смена другому сотруднику — оба `EmployeeProfile` одним запросом по id
  (тест на PostgreSQL); удаление — `StaffShift`, под ней проверка отметок;
  напоминание — захват `reminded_at` условным `UPDATE`, без блокировки.
  Табель (`apps/employees/timesheet.py`): `EmployeeProfile` (`no_key`) → его
  `WorkPeriod` (тест на PostgreSQL); автозакрытие и его напоминание —
  условным `UPDATE` без блокировки. Ставки (`apps/employees/rates.py`):
  `EmployeeProfile` (`no_key`) → его `EmployeeRate` (тест на PostgreSQL).
- Строку-«родителя», которую блокируют только для очереди (её ключ не
  меняется), блокировать `no_key=True`: `FOR UPDATE` не пускает проверку
  внешних ключей других транзакций при `COMMIT` и даёт deadlock.
- На PostgreSQL `select_for_update` с nullable-join — только с `of=("self",)`.
