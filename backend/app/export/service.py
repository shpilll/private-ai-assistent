"""Bounded read projections of owner business data."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, column, func, literal, null, or_, select, true, union_all
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from app.activity.models import Activity
from app.db.models import Task, TaskStatusHistory
from app.learning.models import LearningRecord, LearningRoadmap, LearningTopic
from app.planning.models import DailyPlan
from app.scheduling.calendar import day_window
from app.scheduling.models import Availability, Event, SchedulingSettings


def owner_zone(session: Session) -> ZoneInfo:
    zone = session.scalar(select(SchedulingSettings.timezone).where(SchedulingSettings.id == 1))
    return ZoneInfo(zone or 'UTC')


def _bounded_text(field):
    # Omit an oversized value in full so its prefix cannot expose part of a credential.
    too_long = func.length(field) > 4000
    return (case((~too_long, field)).label(field.key),
            func.coalesce(too_long, False).label(f'{field.key}_omitted'))


def _within(field, start, end):
    return and_(field >= start, field < end)


def _overlap(start_field, end_field, start, end):
    return and_(start_field < end,
                or_(end_field > start, and_(end_field.is_(None), start_field >= start)))


def _tasks(start_date, end_date, start, end):
    query = select(
        Task.id, Task.title, *_bounded_text(Task.description), Task.category_id, Task.project_id,
        Task.goal_id, Task.status, Task.priority, Task.due_date, Task.due_at, Task.estimated_minutes,
        Task.completed_at, Task.deferred_until, *_bounded_text(Task.waiting_reason), Task.source,
        Task.created_at, Task.updated_at,
    ).order_by(Task.id)
    if start_date is None:
        return query
    completed = select(TaskStatusHistory.id).where(
        TaskStatusHistory.task_id == Task.id, TaskStatusHistory.to_status == 'done',
        _within(TaskStatusHistory.changed_at, start, end),
    ).exists()
    return query.where(or_(
        _within(Task.created_at, start, end), _within(Task.completed_at, start, end), completed,
        _within(Task.due_at, start, end), and_(Task.due_at.is_(None), Task.due_date.between(start_date, end_date)),
    ))


def _calendar(_, __, start, end):
    events = select(
        literal('event').label('kind'), Event.id, Event.start_at, Event.end_at,
        Event.title, *_bounded_text(Event.description), Event.status, Event.source, Event.category_id,
        null().label('state'), null().label('local_date'), null().label('timezone'),
    ).where(_overlap(Event.start_at, Event.end_at, start, end))
    availability = select(
        literal('availability'), Availability.id, Availability.start_at, Availability.end_at,
        null(), null(), literal(False), null(), null(), null(),
        Availability.state, Availability.local_date, Availability.timezone,
    ).where(_overlap(Availability.start_at, Availability.end_at, start, end))
    rows = union_all(events, availability).subquery()
    return select(rows).order_by(rows.c.start_at, rows.c.kind.desc(), rows.c.id)


def _plan_value(item, key, kind, max_length):
    value = item[key]
    return case((and_(func.jsonb_typeof(value) == kind, func.length(value.astext) <= max_length), value)).label(key)


def _plans(start_date, end_date, *_):
    content = DailyPlan.content['items']
    array = case((func.jsonb_typeof(content) == 'array', content), else_=literal([], type_=JSONB))
    items = func.jsonb_array_elements(array).table_valued(
        column('item', JSONB), with_ordinality='item_position',
    ).render_derived().lateral()
    return select(
        DailyPlan.id.label('plan_id'), DailyPlan.local_date, DailyPlan.timezone, DailyPlan.revision,
        DailyPlan.status.label('plan_status'), DailyPlan.base_active_revision, DailyPlan.created_at,
        DailyPlan.approved_at, DailyPlan.closed_at, items.c.item_position,
        _plan_value(items.c.item, 'task_id', 'number', 10),
        _plan_value(items.c.item, 'title', 'string', 200),
        _plan_value(items.c.item, 'status', 'string', 16),
        _plan_value(items.c.item, 'estimated_minutes', 'number', 10),
        _plan_value(items.c.item, 'due_date', 'string', 10),
        _plan_value(items.c.item, 'due_at', 'string', 32),
        _plan_value(items.c.item, 'scheduled_start', 'string', 32),
        _plan_value(items.c.item, 'scheduled_end', 'string', 32),
        _plan_value(items.c.item, 'placement', 'string', 32),
    ).select_from(DailyPlan).outerjoin(items, true()).where(
        DailyPlan.local_date.between(start_date, end_date),
    ).order_by(DailyPlan.local_date, DailyPlan.revision, items.c.item_position)


def _activity(start_date, end_date, start, end):
    return select(
        Activity.id, Activity.task_id, Activity.category_id, Activity.learning_topic_id,
        Activity.source, Activity.state, Activity.started_at, Activity.ended_at, Activity.local_date,
        Activity.duration_seconds, Activity.outcome, Activity.comment, Activity.created_at, Activity.updated_at,
    ).where(or_(
        _overlap(Activity.started_at, Activity.ended_at, start, end),
        Activity.local_date.between(start_date, end_date),
        and_(Activity.started_at.is_(None), Activity.local_date.is_(None), _within(Activity.created_at, start, end)),
    )).order_by(Activity.id)


def _learning(start_date, end_date, *_):
    return select(
        LearningRecord.id, LearningRecord.topic_id, LearningTopic.title.label('topic_title'),
        LearningRoadmap.id.label('roadmap_id'), LearningRoadmap.title.label('roadmap_title'),
        LearningRecord.kind, LearningRecord.local_date, LearningRecord.previous_status, LearningRecord.status,
        LearningRecord.result, LearningRecord.gaps, LearningRecord.comment, LearningRecord.review_instructions,
        LearningRecord.next_review_on, LearningRecord.review_task_id, LearningRecord.created_at,
    ).join(LearningTopic, LearningRecord.topic_id == LearningTopic.id).join(
        LearningRoadmap, LearningTopic.roadmap_id == LearningRoadmap.id,
    ).where(LearningRecord.local_date.between(start_date, end_date)).order_by(
        LearningRecord.local_date, LearningRecord.id,
    )


COLLECTIONS = {
    'tasks': _tasks, 'calendar': _calendar, 'plans': _plans, 'activity': _activity, 'learning': _learning,
}


def _encode(value):
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat().replace('+00:00', 'Z')
    if isinstance(value, date):
        return value.isoformat()
    return value


def collection_page(session, dataset, days, zone, *, limit, offset):
    start_date = end_date = start_at = end_at = None
    if days:
        start_date, end_date = days[0], days[-1]
        if dataset in {'tasks', 'activity', 'calendar'}:
            windows = [day_window(day, zone) for day in days]
            start_at, end_at = windows[0].start_at, windows[-1].end_at
    query = COLLECTIONS[dataset](start_date, end_date, start_at, end_at)
    rows = session.execute(query.limit(limit + 1).offset(offset)).mappings().all()
    has_more = len(rows) > limit
    return query.selected_columns.keys(), [
        {key: _encode(value) for key, value in row.items()} for row in rows[:limit]
    ], has_more
