"""Private, administrator-only read access to order queues. No publishing actions."""
import re
import os
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from leads.contracts import plain, utc
from leads.models import Candidate, Job, SearchRun, SchedulerState
from leads.links import button, menu

COMMANDS = {'/commands', '/lead_help', '/manual', '/leads', '/lead', '/original', '/prospects', '/tenders', '/failed', '/search_status'}
QUEUES = {
    'manual': ('manual', 'possible_duplicate', 'update', 'undated'),
    'prospect': ('prospect',), 'tender': ('tender',), 'failed': ('failed',),
    'pending': ('pending', 'awaiting_review'), 'rejected': ('rejected',),
    'queued': ('queued',), 'all': (),
}
LABELS = {'manual':'Ручная проверка', 'undated':'Ручная проверка — дата не указана / не подтверждена', 'possible_duplicate':'Возможный дубль', 'update':'Изменённое объявление',
    'prospect':'Потенциальный покупатель', 'tender':'Тендер', 'failed':'Сбой обработки',
    'pending':'Ожидает разбора', 'awaiting_review':'Ожидает второй проверки',
    'rejected':'Отклонено', 'queued':'В очереди отправки', 'expired':'Просрочено'}
HELP = ('ZARUKA SEARCH — команды\n\n'
    '/commands — эта справка одним сообщением.\n'
    '/manual — заявки на ручной проверке: недостающие сведения, неизвестная дата, возможные дубли и обновления. '
    'Нажмите кнопку заявки — подробная карточка откроется в личке.\n'
    '/search_status — последний запуск, состояние задач и следующий поиск.\n'
    '/failed — заявки со сбоем обработки; это не означает отсутствие заказов.\n'
    '/prospects — потенциальные покупатели без подтверждённой активной заявки.\n'
    '/tenders — тендеры и закупки для отдельной проверки.\n'
    '/leads СТАТУС [страница] — выбор очереди: manual, pending, failed, rejected, queued, prospect, tender, all. '
    'Пример: /leads pending 1.\n'
    '/lead ID [страница] — подробная карточка вручную; проще открыть её кнопкой из списка.\n'
    '/original ID [страница] — полный исходный текст; есть и кнопка в карточке.\n'
    '/lead_help — эта же справка для оператора.\n\n'
    'Просмотр заявок доступен администраторам в личке и группе операторов. '
    'В группе при необходимости добавьте @zarukarobot: /commands@zarukarobot. '
    'Для следующей страницы списка, например: /manual 2. Просмотр не публикует и не одобряет заявку.\n\n'
    'Поиск запускается каждый час в :00 по Бишкеку (UTC+6). Итоговый отчёт приходит после завершения обработки; '
    'проверенные карточки отправляются по мере готовности. Дата неизвестна — ручная проверка; контакт необязателен.')


def group_command(text):
    command, _, argument = (text or '').strip().partition(' ')
    name, separator, mention = command.lower().partition('@')
    if separator and mention != os.getenv('TELEGRAM_BOT_USERNAME', 'zarukarobot').lstrip('@').lower():
        return None
    if name in {'/help', '/start'}:
        name = '/lead_help'
    return (name, argument.strip()) if name in COMMANDS else None


def page_number(value):
    if not re.fullmatch(r'[1-9][0-9]{0,2}', value) or int(value) > 100:
        raise ValueError('Страница должна быть от 1 до 100.')
    return int(value)


def chunks(text, size=3200):
    result = []
    while text:
        part = text.encode('utf-16-le', errors='replace')[:size*2].decode('utf-16-le', errors='ignore')
        result.append(part)
        text = text[len(part):]
    return result or ['Нет данных.']


def handle(service, actor, command, argument, reply_chat=None):
    if command not in COMMANDS:
        return False
    recipient = actor if reply_chat is None else reply_chat
    if command == '/commands':
        service.say(recipient,HELP,reply_markup={'inline_keyboard':menu()},link_preview_options={'is_disabled':True})
        return True
    if actor not in service.config.admin_ids:
        service.say(recipient, 'Недостаточно прав.')
        return True
    if command == '/lead_help' and reply_chat is None:
        service.say(recipient, HELP, reply_markup={'inline_keyboard':menu()})
        return True
    from leads.config import load, destination
    try:
        config, _ = load()
        target = destination(config)
    except (ValueError, OSError):
        service.say(recipient, 'Группа поиска не настроена. Данные недоступны.')
        return True
    if reply_chat is not None and reply_chat != target:
        return True
    if command == '/lead_help':
        service.say(recipient, HELP, reply_markup={'inline_keyboard':menu()})
        return True
    db = service.db
    from leads.maintenance import retire_manual
    retire_manual(db,target)
    zone = ZoneInfo(config.timezone)
    def date(value):
        if value is None:
            return 'не указана / не подтверждена'
        return utc(value).astimezone(zone).strftime('%d.%m.%Y %H:%M')
    def reply(text, keyboard=None):
        service.say(recipient, text, link_preview_options={'is_disabled': True},
                    reply_markup={'inline_keyboard': keyboard if keyboard is not None else menu()})
    scope = select(Candidate).join(SearchRun, Candidate.run_id == SearchRun.id).where(
        SearchRun.chat_id == target, Candidate.status != 'expired')
    try:
        if command == '/search_status':
            run = db.scalar(select(SearchRun).where(SearchRun.chat_id == target).order_by(SearchRun.created_at.desc()).limit(1))
            if run is None:
                reply('Поисковых проходов пока нет.')
                return True
            jobs = dict(db.execute(select(Job.status, func.count()).where(Job.run_id == run.id).group_by(Job.status)).all())
            counts = dict(db.execute(select(Candidate.status, func.count()).join(SearchRun, Candidate.run_id == SearchRun.id)
                .where(SearchRun.chat_id == target).group_by(Candidate.status)).all())
            clock = db.get(SchedulerState, 1)
            reply(f'ZARUKA — состояние поиска\nПоследний проход: {date(run.created_at)} ({config.timezone})\n'
                f'Задачи: выполнено {jobs.get("done",0)}, ожидает {jobs.get("pending",0)}, в работе {jobs.get("running",0)}, с ошибкой {jobs.get("failed",0)}.\n'
                f'Карточки за всю историю: ручная проверка {sum(counts.get(s,0) for s in QUEUES["manual"])}, '
                f'сбои {counts.get("failed",0)}, потенциальные покупатели {counts.get("prospect",0)}, тендеры {counts.get("tender",0)}.\n'
                f'Следующий запуск: {date(clock.next_due) if clock else "не запланирован"}.\n'
                f'Последняя работа обработчика: {date(clock.last_worker) if clock and clock.last_worker else "нет данных"}.\n'
                'Карточки: /manual, /failed, /prospects, /tenders')
        elif command in {'/lead', '/original'}:
            args = argument.split()
            if not 1 <= len(args) <= 2 or not re.fullmatch(r'[0-9a-f]{8,64}', args[0]):
                raise ValueError(f'Формат: {command} ID [страница]. ID возьми из /manual или /leads all.')
            page = page_number(args[1]) if len(args) == 2 else 1
            matches = db.scalars(scope.where(Candidate.id.startswith(args[0])).limit(2)).all()
            if len(matches) != 1:
                reply('Карточка не найдена или ID неоднозначен. Укажи полный ID из списка.')
                return True
            row = matches[0]
            result = row.result or {}
            if command == '/original':
                body = f'ИСХОДНЫЙ ТЕКСТ\n{plain(row.title)}\n\n{plain(row.content)}\n\nСсылка: {row.url}'
            else:
                from leads.dedup import contacts
                latest = db.scalar(select(Job).where(Job.run_id == row.run_id,
                    Job.payload['candidate'].as_string() == row.id).order_by(Job.created_at.desc()).limit(1))
                facts = '\n'.join(f'{label}: {plain(str(result.get(key) or "не указано"))}' for key,label in [
                    ('product','Изделие'),('quantity','Количество'),('materials','Материалы'),('budget','Бюджет'),
                    ('production_deadline','Срок исполнения'),('geography','География')])
                from orders_sender.models import now
                body = (f'Название: {plain(result.get("title") or row.title)}\n'
                    f'({plain(result.get("explanation") or "Ожидает проверки")})\n'
                    f'\nСодержание:\n{plain(result.get("content") or row.content)}\n\n{facts}\n\n'
                    f'Контакты из исходника: {", ".join(contacts(row.content)) or "не указан"}\n'
                    f'\nСсылка на публикацию:\n{row.url}\n\n'
                    f'Статус: {LABELS.get(row.status,row.status)}\n'
                    f'Публикация: {date(row.published_at)} ({config.timezone})\n'
                    f'Окно 24 часа: {"свежесть не подтверждена" if row.published_at is None else ("истекло" if utc(row.expires_at)<=now() else "действует")}\n'
                    f'Причина решения ИИ: {plain(result.get("reason") or "нет данных")}\n'
                    f'Проверяющая модель: {plain((result.get("_review") or {}).get("reason") or "проверка не завершена")}\n'
                    f'Код последней ошибки: {latest.error_code if latest and latest.error_code else "нет"}\n'
                    'Это просмотр карточки; её статус не изменён.')
            parts = chunks(body)
            if page > len(parts):
                raise ValueError(f'В карточке {len(parts)} страниц.')
            suffix = f'\n\nСтраница {page}/{len(parts)}'
            keyboard = [[{'text':'Открыть публикацию', 'url': row.url}]]
            navigation = []
            if page > 1:
                navigation.append(button('← Назад', command[1:], f'{row.id} {page-1}'))
            if page < len(parts):
                navigation.append(button('Далее →', command[1:], f'{row.id} {page+1}'))
            if navigation:
                keyboard.append(navigation)
            if command == '/lead':
                keyboard.append([button('Полный исходный текст', 'original', row.id)])
            keyboard.append([button('К списку заявок', 'manual')])
            reply(parts[page-1] + suffix, keyboard)
        else:
            aliases = {'/manual':'manual','/failed':'failed','/prospects':'prospect','/tenders':'tender'}
            args = argument.split()
            if command == '/leads':
                status = args.pop(0) if args else 'all'
            else:
                status = aliases[command]
            if status not in QUEUES or len(args) > 1:
                raise ValueError('Формат: /leads СТАТУС [страница]. Справка: /lead_help')
            page = page_number(args[0]) if args else 1
            query = scope.where(Candidate.status.in_(QUEUES[status])) if QUEUES[status] else scope
            if status == 'manual':
                from orders_sender.models import now
                query = query.where(Candidate.expires_at > now())
            rows = db.scalars(query.order_by(Candidate.created_at.desc(), Candidate.id).offset((page-1)*5).limit(6)).all()
            text = f'{ {"manual":"Ручная проверка", "all":"Все заявки"}.get(status,LABELS.get(status,status))} · страница {page}\n'
            keyboard = []
            for index, row in enumerate(rows[:5], 1):
                reason = (row.result or {}).get('reason') or LABELS.get(row.status,row.status)
                title = plain((row.result or {}).get('title') or row.title)
                text += (f'\n{index}. {title[:140]}\n{date(row.published_at)} · {LABELS.get(row.status,row.status)}\n'
                    f'{plain(reason)[:200]}\n')
                keyboard.append([button(f'{index}. {title[:52]}', 'lead', row.id)])
            if not rows:
                text += 'На этой странице карточек нет.'
            navigation = []
            if page > 1:
                navigation.append(button('← Назад', 'leads', f'{status} {page-1}'))
            if len(rows) > 5:
                navigation.append(button('Далее →', 'leads', f'{status} {page+1}'))
            if navigation:
                keyboard.append(navigation)
            if rows:
                text += '\nНажмите кнопку заявки ниже — подробная карточка откроется в личном чате бота.'
            reply(text, keyboard or menu())
    except ValueError as error:
        reply(str(error))
    return True
