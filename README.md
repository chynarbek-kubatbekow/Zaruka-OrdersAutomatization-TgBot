# Zaruka — поиск заказов для швейных цехов

Добавлено ядро поиска заказов с несколькими ИИ, PostgreSQL-очередью,
фильтром свежести до 24 часов и доставкой в Telegram-группу.
Заполните [ТРЕБОВАНИЯ_К_ЗАКАЗАМ.txt](ТРЕБОВАНИЯ_К_ЗАКАЗАМ.txt).
Настройка источников, моделей и запуска — [docs/LEADS.md](docs/LEADS.md).
Поиск включён администратором. Подключены Neon, Telegram webhook и Gemini.
Облачное расписание :00 каждого часа работает через Vercel Queues; конфигурация
и ограничения источников описаны в [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

Ниже — документация существующего слоя заявок и платежей.

Python 3.12+, FastAPI, Django 5.2 LTS, Django REST Framework, SQLAlchemy 2, PostgreSQL, Alembic. Webhook на Vercel, без polling и фонового процесса в памяти. Один deployment обслуживает один bot token. Production использует Neon PostgreSQL.

Добавлен веб-слой: `/admin/` и закрытый API `/api/v1/` для сотрудников. Django читает те же заявки и платежи; инструкции, настройки и границы миграций — в [docs/DJANGO.md](docs/DJANGO.md).

## Что уже реализовано

- `/start`, `/help`, `/verify`, `/book`, `/my`, `/pay ID`, `/cancel [ID]`, поддержка.
- Постоянное состояние диалога в PostgreSQL: перезапуск функции не сбрасывает шаг записи.
- Проверка собственного Telegram contact по `contact.user_id == from.id`. Номер телефона не сохраняется. Это проверка контакта аккаунта, **не KYC и не проверка личности по документам**.
- Админка **внутри Telegram**: `/admin`, `/approve ID`, `/reject ID`, `/confirm ID`, `/reply USER_ID текст`. Администраторы определяются только серверным `ADMIN_IDS`; сначала каждый администратор должен открыть бота и нажать Start.
- Счета Telegram Stars (`XTR`) для примерной цифровой услуги, целочисленные суммы, проверка владельца/валюты/суммы. `pre_checkout_query` возвращается прямо через HTTP-ответ Telegram; он не означает получение денег.
- Только `successful_payment` из webhook с правильным секретом переводит заявку в `paid`. Затем администратор может подтвердить её через `/confirm`.
- Inbox дедупликация `update_id`, уникальные платёжные charge ID и booking ID, транзакции, блокировки строк, audit изменений.
- Transactional outbox: изменения и исходящие сообщения записываются одной транзакцией. Таймауты HTTP, ограниченные повторы, lease для параллельных обработчиков, отдельный защищённый обработчик доставки.
- Ограничение обычных действий: 1/сек на пользователя, до 3 незавершённых заявок; платежные события не отбрасываются этим ограничением.
- `/api/health` проверяет запуск приложения; `/api/ready` проверяет доступ к БД и наличие таблиц inbox, outbox и очереди поиска.

## Быстрый запуск (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --only-binary=:all: -r requirements.txt
Copy-Item .env.example .env
# .env — ваш локальный образец конфигурации, файл игнорируется Git.
# Приложение читает переменные окружения процесса, .env автоматически не загружается.
```

Задайте значения из образца переменными окружения процесса (синтаксис PowerShell: `$env:ИМЯ = 'значение'`). Это не требует дополнительного dotenv:

```powershell
# Перед командами установите DATABASE_URL, TELEGRAM_BOT_TOKEN,
# TELEGRAM_WEBHOOK_SECRET, JOBS_SECRET, ADMIN_IDS в окружении процесса.
python -m alembic upgrade head
python manage.py migrate --noinput
python manage.py createsuperuser
python manage.py collectstatic --noinput
python -m uvicorn app:app
python -m unittest discover -v
```

Генерация каждого секрета: `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Используйте разные значения для webhook и jobs. Не отправляйте токены и URL базы в переписку.

## Vercel

1. Подключите репозиторий. Корень проекта — эта папка, Python 3.12. `app.py` экспортирует ASGI `app`; Vercel распознаёт FastAPI. Статическая сборка не нужна.
2. Подключите внешний PostgreSQL с pooled URL, SSL и подходящими правами runtime-пользователя. Подставьте `DATABASE_URL`; SQLite и локальные файлы в production не используются. Для миграций можно использовать отдельного пользователя с DDL-правами.
3. В Production environment задайте все переменные из `.env.example`. Дополнительно задайте **`CRON_SECRET` равным `JOBS_SECRET`**: Vercel отправляет его в Authorization cron-запроса.
4. Один раз из доверенного окружения с доступом к БД запустите `python -m alembic upgrade head`, затем `python manage.py migrate --noinput` и `python manage.py createsuperuser`. Не запускайте миграции внутри webhook или конкурентных cold starts. Для Django задайте отдельный секрет и домены из `.env.example`; build собирает admin static через collectstatic.
5. Выполните deployment. Проверьте `/api/health` и `/api/ready`.
6. В окружении оператора задайте `PUBLIC_BASE_URL` production-доменом. Запустите `python -m scripts.webhook set`, затем `python -m scripts.webhook status`. Скрипт сохраняет накопленные обновления и не печатает токен.
7. Production webhook должен быть доступен Telegram без Vercel login/protection. Preview deployments не регистрируйте на production-бота; для них нужен отдельный token, секрет и БД.

`vercel.json` содержит ежедневный восстановительный tick. Получасовые запуски и продолжение обработки обеспечивают отложенные Vercel Queues. Вариант частого cron для Pro сохранён отдельно в `config/vercel.pro.json`. Outbox также обрабатывается при webhook; нужны достаточные квоты провайдеров и хостинга.

## Сценарий записи

```text
/verify → собственный contact → /book → описание
  → pending_review
  → администратор /approve ID → awaiting_payment
  → пользователь /pay ID → счёт XTR
  → pre_checkout_query: сверка владельца и цены
  → successful_payment → paid
  → администратор /confirm ID → confirmed
```

Отклонение доступно из `pending_review`; пользовательская отмена — только до одобрения. После одобрения отмена идёт через поддержку, чтобы не возникла гонка с уже открытым checkout. Несовпадение платежа, повторная другая charge или оплата в неподходящем статусе создаёт audit `payment_reconciliation_required` и сообщение админам; автоматическое зачисление/возврат не выполняется.

Данные проблемной оплаты (charge ID, плательщик, invoice payload, сумма и валюта) сохраняются в `payment_issues` для сверки оператором. `/admin` показывает число таких записей и `failed` доставок. Нужны отдельные правила разрешения инцидентов и возвратов под ваш продукт.

## Где продолжать backend

| Путь | Ответственность |
| --- | --- |
| `app.py` | точка входа Vercel |
| `orders_sender/api.py` | HTTP, проверка секрета, лимит body, readiness, jobs |
| `orders_sender/schemas.py` | входные Telegram-схемы |
| `orders_sender/services.py` | команды, переходы состояний, права, правила записи и оплаты |
| `orders_sender/models.py` | пользователи, заявки, платежи, inbox/outbox, audit |
| `orders_sender/telegram.py` | ограниченные внешние HTTP-вызовы |
| `orders_sender/outbox.py` | гарантированное сохранение и повторная доставка команд |
| `migrations/` | версионированная схема БД |
| `tests/` | HTTP, бизнес-правила, отрицательные и конкурентные проверки |

Добавляя команду, определите входную схему и правило прав в сервисе, изменяйте состояние в текущей транзакции, отправляйте ответ через `emit`/`say`. Для новой таблицы добавляйте отдельную миграцию: `python -m alembic revision --autogenerate -m description`, затем проверяйте её вручную. Applied migrations не переписывайте.

Для сложного бота выносите сценарии из сервиса в отдельные доменные модули по мере появления требований. Интеграции CRM/эквайринга держите отдельными адаптерами; длительные операции выполняйте устойчивым worker/queue с идемпотентными заданиями. Не запускайте бесконечный polling, `asyncio.create_task` или потоки после HTTP-ответа Vercel.

## Проверки и пределы каркаса

`python -m unittest discover -v` запускает локальные тесты бота и ядра поиска на SQLite с fake Telegram/ИИ, без реальных платежей. Дополнительные PostgreSQL-тесты проверяют конкурентные транзакции, общую очередь и порядок доставки, если задан `TEST_DATABASE_URL` (`postgresql+psycopg://...`). Они создают и удаляют только уникальную тестовую schema; нужен отдельный тестовый пользователь с правом CREATE SCHEMA. Без переменной эти тесты явно skipped. Для изолированной локальной проверки PostgreSQL на Windows доступен `python -m scripts.check_leads_postgres`. GitHub Actions также настроен на отдельный PostgreSQL; удалённый CI в этой сессии не запускался.

Не проверены без внешних доступов: настоящий Telegram webhook, списание/возврат Stars, PostgreSQL deployment, конкурентные проверки на PostgreSQL и deployment Vercel. `requirements.txt` использует `requirements.lock` с точными версиями зависимостей; проверена установка в изолированное `.venv`. Хеши пакетов пока не зафиксированы. Django/DRF проверяются отдельно командами из [docs/DJANGO.md](docs/DJANGO.md).

Outbox даёт **at-least-once** доставку: авария после отправки и до фиксации результата может дать повторное сообщение или счёт. Повторный счёт не повторяет запись платежа; повторные деньги требуют сверки оператором. Исходящие payload очищаются после успешной доставки, но pending/failed сохраняют данные для восстановления. Нужны политика хранения, мониторинг `failed`/просроченных `sending`, резервные копии и ручная сверка платежей. После 5 попыток записи становятся `failed`; повторный запуск после выяснения причины — отдельное действие оператора.

Веб-админка Django и операторский REST API добавлены как основа для чтения. Здесь нет календарных слотов/защиты от двойной записи на время, KYC, универсального RBAC, автоматических refunds, подписок, CRM или конкретного провайдера оплаты физических товаров. Их добавляют под требования проекта. Пример `SERVICE_TITLE`/цены задайте до реальных продаж, опишите пользователю условия и порядок возврата. `/paysupport` реализован для обращений по оплате.

Официальные контракты: [FastAPI на Vercel](https://vercel.com/docs/frameworks/backend/fastapi), [Telegram webhook](https://core.telegram.org/bots/api#setwebhook), [оплата цифровых услуг Stars](https://core.telegram.org/bots/payments-stars).
