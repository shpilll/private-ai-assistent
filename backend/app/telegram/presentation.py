"""Russian labels for Telegram task, calendar and reviewed action details."""

from datetime import date, datetime
from unicodedata import category


_MONTHS = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа',
           'сентября', 'октября', 'ноября', 'декабря')
_DAYS = ('понедельник', 'вторник', 'среда', 'четверг', 'пятница', 'суббота', 'воскресенье')
STATUS = {'todo': 'к выполнению', 'inbox': 'во входящих', 'in_progress': 'в работе', 'waiting': 'ожидает',
          'deferred': 'отложена', 'done': 'выполнена', 'cancelled': 'отменена', 'scheduled': 'запланировано',
          'draft': 'черновик', 'active': 'активно', 'archived': 'в архиве', 'not_started': 'не начато',
          'mastered': 'освоено', 'needs_review': 'нужно повторить'}
PRIORITY = {'low': 'низкий', 'normal': 'обычный', 'high': 'высокий', 'critical': 'критический'}
ACTIONS = {
    'create_task': ('Новая задача', 'Создать', 'Задача создана'),
    'update_task': ('Изменение задачи', 'Сохранить', 'Задача обновлена'),
    'complete_task': ('Завершение задачи', 'Завершить', 'Задача завершена'),
    'create_event': ('Новое событие', 'Создать', 'Событие создано'),
    'update_event': ('Изменение события', 'Сохранить', 'Событие обновлено'),
    'set_availability': ('Часы доступности', 'Сохранить', 'Доступность сохранена'),
    'update_availability': ('Изменение доступности', 'Сохранить', 'Доступность обновлена'),
    'propose_task': ('Задача на согласование', 'Предложить', 'Задача передана на согласование'),
    'propose_task_deletion': ('Предложение удалить задачу', 'Предложить', 'Запрос передан на согласование'),
    'save_note': ('Новая заметка', 'Сохранить', 'Заметка сохранена'),
    'update_note': ('Изменение заметки', 'Сохранить', 'Заметка обновлена'),
    'save_memory': ('Сохранение в память', 'Сохранить', 'Запись сохранена'),
    'update_memory': ('Изменение записи в памяти', 'Сохранить', 'Запись обновлена'),
    'create_goal': ('Новая цель', 'Создать', 'Цель создана'),
    'create_project': ('Новый проект', 'Создать', 'Проект создан'),
    'update_project': ('Изменение проекта', 'Сохранить', 'Проект обновлён'),
    'create_activity': ('Запись активности', 'Сохранить', 'Активность записана'),
    'update_activity': ('Изменение активности', 'Сохранить', 'Активность обновлена'),
    'cancel_activity': ('Отмена активности', 'Отменить запись', 'Активность отменена'),
    'start_timer': ('Запуск таймера', 'Запустить', 'Таймер запущен'),
    'stop_timer': ('Остановка таймера', 'Остановить', 'Таймер остановлен'),
    'cancel_timer': ('Отмена таймера', 'Отменить таймер', 'Таймер отменён'),
    'complete_task_with_activity': ('Завершение задачи с учётом времени', 'Завершить', 'Задача завершена'),
    'generate_daily_plan': ('Черновик плана дня', 'Подготовить', 'Черновик подготовлен'),
    'update_draft_plan': ('Изменение черновика плана', 'Сохранить', 'Черновик обновлён'),
    'propose_plan_revision': ('Редакция плана на согласование', 'Предложить', 'Изменение передано на согласование'),
    'update_goal': ('Изменение цели на согласование', 'Предложить', 'Изменение передано на согласование'),
    'propose_memory_deletion': ('Предложение удалить запись из памяти', 'Предложить', 'Запрос передан на согласование'),
    'create_learning_roadmap': ('Новая программа обучения', 'Создать', 'Программа создана'),
    'update_learning_roadmap': ('Изменение программы обучения', 'Сохранить', 'Программа обновлена'),
    'archive_learning_roadmap': ('Архивация программы обучения', 'Архивировать', 'Программа архивирована'),
    'create_learning_topic': ('Новая тема обучения', 'Создать', 'Тема создана'),
    'update_learning_topic': ('Изменение темы обучения', 'Сохранить', 'Тема обновлена'),
    'archive_learning_topic': ('Архивация темы обучения', 'Архивировать', 'Тема архивирована'),
    'record_learning': ('Запись об обучении', 'Сохранить', 'Запись об обучении добавлена'),
    'create_review_task': ('Задача на повторение', 'Сохранить', 'Задача на повторение сохранена'),
}
_FIELD = {
    'title': 'Название', 'description': 'Описание', 'status': 'Статус', 'priority': 'Приоритет',
    'category_id': 'Направление', 'goal_id': 'Цель', 'project_id': 'Проект', 'task_id': 'Задача',
    'due_date': 'Срок', 'due_at': 'Срок', 'start_at': 'Начало', 'end_at': 'Окончание',
    'estimated_minutes': 'Оценка в минутах', 'waiting_reason': 'Причина ожидания',
    'deferred_until': 'Отложено до', 'reason': 'Причина', 'local_date': 'Дата', 'target_date': 'Целевая дата',
    'body': 'Текст', 'content': 'Содержание', 'fact': 'Факт', 'source': 'Источник', 'tag': 'Метка',
    'success_criteria': 'Критерии успеха', 'duration_minutes': 'Минут', 'duration_seconds': 'Секунд',
    'started_at': 'Начало', 'ended_at': 'Окончание', 'kind': 'Вид', 'note': 'Комментарий', 'url': 'Ссылка',
    'state': 'Состояние', 'entries': 'Интервалы', 'outcome': 'Результат', 'comment': 'Комментарий',
    'learning_goal': 'Цель обучения', 'learning_topic_id': 'Тема обучения', 'roadmap_id': 'Программа',
    'parent_id': 'Родительская тема', 'position': 'Позиция', 'archived': 'В архиве',
    'next_review_on': 'Следующее повторение', 'linked_task_ids': 'Связанные задачи',
    'linked_note_ids': 'Связанные заметки', 'linked_document_ids': 'Связанные документы',
    'result': 'Результат', 'gaps': 'Пробелы', 'review_instructions': 'Как повторить', 'review_task': 'Задача на повторение',
}
_DATES = {'due_date', 'due_at', 'start_at', 'end_at', 'deferred_until', 'local_date', 'target_date',
          'started_at', 'ended_at', 'next_review_on'}
_STATES = {'free': 'свободно', 'busy': 'занято', 'unknown': 'неизвестно'}
_KINDS = {'study': 'изучение', 'review': 'повторение', 'fact': 'факт', 'preference': 'предпочтение',
          'observation': 'наблюдение', 'reference': 'ссылка', 'note': 'заметка'}


def safe(value):
    return ''.join(f'\\u{ord(char):04x}' if category(char) in {'Cc', 'Cf', 'Cs', 'Zl', 'Zp'} else char
                   for char in str(value))


def show_date(value, zone=None, *, weekday=False):
    if not value:
        return 'без срока'
    if len(value) == 10:
        day, clock = date.fromisoformat(value), ''
    else:
        instant = datetime.fromisoformat(value)
        if zone is not None:
            instant = instant.astimezone(zone)
        day, clock = instant.date(), f', {instant:%H:%M}'
        if zone is None:
            clock += f' ({instant.tzname()})'
    prefix = f'{_DAYS[day.weekday()]}, ' if weekday else ''
    return f'{prefix}{day.day} {_MONTHS[day.month - 1]} {day.year}{clock}'


def task_text(row, zone):
    status = STATUS.get(row.get('status'), row.get('status', ''))
    priority = PRIORITY.get(row.get('priority'), row.get('priority', 'normal'))
    due = row.get('due_at') or row.get('due_date')
    return f'«{safe(row["title"])}» · {safe(status)} · приоритет {safe(priority)} · {show_date(due, zone)}'


def details(values, zone):
    lines = []
    for field, value in values.items():
        if field in ('due_date', 'due_at') and value is None and (values.get('due_date') or values.get('due_at')):
            continue
        if field in _DATES:
            value = show_date(value, zone, weekday=True)
        elif value is None:
            value = 'убрать'
        elif field == 'status':
            value = STATUS.get(value, value)
        elif field == 'priority':
            value = PRIORITY.get(value, value)
        elif field == 'state':
            value = _STATES.get(value, value)
        elif field == 'kind':
            value = _KINDS.get(value, value)
        elif type(value) is bool:
            value = 'да' if value else 'нет'
        if field not in _FIELD:
            raise ValueError('Некоторые поля действия требуют просмотра в LifeOS.')
        if isinstance(value, dict):
            lines.append(f'{_FIELD[field]}')
            lines.extend(f'  {part}' for part in details(value, zone))
            continue
        if isinstance(value, list):
            lines.append(f'{_FIELD[field]}' if value else f'{_FIELD[field]}: нет')
            for entry in value:
                rendered = ' · '.join(details(entry, zone)) if isinstance(entry, dict) else safe(entry)
                lines.append(f'  {rendered}')
            continue
        lines.append(f'{_FIELD[field]}: {safe(value)}')
    return lines
