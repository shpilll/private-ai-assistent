"""Owner text commands and plain-text previews over the existing LifeOS API."""

from datetime import UTC, date, datetime, timedelta
import json
import re
from unicodedata import category
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from app import latency
from app.telegram.client import BackendUnavailable
from app.telegram.conversation import (
    AmbiguousHour, Interaction, MOVE, TODAY_TASKS, dated_task, deadline, is_new_request, local_date,
)
from app.telegram.ingress import Intent, UiAction
from app.telegram.notification_transport import notification_text
from app.telegram.presentation import ACTIONS, STATUS, details, safe, show_date, task_text


MENU_LABELS = (('Сегодня', 'Задачи'), ('Добавить задачу', 'Календарь'), ('Разделы', 'Отмена'))
_MENU_COMMANDS = {'План и календарь': '/today', 'Согласования': '/pending', 'Статистика': '/stats',
                  'Обучение': '/learning', 'Отчёты': '/reports'}
_MENU_ACTIONS = {'Сегодня': 'today', 'Задачи': 'tasks', 'Добавить задачу': 'task_add',
                 'Календарь': 'calendar', 'Разделы': 'more', 'Главное меню': 'menu', 'Отмена': 'cancel'}
_SECTION_BUTTONS = (('Согласования', 'pending'), ('Статистика', 'stats'), ('Обучение', 'learning'),
                    ('Отчёты', 'reports'), ('Уведомления', 'inbox'), ('Таймер', 'timer'))
_PAGE_SIZE = 6
_TASK_PREVIEWS = {'create_task', 'update_task', 'complete_task', 'propose_task_deletion', 'complete_task_with_activity'}
_EVENT_PREVIEWS = {'create_event', 'update_event'}
_PREVIEW_TARGETS = {**dict.fromkeys(_TASK_PREVIEWS, 'tasks'), **dict.fromkeys(_EVENT_PREVIEWS, 'events'),
                    'update_project': 'projects', 'update_goal': 'goals', 'update_note': 'memory/notes',
                    'update_memory': 'memory', 'propose_memory_deletion': 'memory',
                    'update_availability': 'availability', 'update_activity': 'activities',
                    'cancel_activity': 'activities', 'update_learning_roadmap': 'learning/roadmaps',
                    'archive_learning_roadmap': 'learning/roadmaps',
                    **dict.fromkeys(('update_learning_topic', 'archive_learning_topic', 'record_learning',
                                     'create_review_task'), 'learning/topics')}
_REVIEW_NAMES = {'task_create': 'Создать задачу', 'task_update': 'Изменить задачу', 'task_delete': 'Удалить задачу'}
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
_HELP = 'LifeOS\nВыберите раздел, напишите запрос или запишите голосовое сообщение.'
_COMMAND_HELP = ('Дополнительные команды LifeOS\n\n'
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
    def __init__(self, send, send_file, *, clock=_utc_now, delivery=None, interaction=None):
        self.send = send
        self.send_file = send_file
        self.clock = clock
        self.delivery = delivery
        self.interaction = interaction if interaction is not None else Interaction()

    async def text(self, text, session):
        try:
            await self._text(text, session)
        except MenuInputError as error:
            latency.mark('error')
            await self.send(str(error), menu=True)

    async def _text(self, text, session):
        text = text.strip()
        if not text:
            return await self.send(_HELP, menu=True)
        if length(text) > 4000:
            return await self.send('Сообщение слишком длинное. Отправьте до 4 000 символов.')
        if text in _MENU_ACTIONS:
            return await self.callback(session, UiAction(_MENU_ACTIONS[text]))
        text = _MENU_COMMANDS.get(text, text)
        if not text.startswith('/'):
            return await self.converse(text, session)
        command, _, params = text.partition(' ')
        command = command.split('@', 1)[0].lower()
        if command in {'/start', '/menu', '/help'}:
            self._clear(session)
        handler = {
            '/start': self.help, '/menu': self.help, '/help': self.command_help, '/tasks': self.tasks, '/add': self.add,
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
            latency.mark('error')
            return await self.send(str(error))

    async def help(self, session, params):
        await self.send(_HELP, menu=True)

    async def command_help(self, session, params):
        await self.send(_COMMAND_HELP, menu=True)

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
        day, zone = await self._local_day(session)
        return day.isoformat(), zone or UTC

    async def _local_day(self, session):
        response = await self._read(session, '/api/schedule/settings')
        name = response.json().get('timezone')
        zone = ZoneInfo(name) if name else None
        return self.clock().astimezone(zone or UTC).date(), zone

    def _clear(self, session):
        if self.interaction.group:
            session.invalidate(self.interaction.group)
        self.interaction.clear()

    async def converse(self, text, session, *, voice=False):
        state = self.interaction
        kind = state.active()
        if kind and text.strip().rstrip('?!.,').casefold() in {'отмена', 'отмени', 'отмени это', 'не надо'}:
            return await self.callback(session, UiAction('cancel'))
        task = dated_task(text, voice=voice)
        if task and kind not in {'title', 'edit_title'}:
            title, when = task
            self._clear(session)
            state.set('due', {'title': title} if title else {})
            return await self._manual_input(session, when, voice=voice, transcript=text)
        if kind in {'due', 'dated_title', 'edit_due', 'preview_edit', 'clarification'} and is_new_request(text):
            self._clear(session)
            kind = ''
        if kind in {'title', 'dated_title', 'due', 'edit_due', 'edit_title'}:
            return await self._manual_input(session, text, voice=voice)
        if kind == 'preview_edit':
            return await self._revise(session, text, voice=voice)
        if kind == 'preview' and (move := MOVE.fullmatch(text.strip().rstrip('?!.,'))):
            return await self._revise(session, move[1], voice=voice)
        if TODAY_TASKS.fullmatch(text.strip().rstrip('?!.,')):
            return await self._today_tasks(session)
        await self.assistant(text, session, voice=voice)

    async def _today_tasks(self, session):
        day, zone = await self._local_day(session)
        if zone is None:
            return await self.send('Задайте часовой пояс в настройках календаря, чтобы LifeOS определил сегодняшний день.',
                                   menu=True)
        due, someday = [], []
        offset = 0
        while True:
            rows = (await self._read(session, '/api/tasks', params={'limit': 200, 'offset': offset})).json()
            for row in rows:
                stamp = row.get('due_at') or row.get('due_date')
                if stamp and local_date(stamp, zone) == day:
                    with latency.span('render'):
                        due.append(task_text(row, zone))
                elif not stamp and row.get('status') not in {'done', 'cancelled'}:
                    with latency.span('render'):
                        someday.append(task_text(row, zone))
            if len(rows) < 200:
                break
            offset += 200
        with latency.span('render'):
            lines = [f'Задачи на {show_date(day.isoformat())}']
            lines.extend(due[:8] or ['Задач со сроком на сегодня нет.'])
            if len(due) > 8:
                lines.append(f'Ещё задач на сегодня: {len(due) - 8}.')
            if someday:
                lines.extend([f'Без срока: {len(someday)}', *someday[:4]])
            reply = limit_text('\n'.join(lines))
        await self.send(reply, menu=True)

    async def callback(self, session, action):
        kind, payload = action.kind, action.payload
        state = self.interaction
        state.active()
        if kind in {'task_no_due', 'task_due_skip'}:
            if state.kind not in {'due', 'edit_due'} or (state.kind == 'due' and not state.data.get('title')):
                return await self.send('Черновик истёк. Начните заново из меню.', menu=True)
            return await self._task_from_form(session, {'due_date': None, 'due_at': None} if
                                              state.kind == 'edit_due' else {})
        if kind == 'edit_confirmation':
            if state.kind != 'preview' or (payload is not None and payload != state.group):
                return await self.send('Черновик истёк. Повторите исходный запрос.', menu=True)
            source = state.data
            self._clear(session)
            if len(source['actions']) == 1 and source['actions'][0]['operation'] in {'create_task', 'update_task'}:
                state.set('preview_edit', source)
                return await self.send('Укажите новый срок, «без срока» или «название: …».', menu=True)
            return await self.send('Опишите действие заново с нужными изменениями.', menu=True)
        if kind == 'voice_retry':
            if state.kind != 'clarification':
                return await self.send('Отправьте новое сообщение.', menu=True)
            self._clear(session)
            return await self.send('Напишите исправленный запрос целиком или запишите голосовое ещё раз.', menu=True)
        self._clear(session)
        if kind == 'cancel':
            return await self.send('Отменено. Выберите раздел в меню.', menu=True)
        if kind in {'menu', 'back'}:
            return await self.help(session, '')
        if kind == 'today':
            await self._today_tasks(session)
            return await self.today(session, '')
        if kind == 'calendar':
            return await self._calendar(session, int(payload or 0))
        if kind == 'tasks':
            return await self._task_page(session, int(payload or 0))
        if kind == 'task_add':
            state.set('title')
            return await self.send('Как назвать задачу? Напишите название или скажите его голосом.', menu=True)
        if kind in {'task_open', 'task_edit', 'task_edit_title', 'task_edit_due', 'task_complete'}:
            return await self._task_control(session, kind, _id(payload or ''))
        if kind == 'more':
            buttons = [(label, UiAction(target)) for label, target in _SECTION_BUTTONS]
            return await self._buttons(session, 'Выберите раздел.', buttons)
        if kind == 'timer':
            current = (await self._read(session, '/api/activity-timer')).json()
            if current is None:
                return await self._buttons(session, 'Таймер остановлен. Выберите задачу, чтобы запустить его.',
                                           [('Задачи', UiAction('tasks'))])
            return await self._buttons(session, 'Таймер работает.',
                                       [('Остановить', UiAction('timer_stop', str(current['id'])))])
        if kind == 'timer_start':
            return await self.timer(session, f'start {_id(payload or "")}')
        if kind == 'timer_stop':
            return await self._execute(session, {'operation': 'stop_timer', 'target_id': _id(payload or '')})
        handler = {'pending': self.pending, 'stats': self.stats, 'learning': self.learning,
                   'reports': self.reports, 'inbox': self.inbox}.get(kind)
        if handler is not None:
            return await handler(session, '')
        raise MenuInputError('Кнопка больше недоступна. Откройте главное меню.')

    async def _task_page(self, session, offset):
        _, zone = await self._local_day(session)
        rows = (await self._read(session, '/api/tasks', params={'offset': offset, 'limit': _PAGE_SIZE + 1})).json()
        page = rows[:_PAGE_SIZE]
        lines = ['Задачи', *(task_text(row, zone) for row in page)] if page else ['Задач в этом списке нет.']
        buttons = [(safe(row['title'])[:38], UiAction('task_open', str(row['id']))) for row in page]
        if offset:
            buttons.append(('Назад', UiAction('tasks', str(max(0, offset - _PAGE_SIZE)))))
        if len(rows) > _PAGE_SIZE:
            buttons.append(('Дальше', UiAction('tasks', str(offset + _PAGE_SIZE))))
        buttons.append(('Добавить задачу', UiAction('task_add')))
        await self._buttons(session, limit_text('\n'.join(lines)), buttons)

    async def _task_control(self, session, kind, task_id):
        row = await self._read(session, f'/api/tasks/{task_id}')
        target = row.json()
        if kind == 'task_complete':
            if target['status'] == 'done':
                return await self.send('Задача уже завершена.', menu=True)
            action = {'operation': 'complete_task', 'target_id': task_id, 'if_match': row.headers['etag']}
            return await self._preview(session, [action])
        if kind in {'task_edit_due', 'task_edit_title'}:
            data = {'target_id': task_id, 'if_match': row.headers['etag']}
            self.interaction.set('edit_due' if kind == 'task_edit_due' else 'edit_title', data)
            if kind == 'task_edit_due':
                return await self._due_prompt(session)
            return await self.send('Как теперь назвать задачу?', menu=True)
        _, zone = await self._local_day(session)
        if kind == 'task_edit':
            buttons = [('Название', UiAction('task_edit_title', str(task_id))),
                       ('Срок', UiAction('task_edit_due', str(task_id))),
                       ('Назад', UiAction('task_open', str(task_id)))]
        else:
            buttons = [('Изменить', UiAction('task_edit', str(task_id)))]
            if target['status'] != 'done':
                buttons.extend([('Завершить', UiAction('task_complete', str(task_id))),
                                ('Запустить таймер', UiAction('timer_start', str(task_id)))])
            buttons.append(('К задачам', UiAction('tasks')))
        await self._buttons(session, task_text(target, zone), buttons)

    async def _due_prompt(self, session):
        self.interaction.group = uuid4().hex
        await self._buttons(session, 'Укажите срок, например «завтра в 08:00», или выберите «Без срока».',
                            [('Без срока', UiAction('task_no_due')), ('Отмена', UiAction('cancel'))],
                            group=self.interaction.group)

    async def _manual_input(self, session, text, *, voice=False, transcript=None):
        if self.interaction.kind in {'title', 'dated_title', 'edit_title'}:
            if not 1 <= len(text) <= 200:
                return await self.send('Название должно содержать от 1 до 200 символов.', menu=True)
            if self.interaction.kind in {'dated_title', 'edit_title'}:
                return await self._task_from_form(session, {'title': text}, transcript=text if voice else None)
            self.interaction.set('due', {'title': text})
            return await self._due_prompt(session)
        day, zone = await self._local_day(session)
        try:
            changes = deadline(text, day, zone, pending_day=self.interaction.pending_day, voice=voice)
        except ValueError as error:
            if isinstance(error, AmbiguousHour):
                self.interaction.pending_day = error.day
            latency.mark('clarification')
            prefix = f'Распознано: «{safe(transcript or text)}».\n' if voice else ''
            return await self.send(prefix + str(error), menu=True)
        if self.interaction.kind == 'due' and not self.interaction.data.get('title'):
            self.interaction.set('dated_title', changes)
            latency.mark('clarification')
            prefix = f'Распознано: «{safe(transcript or text)}»\n\n' if voice else ''
            due = show_date(changes.get('due_at') or changes.get('due_date'), zone)
            return await self.send(f'{prefix}Как назвать задачу на {due}?', menu=True)
        return await self._task_from_form(session, changes, transcript=(transcript or text) if voice else None)

    async def _task_from_form(self, session, changes, *, transcript=None):
        data = self.interaction.data
        if self.interaction.kind in {'edit_due', 'edit_title'}:
            if 'due_at' in changes and 'due_date' not in changes:
                changes = {**changes, 'due_date': None}
            if 'due_date' in changes and 'due_at' not in changes:
                changes = {**changes, 'due_at': None}
            action = {'operation': 'update_task', **data, 'data': changes}
        else:
            action = {'operation': 'create_task', 'data': {**data, **changes}}
        return await self._preview(session, [action], transcript=transcript)

    async def _revise(self, session, text, *, voice=False):
        source = self.interaction.data
        pending_day = self.interaction.pending_day
        actions = source['actions']
        self._clear(session)
        if len(actions) != 1 or actions[0]['operation'] not in {'create_task', 'update_task'}:
            return await self.send('Повторите запрос с нужными изменениями, чтобы получить новое превью.', menu=True)
        self.interaction.set('preview_edit', source)
        action = actions[0]
        data = dict(action['data'])
        transcript = text if voice else None
        if title := re.fullmatch(r'(?:название\s*:\s*|переименуй\s+в\s+)(.{1,200})', text, re.IGNORECASE):
            return await self._preview(session, [{**action, 'data': {**data, 'title': title[1]}}],
                                       transcript=transcript)
        old = data.get('due_at') or data.get('due_date') or source.get('target_due')
        changes = {}
        if text.casefold() != 'без срока':
            day, zone = await self._local_day(session)
            try:
                changes = deadline(text, day, zone, existing_day=local_date(old, zone) if old else None,
                                   pending_day=pending_day, voice=voice)
            except ValueError as error:
                self.interaction.pending_day = error.day if isinstance(error, AmbiguousHour) else pending_day
                latency.mark('clarification')
                prefix = f'Распознано: «{safe(text)}».\n' if voice else ''
                return await self.send(prefix + str(error), menu=True)
        data.pop('due_at', None)
        data.pop('due_date', None)
        if action['operation'] == 'update_task':
            data.update(due_at=None, due_date=None)
        return await self._preview(session, [{**action, 'data': {**data, **changes}}], transcript=transcript)

    async def _calendar(self, session, offset=0):
        today, zone = await self._local_day(session)
        if zone is None:
            return await self.send('Календарю нужен часовой пояс. Задайте его в настройках LifeOS.', menu=True)
        day = (today + timedelta(days=offset)).isoformat()
        calendar = (await self._read(session, '/api/schedule', params={'start_date': day, 'end_date': day})).json()
        events = calendar[0]['events'] if calendar else []
        lines = [f'Календарь · {show_date(day)}']
        for event in events[:15]:
            start = _clock_time(event['start_at'], zone)
            end = _clock_time(event.get('end_at'), zone)
            slot = f'{start}–{end}' if event.get('end_at') else start
            status = STATUS.get(event.get('status'), '')
            lines.append(f'{slot} · {safe(event["title"])}' + (f' · {status}' if status else ''))
        if len(events) > 15:
            lines.append(f'Ещё событий: {len(events) - 15}. Полный список доступен в LifeOS.')
        if not events:
            lines.append('Событий нет.')
        buttons = []
        if offset > -31:
            buttons.append(('Предыдущий день', UiAction('calendar', str(offset - 1))))
        if offset < 31:
            buttons.append(('Следующий день', UiAction('calendar', str(offset + 1))))
        buttons.append(('Главное меню', UiAction('menu')))
        await self._buttons(session, limit_text('\n'.join(lines)), buttons)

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
        await self.receipt(session, response, actions=[action])

    async def receipt(self, session, response, actions=(), review=None):
        data = self._checked(response).json()
        proposals = [result['proposal_id'] for result in data.get('results', []) if result.get('proposal_id')]
        if proposals:
            if session is None:
                return await self.send('Действие передано на согласование. Откройте «Разделы» → «Согласования».',
                                       menu=True)
            for proposal in proposals:
                await self.show_proposal(session, proposal)
            return
        lines = []
        review = review or {}
        for action in actions:
            operation = action['operation']
            values = action.get('data', {})
            message = ACTIONS.get(operation, ('', '', 'Изменения сохранены'))[2]
            if operation == 'update_task' and values.get('status') == 'done':
                message = 'Задача завершена'
            title = values.get('title')
            stamp = values.get('due_at') or values.get('due_date') or values.get('start_at')
            if not title and operation in _TASK_PREVIEWS and action.get('target_id'):
                title = review.get('target_title')
                if session is not None:
                    try:
                        target = (await self._read(session, f"/api/tasks/{action['target_id']}")).json()
                        title = target.get('title')
                    except MenuInputError:
                        pass
            lines.append(message + (f' «{safe(title)}».' if title else '.'))
            if stamp:
                zone = review.get('zone')
                if session is not None:
                    try:
                        _, zone = await self._local_day(session)
                    except MenuInputError:
                        pass
                lines.append(f'{"Начало" if values.get("start_at") else "Срок"}: {show_date(stamp, zone)}.')
            elif operation == 'create_task':
                lines.append('Срок не задан.')
            elif operation == 'update_task' and {'due_date', 'due_at'} & values.keys():
                lines.append('Срок снят.')
        await self.send(limit_text('\n'.join(lines) or 'Изменения сохранены.'), menu=True)

    async def today(self, session, params):
        local, zone = await self._local_day(session)
        if zone is None:
            return await self.send('Календарю нужен часовой пояс. Задайте его в настройках LifeOS.', menu=True)
        day = local.isoformat()
        plan_response = await self._read(session, f'/api/plans/{day}', allow_missing=True)
        plan = None if plan_response.status_code == 404 else plan_response.json()
        calendar = (await self._read(session, '/api/schedule', params={'start_date': day, 'end_date': day})).json()
        lines = [show_date(day), f"План · ревизия {plan['revision']}" if plan else 'Активного плана нет.']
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
            return await self.send('Это согласование больше не ожидает решения.')
        payload = proposal['payload']
        operation = proposal['operation']
        _, zone = await self._local_day(session)
        if operation == 'plan_activate':
            day, revision = _date(payload['local_date']), _id(str(payload['revision']))
            draft = await self._read(session, f'/api/plans/{day}/revisions/{revision}')
            if draft.headers.get('etag') != payload.get('etag') or draft.json()['id'] != proposal['target_id']:
                return await self.send('Черновик изменился. Откройте «Согласования» ещё раз.')
            lines = [f'Активировать план на {show_date(day)}', f'Редакция {revision}']
            for item in draft.json()['items']:
                start = _clock_time(item.get('scheduled_start'), zone)
                end = _clock_time(item.get('scheduled_end'), zone)
                slot = f'{start}–{end}' if item.get('scheduled_start') else start
                lines.append(f'{slot} · {safe(item["title"])}')
        elif operation == 'owner_action':
            try:
                lines, _, _ = await self._action_lines(session, payload, zone)
            except (KeyError, ValueError):
                return await self.send('Откройте согласование в LifeOS, чтобы прочитать все детали.', menu=True)
        else:
            title = _REVIEW_NAMES[operation]
            if proposal['target_id']:
                target = (await self._read(session, f"/api/tasks/{proposal['target_id']}")).json()
                title += f' «{safe(target["title"])}»'
            try:
                lines = [title, *await self._display_fields(session, payload, zone)]
            except ValueError:
                return await self.send('Откройте согласование в LifeOS, чтобы прочитать все детали.', menu=True)
        text = f"Согласование · {safe(proposal['reason'])}\n" + '\n'.join(lines)
        tag = response.headers.get('etag')
        if tag is None:
            return await self.send('Не удалось получить версию. Откройте «Согласования» снова.')
        await self._buttons(session, text, (
            ('Подтвердить', Intent.proposal(proposal_id, 'approve', tag)),
            ('Отклонить', Intent.proposal(proposal_id, 'reject', tag)),
        ), group=uuid4().hex)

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

    async def assistant(self, text, session, *, mode='auto', voice=False):
        state = self.interaction
        current = state.active()
        continuation = state.data if current == 'clarification' else None
        scope = ({key: continuation[key] for key in ('request', 'question')} if continuation else None)
        try:
            options = {'mode': mode}
            if scope is not None:
                options['continuation'] = scope
            data = self._checked(await session.backend.assistant(text, **options)).json()
        except (BackendUnavailable, MenuInputError):
            return await self._assistant_unavailable(text, voice)
        with latency.span('render'):
            prefix = f'Распознано: «{safe(text)}»\n\n' if voice else ''
        if data['status'] == 'preview':
            return await self._preview(session, data['preview']['actions'], transcript=text if voice else None)
        with latency.span('render'):
            answer = data.get('answer') or ''
            question = (data.get('clarification') or {}).get('message') or data.get('question')
            # Some providers ask the single question as a plain answer instead of calling the tool.
            if (data['status'] == 'answer' and len(answer) <= 180 and answer.endswith('?')
                    and re.fullmatch(r'[^.!\n?]+\?', answer)):
                question = answer
        if data['status'] == 'clarification' or question:
            latency.mark('clarification')
            question = question or 'Какую задачу, дату или действие вы имели в виду?'
            self._clear(session)
            group = uuid4().hex if voice else None
            original = f"{scope['request']}\nУточнение владельца: {text}" if scope else text
            state.set('clarification', {'request': original[-2000:], 'question': question[:500]}, group)
            with latency.span('render'):
                reply = limit_text(prefix + question)
            if voice:
                return await self._buttons(session, reply,
                                           [('Исправить текст', UiAction('voice_retry')),
                                            ('Отмена', UiAction('cancel'))], group=group)
            return await self.send(reply, menu=True)
        if data['status'] == 'answer':
            if current == 'clarification':
                self._clear(session)
            if not answer:
                latency.mark('error')
            with latency.span('render'):
                reply = limit_text(prefix + (answer or 'Ответ не получен. Повторите запрос.'))
            return await self.send(reply)
        return await self._assistant_unavailable(text, voice, (data.get('error') or {}).get('code'))

    async def _assistant_unavailable(self, text, voice, code=None):
        latency.assistant_failure(code)
        latency.mark('timeout' if code == 'timeout' else 'error')
        explanations = {'no_key': 'Языковая модель пока не подключена.',
                        'model_unavailable': 'Выбранная языковая модель сейчас недоступна.',
                        'rate_limit': 'Языковая модель временно ограничила число запросов.',
                        'timeout': 'Языковая модель не успела ответить.'}
        message = (explanations.get(code, 'Ассистент сейчас недоступен.') +
                   ' Откройте «Задачи» или «Календарь» в меню либо повторите запрос позже.')
        if voice:
            message = f'Распознано: «{safe(text)}»\n\n' + message
        await self.send(limit_text(message), menu=True)

    async def _preview(self, session, actions, *, transcript=None):
        try:
            intent = Intent.command(actions)
            operations = [action['operation'] for action in actions]
            lines = []
            target_due, target_title = None, None
            zone = None
            if any(set(action.get('data') or {}) & {'due_at', 'start_at', 'end_at', 'started_at', 'ended_at',
                                                    'deferred_until', 'items', 'entries'} or
                   action.get('operation') in {'stop_timer', 'cancel_timer', 'update_activity', 'cancel_activity',
                                              'update_availability'} for action in actions):
                _, zone = await self._local_day(session)
            for action in actions:
                section, target_title, target_due = await self._action_lines(session, action, zone)
                with latency.span('render'):
                    lines.append('\n'.join(section))
        except MenuInputError:
            raise
        except (KeyError, ValueError):
            latency.mark('error')
            return await self.send('LifeOS не смог показать все детали действия. Уточните запрос или используйте меню.',
                                   menu=True)
        self._clear(session)
        group = uuid4().hex
        self.interaction.set('preview', {'actions': actions, 'target_due': target_due, 'request_id': intent.request_id,
                                         'target_title': target_title, 'zone': zone}, group)
        with latency.span('render'):
            label = ACTIONS[operations[0]][1] if len(operations) == 1 else 'Подтвердить действия'
            prefix = f'Распознано: «{safe(transcript)}»\n\n' if transcript else ''
            card = prefix + '\n\n'.join(lines)
        latency.mark('preview')
        await self._buttons(session, card, [
            (label, intent), ('Изменить', UiAction('edit_confirmation', group)), ('Отменить', UiAction('cancel')),
        ], group=group)

    async def _action_lines(self, session, action, zone):
        operation = action['operation']
        heading = ACTIONS[operation][0]
        data = dict(action.get('data') or {})
        target_title, target_due = None, None
        if operation in {'update_draft_plan', 'propose_plan_revision'}:
            day, revision = _date(action['local_date']), _id(str(action['revision']))
            heading += f' на {show_date(day)} · редакция {revision}'
            if action.get('mode') == 'adaptation':
                heading += ' · пересчитать расписание'
            response = await self._read(session, f'/api/plans/{day}/revisions/{revision}')
            if response.json()['id'] != action['target_id'] or response.headers.get('etag') != action.get('if_match'):
                raise MenuInputError('Редакция плана изменилась. Откройте её снова.')
            items = data.pop('items', None)
            slots = []
            if items is not None:
                for item in items:
                    task = (await self._read(session, f"/api/tasks/{item['task_id']}")).json()
                    start = _clock_time(item.get('scheduled_start'), zone or UTC)
                    end = _clock_time(item.get('scheduled_end'), zone or UTC)
                    slot = f'{start}–{end}' if item.get('scheduled_start') else start
                    slots.append(f'{slot} · {safe(task["title"])}')
                if not slots:
                    slots.append('План без задач.')
            return [heading, *slots], None, None
        if action.get('target_id'):
            path = ('/api/activity-timer' if operation in {'stop_timer', 'cancel_timer'} else
                    f"/api/{_PREVIEW_TARGETS[operation]}/{action['target_id']}")
            response = await self._read(session, path)
            if response.headers.get('etag') != action.get('if_match'):
                if operation != 'stop_timer':
                    raise MenuInputError('Запись уже изменилась. Откройте её снова для нового превью.')
            target = response.json()
            if not target or target['id'] != action['target_id']:
                raise MenuInputError('Запись уже изменилась. Откройте её снова для нового превью.')
            target_title = target.get('title')
            if not target_title:
                stamp = target.get('started_at') or target.get('start_at') or target.get('local_date')
                reference = show_date(stamp, zone) if stamp else 'без даты'
                if target.get('task_id'):
                    task = (await self._read(session, f"/api/tasks/{target['task_id']}")).json()
                    reference = f'{task["title"]} · {reference}'
                target_title = reference
            heading += f' «{safe(target_title)}»'
            target_due = target.get('due_at') or target.get('due_date')
        for key in ('reason', 'local_date'):
            if key in action:
                data[key] = action[key]
        section = [heading, *await self._display_fields(session, data, zone)]
        if operation == 'create_task' and not data.get('due_at') and not data.get('due_date'):
            section.append('Без срока')
        return section, target_title, target_due

    async def _display_fields(self, session, values, zone):
        data = dict(values)
        for field, collection in {'category_id': 'categories', 'goal_id': 'goals', 'project_id': 'projects',
                                  'task_id': 'tasks', 'learning_topic_id': 'learning/topics',
                                  'parent_id': 'learning/topics', 'roadmap_id': 'learning/roadmaps'}.items():
            if data.get(field) is not None:
                link = (await self._read(session, f'/api/{collection}/{data[field]}')).json()
                data[field] = link['title']
        for field, collection in {'linked_task_ids': 'tasks', 'linked_note_ids': 'notes'}.items():
            if data.get(field):
                titles = []
                for identifier in data[field]:
                    link = (await self._read(session, f'/api/{collection}/{identifier}')).json()
                    titles.append(link['title'])
                data[field] = titles
        if data.get('linked_document_ids'):
            identifiers = data['linked_document_ids']
            pending = set(identifiers)
            names = {}
            offset = 0
            while pending:
                page = (await self._read(session, '/api/documents', params={'limit': 200, 'offset': offset})).json()
                names.update((document['id'], document['title']) for document in page if document['id'] in pending)
                pending.difference_update(names)
                if len(page) < 200:
                    break
                offset += 200
            data['linked_document_ids'] = [names[identifier] for identifier in identifiers]
        if data.get('review_task'):
            data['review_task'] = ' · '.join(await self._display_fields(session, data['review_task'], zone))
        with latency.span('render'):
            return details(data, zone)

    async def _buttons(self, session, text, actions, *, group=None):
        if length(text) > 3800:
            latency.mark('error')
            return await self.send('Карточка получилась слишком длинной. Уточните запрос или откройте раздел в LifeOS.',
                                   menu=True)
        buttons = []
        if group is None and all(isinstance(action, UiAction) for _, action in actions):
            self._clear(session)
            group = uuid4().hex
            self.interaction.set('navigation', group=group)
        for label, action in actions:
            issue = session.issue_ui if isinstance(action, UiAction) else session.issue
            token = issue(action, group=group) if group is not None else issue(action)
            buttons.append((label, token))
        message_id = await self.send(text, buttons=buttons)
        if message_id is not None:
            for _, token in buttons:
                session.bind(token, message_id)
