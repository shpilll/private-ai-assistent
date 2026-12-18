"""Deterministic reports over recorded facts and approved plan revisions."""

from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import Date, and_, case, cast, func, or_, select, union
from sqlalchemy.orm import Session

from app.activity.analytics import activity_summary, learning_progress
from app.automation.service import get_settings
from app.db.models import Category, Goal, Project, Task, TaskStatusHistory
from app.learning.models import LearningRecord, LearningRoadmap, LearningTopic
from app.planning.models import DailyPlan
from app.scheduling.calendar import day_window, local_dates


OPEN = ('inbox', 'todo', 'in_progress', 'waiting', 'deferred')


def report_period(period, *, anchor=None, start_date=None, end_date=None):
    """Resolve a preset or explicit inclusive date range."""
    if period == 'custom':
        if anchor is not None or start_date is None or end_date is None:
            raise HTTPException(422, 'Supply start_date and end_date for a custom report')
    else:
        if anchor is None or start_date is not None or end_date is not None:
            raise HTTPException(422, 'Supply one anchor date for a preset report')
        try:
            if period == 'day':
                start_date = end_date = anchor
            elif period == 'week':
                start_date = anchor - timedelta(days=anchor.weekday())
                end_date = start_date + timedelta(days=6)
            elif period == 'month':
                start_date = anchor.replace(day=1)
                end_date = anchor.replace(day=monthrange(anchor.year, anchor.month)[1])
            else:
                raise HTTPException(422, 'Unknown report period')
        except OverflowError as error:
            raise HTTPException(422, 'Report date is outside the supported range') from error
    local_dates(start_date, end_date)
    return start_date, end_date


def _status_at(cutoff):
    history = select(TaskStatusHistory.to_status).where(
        TaskStatusHistory.task_id == Task.id, TaskStatusHistory.changed_at < cutoff,
    ).order_by(TaskStatusHistory.changed_at.desc(), TaskStatusHistory.id.desc()).limit(1).correlate(Task)
    initial = select(TaskStatusHistory.from_status).where(
        TaskStatusHistory.task_id == Task.id,
    ).order_by(TaskStatusHistory.changed_at, TaskStatusHistory.id).limit(1).correlate(Task)
    return func.coalesce(history.scalar_subquery(), initial.scalar_subquery(), Task.status)


def _exists_at(cutoff):
    return or_(Task.created_at.is_(None), Task.created_at < cutoff)


def _completion_facts():
    return union(
        select(TaskStatusHistory.task_id.label('task_id'), TaskStatusHistory.changed_at.label('at'))
        .where(TaskStatusHistory.to_status == 'done'),
        select(Task.id, Task.completed_at).where(Task.completed_at.is_not(None)),
    ).cte('report_completions')


def _deadlines(session, *, windows, cutoff, completion_facts):
    days = list(windows)
    previous = select(completion_facts.c.task_id, func.min(completion_facts.c.at).label('first_done')).where(
        completion_facts.c.at <= cutoff,
    ).group_by(completion_facts.c.task_id).subquery()
    status = _status_at(cutoff)
    query = select(Task.category_id, Task.due_at, Task.due_date, status, previous.c.first_done).outerjoin(
        previous, previous.c.task_id == Task.id,
    ).where(
        _exists_at(cutoff), status != 'cancelled',
        or_(and_(Task.due_at >= windows[days[0]].start_at, Task.due_at < windows[days[-1]].end_at),
            and_(Task.due_at.is_(None), Task.due_date.between(days[0], days[-1]))),
    )
    counts = dict.fromkeys(('met', 'missed', 'unknown', 'not_due'), 0)
    missed_areas = {}
    for area, instant, local_date, state, first_done in session.execute(query).yield_per(200):
        deadline = instant if instant is not None else windows[local_date].end_at
        if deadline > cutoff:
            counts['not_due'] += 1
        elif first_done is not None and (first_done < deadline or instant is not None and first_done == deadline):
            counts['met'] += 1
        elif state == 'done' and first_done is None:
            counts['unknown'] += 1
        else:
            counts['missed'] += 1
            if area is not None:
                missed_areas[area] = missed_areas.get(area, 0) + 1
    return counts, missed_areas


def _upcoming(session, cutoff, zone):
    first = cutoff.astimezone(zone).date()
    try:
        after = first + timedelta(days=7)
    except OverflowError:
        return []
    dated = cast(func.timezone(zone.key, Task.due_at), Date)
    effective_date = func.coalesce(dated, Task.due_date)
    rows = session.execute(select(Task.id, Task.title, Task.category_id, Task.due_date, Task.due_at).where(
        _exists_at(cutoff), _status_at(cutoff).in_(OPEN),
        effective_date >= first, effective_date < after,
        or_(Task.due_at.is_(None), Task.due_at >= cutoff),
    ).order_by(effective_date, Task.due_at.asc().nulls_last(), Task.id).limit(25))
    return [
        {'id': id_, 'title': title, 'category_id': area, 'due_date': day.isoformat() if day else None,
         'due_at': instant.astimezone(UTC).isoformat() if instant else None}
        for id_, title, area, day, instant in rows
    ]


def _plans(session, windows, now):
    cutoffs = {day: min(window.end_at, now) for day, window in windows.items()}
    rows = session.execute(select(DailyPlan.id, DailyPlan.local_date, DailyPlan.revision, DailyPlan.content).where(
        DailyPlan.local_date.in_(cutoffs),
        DailyPlan.approved_at < case(cutoffs, value=DailyPlan.local_date),
    ).distinct(DailyPlan.local_date).order_by(DailyPlan.local_date, DailyPlan.revision.desc()))
    all_ids, known_ids, completed = set(), set(), set()
    daily = []
    for plan_id, day, revision, content in rows:
        ids = {item['task_id'] for item in content['items'] if item.get('task_id') is not None}
        cutoff = cutoffs[day]
        states = dict(session.execute(select(Task.id, _status_at(cutoff)).where(
            Task.id.in_(ids), _exists_at(cutoff),
        )).all()) if ids else {}
        done = {id_ for id_, state in states.items() if state == 'done'}
        all_ids.update(ids)
        known_ids.update(states)
        completed.update(done)
        daily.append({'local_date': day.isoformat(), 'plan_id': plan_id, 'revision': revision,
                      'planned_tasks': len(ids), 'completed_tasks': len(done), 'unknown_tasks': len(ids - states.keys())})
    return {'days': daily, 'planned_tasks': len(all_ids), 'completed_tasks': len(completed),
            'unknown_tasks': len(all_ids - known_ids)}


def _progress(session, model, link, cutoff):
    task_status = _status_at(cutoff)
    rows = session.execute(select(
        model.id, model.title, model.status, func.count(Task.id),
        func.count(Task.id).filter(task_status == 'done'),
    ).outerjoin(Task, and_(link, _exists_at(cutoff))).group_by(model.id).order_by(model.id).limit(50))
    return [{'id': id_, 'title': title, 'status': status, 'tasks': count, 'completed_tasks': done}
            for id_, title, status, count, done in rows]


def _learning(session, start_date, end_date):
    rows = session.execute(select(LearningRecord.kind, func.count(), func.count().filter(
        LearningRecord.previous_status != LearningRecord.status,
    )).where(LearningRecord.local_date.between(start_date, end_date)).group_by(LearningRecord.kind))
    counts, changes = {'study': 0, 'review': 0}, 0
    for kind, count, changed in rows:
        counts[kind] = count
        changes += changed
    return {'records': counts, 'assessment_changes': changes,
            'current': learning_progress(session).model_dump(mode='json')}


def _attention(session, missed_areas):
    reviews = dict(session.execute(select(LearningRoadmap.category_id, func.count()).join(LearningTopic).where(
        LearningRoadmap.status == 'active', LearningRoadmap.category_id.is_not(None),
        LearningTopic.archived.is_(False), LearningTopic.status == 'needs_review',
    ).group_by(LearningRoadmap.category_id)).all())
    return [
        {'category_id': id_, 'title': title, 'missed_deadlines': missed_areas.get(id_, 0),
         'topics_needing_review': reviews.get(id_, 0)}
        for id_, title in session.execute(select(Category.id, Category.title).where(
            Category.id.in_(missed_areas.keys() | reviews.keys()),
        ).order_by(Category.id).limit(50))
    ]


def _productivity(formula, plans, deadlines):
    inputs = {
        'plan_completion': {'observed': plans['planned_tasks'] - plans['unknown_tasks'],
                            'successful': plans['completed_tasks']},
        'deadline_adherence': {'observed': deadlines['met'] + deadlines['missed'], 'successful': deadlines['met']},
    }
    if formula is None:
        return {'formula': None, 'inputs': inputs, 'score': None, 'reason': 'formula_inactive'}
    enabled = {key: weight for key, weight in formula['weights'].items() if weight > 0}
    if any(inputs[key]['observed'] < formula['minimum_sample'] for key in enabled):
        return {'formula': formula, 'inputs': inputs, 'score': None, 'reason': 'insufficient_data'}
    fraction = sum(weight * inputs[key]['successful'] / inputs[key]['observed']
                   for key, weight in enabled.items()) / sum(enabled.values())
    return {'formula': formula, 'inputs': inputs, 'score': round(fraction * 100, 2), 'reason': None}


def build_report(session: Session, *, start_date: date, end_date: date, now: datetime | None = None) -> dict:
    """Read one bounded snapshot. The caller owns the transaction."""
    now = now if now is not None else datetime.now(UTC)
    activity = activity_summary(session, start_date=start_date, end_date=end_date)
    configured = get_settings(session).productivity_formula
    formula = configured.model_dump(mode='json') if configured is not None else None
    zone = ZoneInfo(activity.timezone)
    windows = {day: day_window(day, zone) for day in local_dates(start_date, end_date)}
    cutoff = min(windows[end_date].end_at, now)
    status = _status_at(cutoff)
    facts = _completion_facts()
    counts = dict(session.execute(select(status, func.count()).where(_exists_at(cutoff)).group_by(status)).all())
    completed = session.scalar(select(func.count(func.distinct(facts.c.task_id))).where(
        facts.c.at >= windows[start_date].start_at, facts.c.at < cutoff,
    ))
    plans = _plans(session, windows, now)
    deadlines, missed_areas = _deadlines(session, windows=windows, cutoff=cutoff, completion_facts=facts)
    goal_link = or_(Task.goal_id == Goal.id, select(Project.id).where(
        Project.goal_id == Goal.id, Project.id == Task.project_id,
    ).correlate(Goal, Task).exists())
    attention = _attention(session, missed_areas)
    return {
        'start_date': start_date.isoformat(), 'end_date': end_date.isoformat(), 'timezone': zone.key,
        'tasks': {'completed_in_period': completed, 'open_as_of': sum(counts.get(key, 0) for key in OPEN),
                  'status_counts': counts},
        'plan': plans, 'deadlines': deadlines, 'upcoming_deadlines': _upcoming(session, cutoff, zone),
        'activity': activity.model_dump(mode='json', exclude={'completed_task_count'}),
        'learning': _learning(session, start_date, end_date),
        'goals': _progress(session, Goal, goal_link, cutoff),
        'projects': _progress(session, Project, Task.project_id == Project.id, cutoff),
        'attention': attention,
        'recommendations': [{'category_id': item['category_id'], 'action': action}
                            for item in attention for key, action in (
                                ('missed_deadlines', 'review_missed_deadlines'),
                                ('topics_needing_review', 'schedule_topic_review'),
                            ) if item[key]],
        'productivity': _productivity(formula, plans, deadlines),
    }
