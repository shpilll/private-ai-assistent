"""Owner text commands and plain-text previews over the existing LifeOS API."""

from datetime import UTC, date, datetime, timedelta
import json
import re
from unicodedata import category
from uuid import UUID
from zoneinfo import ZoneInfo

from app.telegram.client import BackendUnavailable
from app.telegram.ingress import Intent
from app.telegram.notification_transport import notification_text


MENU_LABELS = (('Задачи', 'План и календарь'), ('Согласования', 'Статистика'), ('Обучение', 'Отчёты'))
_MENU_COMMANDS = dict(zip((label for row in MENU_LABELS for label in row),
                          ('/tasks', '/today', '/pending', '/stats', '/learning', '/reports'), strict=True))
DATASETS = {'tasks', 'calendar', 'plans', 'activity', 'learning', 'analytics'}
FORMATS = {'json': 'json', 'csv': 'csv', 'markdown': 'md'}
STATUSES = {'inbox', 'todo', 'in_progress', 'waiting', 'deferred', 'done', 'cancelled'}
MODES = {'auto', 'conversation', 'query', 'command'}
_REFERENCES = {
    '/task': ('/api/tasks', (('status', 'Статус'), ('due_at', 'Дедлайн'), ('due_date', 'Дата дедлайна'))),
    '/event': ('/api/events', (('status', 'Статус'), ('start_at', 'Начало'), ('end_at', 'Конец'))),
    '/topic': ('/api/learning/topics', (('status', 'Статус'), ('next_review_on', 'Следующее повторение'))),
}
SCHEDULE_OPTIONS = {'enabled', 'adaptation_enabled', 'morning_time', 'evening_time', 'weekly_time',
                    'weekly_weekday', 'deadline_lead_minutes', 'event_lead_minutes', 'review_lead_minutes',
                    'date_reminder_time'}
_DISPLAY_CONTROLS = re.compile(r'[\x00-\x1f\x7f-\x9f\u200e\u200f\u2028-\u202e\u2066-\u2069]')
_HELP = ('LifeOS\nВыберите раздел в меню.\n\n'
         '/add название — новая задача\n/status ID статус — изменить статус\n'
         '/timer start ID или /timer stop — таймер\n'
         '/export набор начало конец формат — файл\n'
         '/inbox — уведомления, /schedule — расписание, /notify on или off — доставка\n'
         '/ai режим сообщение — auto, conversation, query или command')


class MenuInputError(ValueError):
    pass


def _utc_now():
    return datetime.now(UTC)


def display(value):
    return _DISPLAY_CONTROLS.sub(lambda match: f'\\u{ord(match[0]):04x}', str(value))


def length(text):
    return len(text.encode('utf-16-le')) // 2


def limit_text(text, limit=3800):
    return text if length(text) <= limit else text.encode('utf-16-le')[:(limit - 1) * 2].decode('utf-16-le', 'ignore') + '…'


def _id(value):
    if not re.fullmatch(r'[1-9][0-9]{0,9}', value) or int(value) > 2147483647:
        raise MenuInputError('Укажите числовой ID из списка.')
    return int(value)


def _date(value):
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        raise MenuInputError('Введите дату в формате ГГГГ-ММ-ДД.')
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise MenuInputError('Проверьте указанную дату.') from None


def _pretty(data):
    rendered = json.dumps(data, ensure_ascii=False, indent=2)
    # Escape characters that can reorder or hide text after JSON has escaped literal backslashes.
    return ''.join(json.dumps(char, ensure_ascii=True)[1:-1]
                   if category(char) in {'Cf', 'Cs', 'Zl', 'Zp'} or '\x7f' <= char <= '\x9f' else char
                   for char in rendered)


def _clock_time(raw, zone):
    if not raw:
        return 'без времени'
    return datetime.fromisoformat(raw.replace('Z', '+00:00')).astimezone(zone).strftime('%H:%M')


def report_text(report):
    activity, tasks, plan, learning = (report.get(key, {}) for key in ('activity', 'tasks', 'plan', 'learning'))
    seconds = activity.get('elapsed_seconds')
    time = 'нет измерений' if seconds is None else f'{seconds // 3600} ч {(seconds % 3600) // 60} мин'
    lines = [f"Отчёт {report.get('start_date', '')} — {report.get('end_date', '')}",
             f"Задачи: выполнено {tasks.get('completed_in_period', 0)}, открыто {tasks.get('open_as_of', 0)}",
             f"План: {plan.get('completed_tasks', 0)} из {plan.get('planned_tasks', 0)}",
             f"Учтённое время: {time}, записей без длительности {activity.get('unknown_duration_count', 0)}",
             f"Учебные записи: {sum(learning.get('records', {}).values())}"]
    if (score := report.get('productivity', {}).get('score')) is not None:
        lines.append(f'Продуктивность: {score}/100')
    if (upcoming := report.get('upcoming_deadlines', [])):
        lines.append('Ближайшие дедлайны')
        for item in upcoming[:8]:
            lines.append(f"#{item['id']} {display(item['title'])} · {item.get('due_at') or item.get('due_date')}")
    return limit_text('\n'.join(lines))


class Menu:
    def __init__(self, send, send_file, *, clock=_utc_now, delivery=None):
        self.send = send
        self.send_file = send_file
        self.clock = clock
        self.delivery = delivery

    async def text(self, text, session):
        text = text.strip()
        if not text:
            return await self.send(_HELP, menu=True)
        if length(text) > 4000:
            return await self.send('Сообщение слишком длинное. Отправьте до 4 000 символов.')
        text = _MENU_COMMANDS.get(text, text)
        if not text.startswith('/'):
            return await self.assistant(text, session)
        command, _, params = text.partition(' ')
        command = command.split('@', 1)[0].lower()
        handler = {
            '/start': self.help, '/menu': self.help, '/help': self.help, '/tasks': self.tasks, '/add': self.add,
            '/status': self.status, '/today': self.today, '/plan': self.plan, '/pending': self.pending, '/timer': self.timer,
            '/stats': self.stats, '/learning': self.learning, '/reports': self.reports, '/report': self.report,
            '/export': self.export, '/schedule': self.schedule, '/notify': self.notify, '/ai': self.ai,
            '/inbox': self.inbox,
        }.get(command)
        try:
            if handler is not None:
                return await handler(session, params.strip())
            if command in _REFERENCES:
                return await self.reference(session, params.strip(), command)
            return await self.send('Неизвестная команда. Откройте /menu.')
        except MenuInputError as error:
            return await self.send(str(error))

    async def help(self, session, params):
        await self.send(_HELP, menu=True)

    @staticmethod
    def _checked(response):
        if response.status_code in {409, 412, 428}:
            raise MenuInputError('Данные изменились. Откройте раздел и повторите действие.')
        if response.status_code == 404:
            raise MenuInputError('Запись не найдена.')
        if response.status_code == 413:
            raise MenuInputError('Файл слишком большой. Запросите более короткий период.')
        if response.status_code >= 400:
            raise MenuInputError('LifeOS не принял запрос. Проверьте параметры или откройте /menu.')
        return response

    async def _read(self, session, path, *, params=None, allow_missing=False):
        try:
            response = await session.backend.read(path, params=params)
            return response if allow_missing and response.status_code == 404 else self._checked(response)
        except BackendUnavailable:
            raise MenuInputError('LifeOS недоступен. Повторите запрос позже.') from None

    async def _owner_date(self, session):
        response = await self._read(session, '/api/schedule/settings')
        zone = ZoneInfo(response.json().get('timezone') or 'UTC')
        return self.clock().astimezone(zone).date().isoformat(), zone

    async def tasks(self, session, params):
        response = await self._read(session, '/api/tasks', params={'limit': 30})
        rows = [f"#{row['id']} · {display(row['title'])} · {row['status']}" for row in response.json()]
        await self.send(limit_text('Задачи\n' + '\n'.join(rows)) if rows else 'Список задач пуст.')

    async def reference(self, session, params, command):
        path, fields = _REFERENCES[command]
        record = (await self._read(session, f'{path}/{_id(params)}')).json()
        lines = [f"#{record['id']} · {display(record['title'])}"]
        lines.extend(f'{label}: {display(record[field])}' for field, label in fields if record.get(field) is not None)
        await self.send(limit_text('\n'.join(lines)))

    async def add(self, session, params):
        if not 1 <= len(params) <= 200:
            raise MenuInputError('Введите /add и название задачи до 200 символов.')
        await self._execute(session, {'operation': 'create_task', 'data': {'title': params}})

    async def status(self, session, params):
        parts = params.split()
        if len(parts) != 2 or parts[1] not in STATUSES:
            raise MenuInputError('Формат /status ID статус. Статусы\n' + ', '.join(sorted(STATUSES)))
        task_id = _id(parts[0])
        target = await self._read(session, f'/api/tasks/{task_id}')
        await self._execute(session, {'operation': 'update_task', 'target_id': task_id,
                                      'if_match': target.headers['etag'], 'data': {'status': parts[1]}})

    async def _execute(self, session, action):
        response = self._checked(await session.execute(Intent.command([action])))
        await self.receipt(session, response)

    async def receipt(self, session, response):
        data = self._checked(response).json()
        proposals = [result['proposal_id'] for result in data.get('results', []) if result.get('proposal_id')]
        if proposals:
            for proposal in proposals:
                await self.show_proposal(session, proposal)
            return
        objects = [item['object_id'] for result in data.get('results', []) for item in result.get('objects', [])]
        suffix = ' ' + ', '.join(f'#{item}' for item in objects) if objects else ''
        await self.send('Готово.' + suffix)

    async def today(self, session, params):
        day, zone = await self._owner_date(session)
        plan_response = await self._read(session, f'/api/plans/{day}', allow_missing=True)
        plan = None if plan_response.status_code == 404 else plan_response.json()
        calendar = (await self._read(session, '/api/schedule', params={'start_date': day, 'end_date': day})).json()
        lines = [day, f"План · ревизия {plan['revision']}" if plan else 'Активного плана нет.']
        for item in (plan or {}).get('items', [])[:15]:
            lines.append(f"{_clock_time(item.get('scheduled_start'), zone)} · {display(item['title'])}")
        lines.append('Календарь')
        events = calendar[0]['events'] if calendar else []
        for event in events[:15]:
            lines.append(f"{_clock_time(event.get('start_at'), zone)} · {display(event['title'])}")
        if not events:
            lines.append('Событий нет.')
        await self.send(limit_text('\n'.join(lines)))

    async def plan(self, session, params):
        plan_id = _id(params)
        today, zone = await self._owner_date(session)
        for day in (today, (date.fromisoformat(today) - timedelta(days=1)).isoformat()):
            versions = (await self._read(session, f'/api/plans/{day}/revisions')).json()
            for version in versions:
                if version['id'] == plan_id:
                    plan = (await self._read(session, f"/api/plans/{day}/revisions/{version['revision']}")).json()
                    items = plan['items']
                    lines = [f"План #{plan_id} · {day} · ревизия {plan['revision']} · {plan['status']}"]
                    lines.extend(f"{_clock_time(item.get('scheduled_start'), zone)} · {display(item['title'])}"
                                 for item in items[:15])
                    if len(items) > 15:
                        lines.append(f'Ещё позиций: {len(items) - 15}. Полный план доступен в LifeOS.')
                    return await self.send(limit_text('\n'.join(lines)))
        await self.send('Ревизия плана за сегодня или вчера не найдена.')

    async def pending(self, session, params):
        if params and not re.fullmatch(r'[0-9]{1,5}', params):
            raise MenuInputError('Введите /pending или /pending смещение.')
        offset = int(params or 0)
        rows = (await self._read(session, '/api/proposals', params={'limit': 8, 'offset': offset})).json()
        pending = [row['id'] for row in rows if row['status'] == 'pending']
        if not pending:
            await self.send('В этой части списка нет ожидающих согласований.')
        for proposal in pending:
            await self.show_proposal(session, proposal)
        if len(rows) == 8:
            await self.send(f'Следующая страница: /pending {offset + 8}')

    async def show_proposal(self, session, proposal_id):
        proposal_id = str(UUID(proposal_id))
        response = await self._read(session, f'/api/proposals/{proposal_id}')
        proposal = response.json()
        if proposal['status'] != 'pending':
            return await self.send(f"Согласование {proposal_id} · {proposal['status']}")
        payload = proposal['payload']
        review = {'operation': proposal['operation'], 'target_id': proposal['target_id'], 'changes': payload}
        if proposal['operation'] == 'plan_activate':
            day, revision = _date(payload['local_date']), _id(str(payload['revision']))
            draft = await self._read(session, f'/api/plans/{day}/revisions/{revision}')
            if draft.headers.get('etag') != payload.get('etag') or draft.json()['id'] != proposal['target_id']:
                return await self.send('Черновик изменился. Откройте /pending для нового согласования.')
            review = {'action': 'Активировать план', 'plan_id': draft.json()['id'], 'date': day,
                      'revision': revision, 'items': draft.json()['items']}
        text = f"Согласование · {display(proposal['reason'])}\n{_pretty(review)}"
        tag = response.headers.get('etag')
        if tag is None:
            return await self.send('Не удалось получить версию согласования. Откройте /pending снова.')
        await self._buttons(session, text, (
            ('Подтвердить', Intent.proposal(proposal_id, 'approve', tag)),
            ('Отклонить', Intent.proposal(proposal_id, 'reject', tag)),
        ))

    async def timer(self, session, params):
        values = params.split()
        if len(values) == 2 and values[0] == 'start':
            return await self._execute(session, {'operation': 'start_timer', 'data': {'task_id': _id(values[1])}})
        if values not in ([], ['stop']):
            raise MenuInputError('Формат /timer start ID или /timer stop.')
        timer = (await self._read(session, '/api/activity-timer')).json()
        if timer is None:
            return await self.send('Активного таймера нет.')
        if values:
            return await self._execute(session, {'operation': 'stop_timer', 'target_id': timer['id']})
        await self.send(f"Таймер #{timer['id']} запущен. Для остановки отправьте /timer stop.")

    async def stats(self, session, params):
        if params and params not in ('day', 'week', 'month'):
            raise MenuInputError('Периоды /stats day, /stats week, /stats month.')
        report = (await self._read(session, '/api/analytics', params={'period': params or 'day'})).json()
        await self.send(report_text(report))

    async def learning(self, session, params):
        progress = (await self._read(session, '/api/learning/progress')).json()
        await self.send(limit_text('Прогресс обучения\n' + _pretty(progress)))

    async def reports(self, session, params):
        inbox = (await self._read(session, '/api/notifications', params={'limit': 50})).json()
        reports = [f"/report {row['entity_id']} · {row['kind']}" for row in inbox
                   if row.get('entity_type') == 'automation_report']
        await self.send('\n'.join(reports[:15]) if reports else 'Сохранённых отчётов пока нет.')

    async def inbox(self, session, params):
        items = (await self._read(session, '/api/notifications', params={'limit': 12})).json()
        states = {'pending': 'ожидает доставки', 'done': 'доставлено', 'failed': 'ошибка доставки', 'skipped': 'пропущено'}
        rows = [f"#{item['id']} · {states.get(item['state'], '')}\n"
                f"{notification_text(item['kind'], item['entity_id'])}" for item in items]
        await self.send(limit_text('\n\n'.join(rows)) if rows else 'Уведомлений пока нет.')

    async def report(self, session, params):
        saved = (await self._read(session, f'/api/automation/reports/{_id(params)}')).json()
        await self.send(report_text(saved['report']))

    async def export(self, session, params):
        parts = params.split()
        offset = None
        if parts and parts[-1].startswith('offset='):
            value = parts.pop().partition('=')[2]
            if not re.fullmatch(r'[0-9]{1,6}', value) or int(value) > 100_000:
                raise MenuInputError('Некорректное смещение страницы.')
            offset = int(value)
        syntax = 'Формат /export набор [начало конец] [json|csv|markdown] [offset=N]'
        if not parts or parts[0] not in DATASETS:
            raise MenuInputError(syntax + '\n' + ', '.join(sorted(DATASETS)))
        dataset, *date_range = parts
        format = date_range.pop() if date_range and date_range[-1] in FORMATS else 'json'
        if len(date_range) not in (0, 2):
            raise MenuInputError(syntax)
        query = {'format': format}
        if offset is not None:
            query['offset'] = offset
        if date_range:
            query['start_date'], query['end_date'] = map(_date, date_range)
        elif dataset != 'tasks':
            day, _ = await self._owner_date(session)
            query |= {'start_date': day, 'end_date': day}
        result = await self._read(session, f'/api/export/{dataset}', params=query)
        await self.send_file(f'lifeos-{dataset}.{FORMATS[format]}', result.content)
        if (next_page := result.headers.get('x-next-offset')) and re.fullmatch(r'[0-9]{1,6}', next_page):
            window = f" {query['start_date']} {query['end_date']}" if 'start_date' in query else ''
            await self.send(f'Следующая страница: /export {dataset}{window} {format} offset={next_page}')

    async def schedule(self, session, params):
        response = await self._read(session, '/api/automation/settings')
        settings = {key: value for key, value in response.json().items() if key != 'version'}
        if not params:
            return await self.send('Расписание\n' + _pretty(settings) + '\nКоманда /schedule поле значение')
        key, _, raw = params.partition(' ')
        if key not in SCHEDULE_OPTIONS or not raw:
            raise MenuInputError('Настраиваемые поля\n' + ', '.join(sorted(SCHEDULE_OPTIONS)))
        value = {'on': True, 'off': False, 'none': None}.get(raw, raw)
        if isinstance(value, str) and re.fullmatch(r'[0-9]{1,5}', value):
            value = int(value)
        settings[key] = value
        try:
            intent = Intent.settings(settings, response.headers['etag'])
        except ValueError:
            raise MenuInputError('Значение не подходит для этого поля расписания.') from None
        self._checked(await session.execute(intent))
        await self.send('Расписание обновлено.')

    async def notify(self, session, params):
        if self.delivery is None:
            return await self.send('Доставка уведомлений недоступна.')
        if params not in ('', 'on', 'off'):
            raise MenuInputError('Введите /notify, /notify on или /notify off.')
        if params:
            self.delivery.set_enabled(params == 'on')
        await self.send('Доставка в Telegram включена.' if self.delivery.enabled() else 'Доставка в Telegram выключена.')

    async def ai(self, session, params):
        mode, _, text = params.partition(' ')
        if mode not in MODES or not text:
            raise MenuInputError('Формат /ai режим сообщение. Режимы\n' + ', '.join(sorted(MODES)))
        await self.assistant(text, session, mode=mode)

    async def assistant(self, text, session, *, mode='auto'):
        try:
            data = self._checked(await session.backend.assistant(text, mode=mode)).json()
        except (BackendUnavailable, MenuInputError):
            return await self.send('Ассистент сейчас недоступен. Ручные команды доступны в /menu.')
        if data['status'] == 'preview':
            actions = data['preview']['actions']
            try:
                intent = Intent.command(actions)
            except ValueError:
                return await self.send('LifeOS не смог подготовить точное действие. Уточните запрос.')
            await self._buttons(session, 'Проверьте предложенные действия\n' + _pretty(actions), (
                ('Выполнить показанные действия', intent),
            ))
        elif data['status'] in {'answer', 'clarification'}:
            await self.send(limit_text(data.get('answer') or data.get('question') or 'Уточните запрос.'))
        else:
            await self.send('Ассистент сейчас недоступен. Ручные команды доступны в /menu.')

    async def _buttons(self, session, text, actions):
        if length(text) > 3800:
            return await self.send('Действие слишком объёмное для проверки в Telegram. Откройте его в LifeOS.')
        buttons = [(label, session.issue(intent)) for label, intent in actions]
        message_id = await self.send(text, buttons=buttons)
        if message_id is not None:
            for _, token in buttons:
                session.bind(token, message_id)
