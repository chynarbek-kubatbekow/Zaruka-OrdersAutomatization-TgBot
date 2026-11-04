# Django + Django REST Framework

Django 5.2 LTS и DRF подключены к общему ASGI-приложению. Запускайте **`uvicorn app:app`**, чтобы работали и бот, и веб-часть. `manage.py runserver` запускает только Django и не обслуживает FastAPI webhook.

## Границы ответственности

```text
Vercel → app.py (FastAPI)
  /api/telegram/webhook → BotService → SQLAlchemy → PostgreSQL
  /api/health, /api/ready, /api/jobs/outbox → существующие handlers
  /admin/, /api/v1/ → Django ASGI → Django ORM → тот же PostgreSQL
  /static/ → ASGI StaticFiles → собранные admin assets
```

`backoffice/models.py` содержит unmanaged-проекции таблиц бота: Django их читает, но не создаёт и не меняет их схему. **Alembic владеет таблицами домена**, Django migrations — auth, sessions, admin и будущими Django-приложениями. Это позволяет добавить веб-слой без двух конкурирующих наборов миграций. Django `backoffice.0001_initial` хранит состояние моделей/permissions, не создаёт таблицы бота; `--fake-initial` не нужен.

Текущая админка и API для домена доступны для чтения. Рабочие команды, смена статусов и подтверждение оплаты остаются в `orders_sender/services.py`. Для будущих POST/actions вызывайте общий сервис с проверенной ролью, транзакцией и audit; не включайте `ModelViewSet` с произвольным изменением `status`, `amount` или `verified`.

## Конфигурация

Дополнительно к окружению бота задайте:

| Переменная | Назначение |
| --- | --- |
| `DJANGO_SECRET_KEY` | отдельный случайный секрет, не менее 50 символов |
| `DJANGO_ALLOWED_HOSTS` | точные домены через запятую, без схемы, без `*` |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | доверенные HTTPS origins через запятую |
| `DJANGO_DEBUG` | `false` на Vercel; `true` только при локальной разработке по HTTP |

Создать секрет: `python -c "import secrets; print(secrets.token_urlsafe(64))"`. Подставляйте значения через окружение/Vercel dashboard. `.env` не загружается автоматически.

На локальном HTTP установите `DJANGO_DEBUG=true`, `DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1`, `DJANGO_CSRF_TRUSTED_ORIGINS=http://localhost:8000,http://127.0.0.1:8000`. Настройки для тестов `django_project.test_settings` используют тестовый секрет и SQLite; **не выбирайте их на deployment**.

## Первый запуск

После установки `requirements.txt` и заполнения окружения:

```powershell
python -m alembic upgrade head
python manage.py migrate --noinput
python manage.py createsuperuser
python manage.py collectstatic --noinput
python -m uvicorn app:app
```

В `requirements.lock` зафиксированы и транзитивные версии; `requirements.txt` подключает файл как constraints. Обновляя прямую зависимость, пересоберите согласованный набор и прогоните оба набора тестов. Изолированное окружение `.venv` уже создано для локальных проверок; его файлы игнорируются Git.

1. Откройте `/admin/`, войдите созданной учётной записью.
2. Создайте группу операторов с нужными правами **view** приложения «Telegram-бот».
3. Операторам задайте `is_staff`, добавьте их в эту группу. API требует и staff-статус, и `view_<model>` на запрошенный ресурс. Обычные Django-пользователи не получают доступ к данным бота.

Django-учётные записи и Telegram `ADMIN_IDS` независимы. Вход под веб-администратором не делает пользователя Telegram-админом и не подтверждает владение Telegram ID. Для пользовательского API позже нужна отдельная проверяемая привязка аккаунтов, ограничение queryset владельцем и соответствующие отрицательные тесты.

## REST API v1

| Endpoint | Данные |
| --- | --- |
| `/api/v1/users/` | Telegram-пользователи |
| `/api/v1/bookings/` | заявки; фильтр `?status=pending_review` |
| `/api/v1/payments/` | подтверждённые платежи |
| `/api/v1/payment-issues/` | оплаты, требующие ручной сверки |
| `/api/v1/audit/` | аудит |
| `/api/v1/outbox/` | статус исходящих сообщений, без raw payload |

Для каждого ресурса доступно получение по ID: `/api/v1/bookings/<id>/`. Ответ списка: `count`, `next`, `previous`, `results`; размер страницы — 25. POST/PATCH/PUT/DELETE доменных ресурсов запрещены. Авторизация — Django session после входа через `/admin/login/`; для будущих изменяющих запросов нужен CSRF. Basic auth и произвольная передача Telegram ID не включены. Персональные ответы имеют `Cache-Control: no-store, private`.

## Vercel

Точка входа остаётся `app.py`; `pyproject.toml` явно выбирает `app:app` через `tool.vercel.entrypoint`. `vercel.json` добавляет build-команду `python manage.py collectstatic --noinput`; ASGI StaticFiles обслуживает собранные `/static/` внутри общей функции (Vercel также может вынести эти assets на CDN). WhiteNoise настраивает compressed manifest storage и остаётся fallback для отдельного запуска Django/WSGI. В настройках проекта сохраните распознавание FastAPI/общего `app.py`, не переключайте entrypoint на чистый Django. Перед runtime выполните оба набора миграций из доверенного окружения; build выполняет только collectstatic, не меняет БД.

При ASGI `CONN_MAX_AGE=0`; используйте внешний PostgreSQL pooled URL с SSL. Django получает тот же `DATABASE_URL`, преобразуя `postgresql+psycopg://` в поддерживаемую схему. Proxy-заголовок HTTPS доверен в контексте Vercel. На другом хостинге проверьте, что прокси перезаписывает его. Дополнительно ограничьте частоту входа в веб-админку на вашем reverse proxy/WAF. Файловые загрузки и media-хранилище в этом каркасе не настроены.

## Проверки

```powershell
python -m unittest discover -v
python manage.py check --settings=django_project.test_settings
python manage.py makemigrations --check --dry-run --settings=django_project.test_settings
python manage.py collectstatic --noinput --settings=django_project.test_settings
python manage.py test backoffice.django_tests --settings=django_project.test_settings -v 2
python -m pip check
```

Новые тесты применяют реальную Alembic-миграцию к временной SQLite БД с Django auth, создают заявку через SQLAlchemy и читают её через Django ORM/DRF. Проверяются роли, права на модели, CSRF, запрет изменения оплаты, отсутствие raw outbox payload, пагинация, админка, CSS и общие ASGI routes. PostgreSQL и реальный Vercel требуют отдельной проверки с подключённой инфраструктурой.

Официальные документы: [Django ASGI](https://docs.djangoproject.com/en/5.2/howto/deployment/asgi/), [DRF permissions](https://www.django-rest-framework.org/api-guide/permissions/).
