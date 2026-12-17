"""Read-only tracker aggregates for authorized callers."""

from datetime import date
from zoneinfo import ZoneInfo

from pydantic import BaseModel
from sqlalchemy import Date, DateTime, and_, case, column, extract, func, or_, select, values
from sqlalchemy.orm import Session

from app.activity.models import Activity
from app.db.models import Task
from app.knowledge.service import acquire_core_lock
from app.learning.models import LearningRoadmap, LearningTopic
from app.learning.schemas import TopicStatus
from app.scheduling.calendar import day_window, local_dates
from app.scheduling.models import SchedulingSettings


GROUP_LIMIT = 50


class ActivityTotals(BaseModel):
    elapsed_seconds: int | None
    record_count: int
    unknown_duration_count: int


class ActivityDay(ActivityTotals):
    local_date: date


class ActivityGroup(ActivityTotals):
    id: int | None


class ActivityGroups(BaseModel):
    items: list[ActivityGroup]
    total_groups: int


class ActivitySummary(ActivityTotals):
    timezone: str
    start_date: date
    end_date: date
    completed_task_count: int
    days: list[ActivityDay]
    groups: dict[str, ActivityGroups]


class LearningProgress(BaseModel):
    total_topics: int
    status_counts: dict[TopicStatus, int]


def _totals(slices):
    return (
        func.sum(slices.c.elapsed_seconds).label('elapsed_seconds'),
        func.count(func.distinct(slices.c.id)).label('record_count'),
        func.count(slices.c.id).filter(slices.c.elapsed_seconds.is_(None)).label('unknown_duration_count'),
    )


def _activity_slices(days, *, task_id, category_id, topic_id):
    start, end = days.c.start_at, days.c.end_at
    exact_seconds = extract(
        'epoch', func.least(Activity.ended_at, end) - func.greatest(Activity.started_at, start),
    )
    return (
        select(
            days.c.local_date, Activity.id, Activity.task_id, Activity.category_id, Activity.learning_topic_id,
            case((Activity.started_at.is_not(None), exact_seconds), else_=Activity.duration_seconds)
            .label('elapsed_seconds'),
        )
        .select_from(days)
        .join(Activity, or_(
            and_(Activity.started_at < end, Activity.ended_at > start),
            Activity.local_date == days.c.local_date,
            and_(Activity.started_at.is_(None), Activity.local_date.is_(None),
                 Activity.created_at >= start, Activity.created_at < end),
        ))
        .where(
            Activity.state == 'recorded',
            *(field == value for field, value in (
                (Activity.task_id, task_id), (Activity.category_id, category_id),
                (Activity.learning_topic_id, topic_id),
            ) if value is not None),
        )
        .cte('activity_slices')
    )


def _groups(session, slices, field):
    group_id = field.label('id')
    # The window count is applied after grouping and before limiting.
    query = (
        select(group_id, *_totals(slices), func.count().over().label('total_groups'))
        .group_by(field).order_by(field.asc().nulls_first()).limit(GROUP_LIMIT)
    )
    rows = session.execute(query).mappings().all()
    return ActivityGroups(
        items=[ActivityGroup.model_validate(row) for row in rows],
        total_groups=rows[0]['total_groups'] if rows else 0,
    )


def activity_summary(
    session: Session, *, start_date: date, end_date: date,
    task_id: int | None = None, category_id: int | None = None, topic_id: int | None = None,
) -> ActivitySummary:
    """Summarize inclusive owner-local days under the shared core read lock."""
    local_days = local_dates(start_date, end_date)
    acquire_core_lock(session, shared=True)
    timezone = session.scalar(select(SchedulingSettings.timezone).where(SchedulingSettings.id == 1)) or 'UTC'
    zone = ZoneInfo(timezone)
    windows = [day_window(day, zone) for day in local_days]
    days = values(
        column('local_date', Date), column('start_at', DateTime(timezone=True)),
        column('end_at', DateTime(timezone=True)), name='day_windows',
    ).data([(day, window.start_at, window.end_at) for day, window in zip(local_days, windows, strict=True)])
    slices = _activity_slices(days, task_id=task_id, category_id=category_id, topic_id=topic_id)
    totals = session.execute(select(*_totals(slices))).mappings().one()
    daily = session.execute(
        select(slices.c.local_date, *_totals(slices)).group_by(slices.c.local_date),
    ).mappings()
    by_day = {row['local_date']: ActivityDay.model_validate(row) for row in daily}

    completions = select(func.count()).select_from(Task).where(
        Task.status == 'done',
        Task.completed_at >= windows[0].start_at, Task.completed_at < windows[-1].end_at,
    )
    if task_id is not None:
        completions = completions.where(Task.id == task_id)
    if category_id is not None:
        completions = completions.where(Task.category_id == category_id)
    if topic_id is not None:
        completions = completions.where(select(slices.c.id).where(slices.c.task_id == Task.id).exists())

    return ActivitySummary(
        **totals, timezone=timezone, start_date=start_date, end_date=end_date,
        completed_task_count=session.scalar(completions),
        days=[by_day.get(day) or ActivityDay(
            local_date=day, elapsed_seconds=None, record_count=0, unknown_duration_count=0,
        ) for day in local_days],
        groups={
            'category': _groups(session, slices, slices.c.category_id),
            'task': _groups(session, slices, slices.c.task_id),
            'topic': _groups(session, slices, slices.c.learning_topic_id),
        },
    )


def learning_progress(
    session: Session, *, roadmap_id: int | None = None, topic_id: int | None = None,
) -> LearningProgress:
    """Count current topic states on unarchived roadmaps, including drafts."""
    acquire_core_lock(session, shared=True)
    query = (
        select(LearningTopic.status, func.count()).join(LearningRoadmap)
        .where(LearningRoadmap.status != 'archived', LearningTopic.archived.is_(False))
        .group_by(LearningTopic.status)
    )
    if roadmap_id is not None:
        query = query.where(LearningTopic.roadmap_id == roadmap_id)
    if topic_id is not None:
        query = query.where(LearningTopic.id == topic_id)
    counts = dict.fromkeys(('not_started', 'in_progress', 'mastered', 'needs_review'), 0)
    counts.update(dict(session.execute(query).all()))
    return LearningProgress(total_topics=sum(counts.values()), status_counts=counts)
