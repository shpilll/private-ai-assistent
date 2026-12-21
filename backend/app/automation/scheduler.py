"""Discover current owner-local occurrences and time-bounded reminders."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import case, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.automation.models import AutomationJob
from app.automation.queue import enqueue_job, utc_instant
from app.automation.schemas import AutomationConfig
from app.automation.service import get_settings
from app.db.models import Task
from app.knowledge.service import acquire_core_lock
from app.learning.models import LearningRoadmap, LearningTopic
from app.planning.service import PlanService
from app.scheduling.models import Event, SchedulingSettings


DAILY_GRACE = timedelta(hours=2)
REMINDER_GRACE = timedelta(minutes=15)
DAILY_KINDS = ('morning', 'evening', 'weekly')
_SCAN_LIMIT = 200
_ENTITY_TYPES = {'deadline': 'task', 'event': 'event', 'review': 'learning_topic'}


@dataclass(frozen=True)
class Trigger:
    kind: str
    key: str
    due_at: datetime
    expires_at: datetime
    payload: dict


@dataclass(frozen=True)
class Schedule:
    config: AutomationConfig
    zone: ZoneInfo


def current_schedule(session: Session) -> Schedule | None:
    config = get_settings(session)
    if not config.enabled:
        return None
    zone = session.scalar(select(SchedulingSettings.timezone).where(SchedulingSettings.id == 1))
    return Schedule(config, ZoneInfo(zone)) if zone else None


def _local_minute(day: date, clock: str, zone: ZoneInfo) -> datetime | None:
    wall = datetime.combine(day, time.fromisoformat(clock))
    first = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
    return first if first.astimezone(zone).replace(tzinfo=None) == wall else None


def daily_trigger(kind: str, schedule: Schedule, now: datetime) -> Trigger | None:
    day = now.astimezone(schedule.zone).date()
    if kind == 'weekly' and schedule.config.weekly_weekday != day.weekday():
        return None
    clock = getattr(schedule.config, f'{kind}_time')
    if clock is None or (due := _local_minute(day, clock, schedule.zone)) is None:
        return None
    expires = due + DAILY_GRACE
    if due <= now < expires:
        return Trigger(kind, f'{kind}:{day}:{schedule.zone.key}:{clock}', due, expires, {'local_date': str(day)})
    return None


def adaptation_trigger(session: Session, schedule: Schedule, now: datetime) -> Trigger | None:
    if not schedule.config.adaptation_enabled:
        return None
    day = now.astimezone(schedule.zone).date()
    try:
        change = PlanService(session).adaptation_fingerprint(day)
    except HTTPException as error:
        if error.status_code not in (409, 422):
            raise
        return None
    if change is None:
        return None
    previous = session.execute(select(AutomationJob.id, AutomationJob.payload).where(
        AutomationJob.kind == 'adaptation', AutomationJob.state == 'done',
        AutomationJob.payload['local_date'].as_string() == str(day),
    ).order_by(AutomationJob.id.desc()).limit(1)).one_or_none()
    if previous is not None and previous.payload.get('fingerprint') == change:
        return None
    # A previously proposed conflict can recur after a different proposal supersedes it.
    # The committed predecessor distinguishes that recurrence from duplicate polls.
    key = f'adaptation:{day}:{change}'
    if previous is not None:
        key = f'{key}:{previous.id}'
    return Trigger('adaptation', key, now, now + DAILY_GRACE,
                   {'local_date': str(day), 'fingerprint': change})


def _lead(schedule: Schedule, kind: str) -> timedelta | None:
    minutes = getattr(schedule.config, f'{kind}_lead_minutes')
    return timedelta(minutes=minutes) if minutes is not None else None


def _reminder_queries(kind: str):
    """Keep instant and date-only targets distinct and query only active records."""
    if kind == 'deadline':
        active = Task.status.not_in(('done', 'cancelled'))
        targets = (
            (Task.id, Task.due_at, active, False),
            (Task.id, Task.due_date, active & Task.due_at.is_(None), True),
        )
    elif kind == 'event':
        targets = ((Event.id, Event.start_at, Event.status == 'scheduled', False),)
    else:
        active = LearningTopic.archived.is_(False) & (LearningRoadmap.status == 'active')
        targets = ((LearningTopic.id, LearningTopic.next_review_on, active, True),)

    for id_column, target, active, date_only in targets:
        result = select(id_column, target).where(active, target.is_not(None))
        if kind == 'review':
            result = result.join(LearningRoadmap, LearningRoadmap.id == LearningTopic.roadmap_id)
        yield result, id_column, target, date_only


def _utc_iso(timestamp):
    """Render a UTC wall timestamp like Python's datetime.isoformat()."""
    seconds = func.to_char(timestamp, 'YYYY-MM-DD"T"HH24:MI:SS')
    fraction = func.to_char(timestamp, 'US')
    return func.concat(seconds, case((fraction == '000000', ''), else_=func.concat('.', fraction)), '+00:00')


def _unseen_reminders(kind: str, start: datetime, end: datetime, lead: timedelta, schedule: Schedule):
    boundary_dates = {instant.astimezone(schedule.zone).date() for instant in (start, end)}
    for query, record_id, target, date_only in _reminder_queries(kind):
        prefix = func.concat(f'reminder:{kind}:', record_id, ':')
        if date_only:
            for day in sorted(boundary_dates):
                anchor = _local_minute(day, schedule.config.date_reminder_time, schedule.zone)
                if anchor is None or not start < anchor <= end:
                    continue
                key = func.concat(prefix, f'{day.isoformat()}:{(anchor - lead).isoformat()}')
                seen = select(AutomationJob.id).where(AutomationJob.key == key).exists()
                yield query.where(target == day, ~seen).order_by(record_id)
        else:
            utc_target = func.timezone('UTC', target)
            key = func.concat(prefix, _utc_iso(utc_target), ':', _utc_iso(utc_target - lead))
            seen = select(AutomationJob.id).where(AutomationJob.key == key).exists()
            yield query.where(target > start, target <= end, ~seen).order_by(target, record_id)


def _reminder(kind: str, record_id: int, target: date | datetime, schedule: Schedule,
              lead: timedelta, now: datetime) -> Trigger | None:
    if isinstance(target, datetime):
        instant = utc_instant(target)
        target_key = instant.isoformat()
    else:
        instant = _local_minute(target, schedule.config.date_reminder_time, schedule.zone)
        target_key = target.isoformat()
        if instant is None:
            return None
    due = instant - lead
    expires = due + REMINDER_GRACE
    if not due <= now < expires:
        return None
    reference = f'{kind}:{record_id}:{target_key}'
    return Trigger('reminder', f'reminder:{reference}:{due.isoformat()}', due, expires, {
        'reminder_kind': kind, 'entity_type': _ENTITY_TYPES[kind], 'entity_id': record_id,
        'reference': reference,
    })


def reminder_triggers(session: Session, schedule: Schedule, now: datetime):
    for kind in _ENTITY_TYPES:
        lead = _lead(schedule, kind)
        if lead is None:
            continue
        start, end = now + lead - REMINDER_GRACE, now + lead
        # Exclude exact occurrences already in the queue before consuming the scan budget.
        eligible = 0
        for statement in _unseen_reminders(kind, start, end, lead, schedule):
            for record_id, target in session.execute(statement.limit(_SCAN_LIMIT - eligible)):
                if trigger := _reminder(kind, record_id, target, schedule, lead, now):
                    yield trigger
                    eligible += 1
            if eligible == _SCAN_LIMIT:
                break


def current_reminder(session: Session, schedule: Schedule, payload: dict, now: datetime) -> Trigger | None:
    kind, record_id = payload.get('reminder_kind'), payload.get('entity_id')
    if kind not in _ENTITY_TYPES or type(record_id) is not int:
        return None
    if (lead := _lead(schedule, kind)) is not None:
        for statement, id_column, _, _ in _reminder_queries(kind):
            row = session.execute(statement.where(id_column == record_id)).one_or_none()
            if row is not None:
                return _reminder(kind, *row, schedule, lead, now)
    return None


def schedule_jobs(engine: Engine, *, now: datetime) -> None:
    now = utc_instant(now)
    with Session(engine) as session, session.begin():
        acquire_core_lock(session, shared=True)
        schedule = current_schedule(session)
        if schedule is None:
            return
        triggers = [daily_trigger(kind, schedule, now) for kind in DAILY_KINDS]
        triggers.append(adaptation_trigger(session, schedule, now))
        triggers.extend(reminder_triggers(session, schedule, now))

    # Claims take a job row lock before revalidating under the core lock.
    # Release the scan's core lock before touching any queue rows.
    with Session(engine) as session, session.begin():
        for trigger in sorted(filter(None, triggers), key=lambda candidate: candidate.key):
            enqueue_job(session, kind=trigger.kind, key=trigger.key, due_at=trigger.due_at,
                        expires_at=trigger.expires_at, payload=trigger.payload)
