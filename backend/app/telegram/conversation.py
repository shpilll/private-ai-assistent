"""Short-lived Telegram interaction state and unambiguous owner-local dates."""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
import re
from time import monotonic


_WEEKDAYS = ('понедельник', 'вторник', 'среду', 'четверг', 'пятницу', 'субботу', 'воскресенье')
_MONTHS = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа',
           'сентября', 'октября', 'ноября', 'декабря')
_NAMED_DATE = rf'\d{{1,2}}\s+(?:{"|".join(_MONTHS)})(?:\s+\d{{4}})?'
_DAY = (r'сегодня|завтра|послезавтра|' + '|'.join(_WEEKDAYS) +
        rf'|\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}\.\d{{1,2}}(?:\.\d{{4}})?|{_NAMED_DATE}')
_HOURS = {word: number for number, forms in enumerate(
    ('ноль нулю', 'один часу', 'два двум', 'три трём трем', 'четыре четырём четырем',
     'пять пяти', 'шесть шести', 'семь семи', 'восемь восьми', 'девять девяти', 'десять десяти',
     'одиннадцать одиннадцати', 'двенадцать двенадцати')) for word in forms.split()}
# Keep the spoken unit tied to a time of day so a duration is not a deadline.
_HOUR = (rf'(?P<hour>\d{{1,2}}|{"|".join(_HOURS)})(?:[:.](?P<minute>\d{{2}}))?'
         r'(?:\s+(?:час(?:а|ов)?\s+)?(?P<period>утра|дня|вечера|ночи))?')
_LEAD_IN = re.compile(r'^давай[,\s]+', re.IGNORECASE)
_REQUEST = re.compile(
    r'^(?:пожалуйста[,\s]+)?(?:создай|добавь|запиши|поставь|покажи|выведи|напомни|запланируй|скажи|найди)'
    r'\s+(.+)',
    re.IGNORECASE,
)
DATE_TEXT = re.compile(rf'(?:(?:в|на)\s+)?(?P<day>{_DAY})(?:\s+(?:(?:в|к)\s+)?{_HOUR})?', re.IGNORECASE)
TASK_TEXT = re.compile(r'^(?:добавь|создай|запиши)\s+задачу\s+(.+)$', re.IGNORECASE)
_VOICE_TASK = re.compile(
    r'(?:добавь|создай|создаю|создая|создать|запиши)\s+задач(?P<ending>[уи])(?:\s*[:,]\s*|\s+)(?P<body>.+)', re.IGNORECASE,
)
# Match only a trailing spoken deadline. Keep pauses and split words elsewhere in the title.
_VOICE_RELATIVE = re.compile(
    r'(?<!\S)(?:(?:на|в)\s+|^но\s+(?=после\s+завтра\b))?'
    r'(?P<day>сегодня|завтра|после\s*завтра)'
    rf'(?:(?:\s*,\s*|\s+)(?:(?:в|к)\s+)?(?:{_HOUR}|'
    # STT can merge the preposition and hour into "всеми". Never infer a number from it.
    r'(?P<unclear>всеми|[а-яё]+\s+(?:утра|дня|вечера|ночи))))?$',
    re.IGNORECASE,
)
_INFINITIVE = re.compile(r'[а-яё]+(?:ть|ти|чь)(?:ся|сь)?', re.IGNORECASE)
_LIST_BREAK = re.compile(r'[,;:!?./\n]|\b(?:и|или|а|затем|потом|также|ещё|еще)\b', re.IGNORECASE)
TASK_DATE = re.compile(rf'(?<!\S)(?:(?:в|на)\s+)?(?:{_DAY})(?:\s+(?:(?:в|к)\s+)?{_HOUR})?$', re.IGNORECASE)
MOVE = re.compile(r'^(?:перенеси\s+(?:(?:е[её]|задачу|срок)\s+)?(?:на\s+)?|на\s+)(.+)$', re.IGNORECASE)
TODAY_TASKS = re.compile(
    r'(?:(?:какие|покажи|покажите|назови|выведи)\s+(?:у меня\s+|мои\s+)?'
    r'(?:задачи\s+(?:на\s+)?сегодня|(?:на\s+)?сегодня\s+задачи)|задачи на сегодня)',
    re.IGNORECASE,
)


def dated_task(text: str, *, voice: bool) -> tuple[str | None, str] | None:
    """Return a task's optional title and explicit deadline, or None for other requests."""
    candidate = _LEAD_IN.sub('', text.strip().rstrip('?!.,'))
    spoken = _VOICE_TASK.fullmatch(candidate) if voice and '?' not in text else None
    if spoken:
        # Restore a clipped evening marker only at the end of a spoken task.
        # The deadline grammar still requires a day and an hour.
        request = re.sub(r'\bвечер$', 'вечера', spoken['body'], flags=re.IGNORECASE)
    elif match := TASK_TEXT.fullmatch(candidate):
        request = match[1]
    else:
        return None
    when = _VOICE_RELATIVE.search(request) if spoken else None
    if not when:
        when = TASK_DATE.search(request)
    if not when:
        return None
    title = request[:when.start()].strip()
    if spoken:
        title = title.removesuffix(',').rstrip()
    title = title.strip('«»"')
    if spoken and spoken['ending'].casefold() == 'и':
        # A plural noun may be a recognition error. Only preview a single clear action.
        words = title.split()
        if (len(words) < 2 or not _INFINITIVE.fullmatch(words[0]) or _LIST_BREAK.search(title)
                or any(_INFINITIVE.fullmatch(word) for word in words[1:])):
            return None
    return title or None, when[0]


def is_new_request(text: str) -> bool:
    candidate = _LEAD_IN.sub('', text.strip().rstrip('?!.,'))
    if TODAY_TASKS.fullmatch(candidate):
        return True
    match = _REQUEST.fullmatch(candidate)
    if not match:
        return False
    # A short imperative can still answer the previous date/time question.
    rest = re.sub(r'^(?:за|на|в|к)\s+', '', match[1], flags=re.IGNORECASE)
    return not (rest.casefold() == 'вчера' or DATE_TEXT.fullmatch(rest) or re.fullmatch(_HOUR, rest, re.IGNORECASE))


@dataclass
class Interaction:
    """One conversation for the configured private owner, with no disk storage."""

    kind: str = ''
    data: dict = field(default_factory=dict)
    group: str | None = None
    expires: float = 0.0
    pending_day: date | None = None

    def set(self, kind, data=None, group=None):
        self.kind, self.data, self.group = kind, data or {}, group
        self.pending_day = None
        self.expires = monotonic() + 600

    def clear(self):
        self.kind, self.data, self.group, self.expires = '', {}, None, 0.0
        self.pending_day = None

    def active(self):
        if self.expires <= monotonic():
            self.clear()
        return self.kind


def _day_value(value, today):
    value = value.lower()
    if value in ('сегодня', 'завтра', 'послезавтра'):
        return today + timedelta(days=('сегодня', 'завтра', 'послезавтра').index(value))
    if value in _WEEKDAYS:
        return today + timedelta(days=(_WEEKDAYS.index(value) - today.weekday()) % 7)
    if '.' in value:
        parts = [int(part) for part in value.split('.')]
        return _calendar_date(today, parts[0], parts[1], parts[2:])
    if ' ' in value:
        day, month, *year = value.split()
        return _calendar_date(today, int(day), _MONTHS.index(month) + 1, [int(y) for y in year])
    return date.fromisoformat(value)


def _calendar_date(today, day, month, year):
    proposed = date(year[0] if year else today.year, month, day)
    if not year and proposed < today:
        proposed = proposed.replace(year=today.year + 1)
    return proposed


def _local_time(match, day, zone, *, voice):
    raw_hour = match['hour'].lower()
    hour = int(raw_hour) if raw_hour.isdecimal() else _HOURS[raw_hour]
    period = match['period'].lower() if match['period'] else None
    if period and not 1 <= hour <= 12:
        raise ValueError('Укажите время в 24-часовом формате, например 18:30.')
    if period in ('дня', 'вечера'):
        hour = hour % 12 + 12
    elif period == 'ночи' and hour not in {1, 2, 3, 4, 5, 12}:
        raise ValueError('Уточните ночное время в 24-часовом формате, например 23:00.')
    elif period in ('утра', 'ночи'):
        hour %= 12
    try:
        naive = datetime.combine(day, time(hour, int(match['minute'] or 0)))
    except ValueError:
        raise ValueError('Укажите существующее время от 00:00 до 23:59.') from None
    if voice and not period and not raw_hour.startswith('0') and 1 <= hour <= 11:
        raise AmbiguousHour(day, hour, naive.minute)
    alternatives = [naive.replace(tzinfo=zone, fold=fold) for fold in (0, 1)]
    if alternatives[0].utcoffset() != alternatives[1].utcoffset():
        raise ValueError('Это местное время неоднозначно или отсутствует из-за перевода часов. Укажите другое время.')
    return alternatives[0].isoformat()


class AmbiguousHour(ValueError):
    def __init__(self, day, hour=None, minute=0):
        self.day = day
        if hour is None:
            super().__init__(f'Уточните время на {day:%d.%m}. Напишите часы и минуты в формате ЧЧ:ММ.')
        else:
            super().__init__(f'Уточните время на {day:%d.%m}: {hour:02}:{minute:02} или {hour + 12:02}:{minute:02}?')


def deadline(text, today, zone, *, existing_day=None, pending_day=None, voice=False):
    """Resolve an exact supported date or a time on the reviewed draft's date."""
    candidate = _LEAD_IN.sub('', text.strip().rstrip('?!.,'))
    candidate = re.sub(r'^поставь\s+(?:на\s+)?', '', candidate, flags=re.IGNORECASE)
    clock = re.fullmatch(rf'(?:в\s+)?{_HOUR}', candidate, re.IGNORECASE)
    spoken = _VOICE_RELATIVE.fullmatch(candidate) if voice else None
    if pending_day is not None and clock:
        match, day = clock, pending_day
    elif match := spoken or DATE_TEXT.fullmatch(candidate):
        try:
            day = _day_value(''.join(match['day'].split()) if spoken else match['day'], today)
        except ValueError:
            raise ValueError('Укажите существующую дату с годом, например 2027-01-05.') from None
        if spoken and spoken['unclear']:
            raise AmbiguousHour(day)
        if match['hour'] is None:
            return {'due_date': day.isoformat()}
    elif existing_day is not None and clock:
        match, day = clock, existing_day
    else:
        raise ValueError('Укажите дату и, при необходимости, время. Например, «завтра в 08:00».')
    if zone is None:
        raise ValueError('Для срока со временем задайте часовой пояс в настройках календаря.')
    return {'due_at': _local_time(match, day, zone, voice=voice)}


def local_date(value, zone):
    if len(value) == 10:
        return date.fromisoformat(value)
    return datetime.fromisoformat(value).astimezone(zone or UTC).date()
