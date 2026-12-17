"""Owner activity queries and writes within the caller's transaction."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import and_, inspect, or_, select
from sqlalchemy.orm import Session

from app.activity.models import Activity
from app.activity.schemas import (
    MAX_DURATION, TIMING_FIELDS, ActivityInput, ActivityPatch, CompletionActivityInput, TimerStart,
)
from app.db.models import Category, OperationAudit, Task
from app.db.records import InvalidReference, RecordMissing
from app.knowledge.service import CoreService, Operation, acquire_core_lock, resolve_task_area, resource_etag, strong_etag
from app.learning.models import LearningRoadmap, LearningTopic
from app.policy import ExecutionContext, Origin
from app.scheduling.calendar import day_window
from app.scheduling.models import SchedulingSettings


def _owner(context: ExecutionContext) -> None:
    if not isinstance(context, ExecutionContext) or context.origin is not Origin.OWNER_HTTP:
        raise HTTPException(403, 'Owner execution is required')


def activity_etag(row: Activity) -> str:
    if row.learning_topic_id is not None:
        return resource_etag(row)
    # Keep the strong validator issued by the pre-learning ledger for existing rows.
    values = {column.key: getattr(row, column.key) for column in inspect(Activity).columns
              if column.key != 'learning_topic_id'}
    return strong_etag(row.__tablename__, values)


class ActivityService:
    def __init__(self, session: Session, *, now=None):
        self.session = session
        self.now = now or (lambda: datetime.now(UTC))

    def get(self, record_id: int, *, context: ExecutionContext) -> tuple[Activity, str]:
        _owner(context)
        row = self.session.get(Activity, record_id, populate_existing=True)
        if row is None:
            raise RecordMissing()
        return row, activity_etag(row)

    def list(self, *, context: ExecutionContext, offset: int, limit: int,
             task_id: int | None = None, category_id: int | None = None) -> list[Activity]:
        _owner(context)
        if offset < 0 or not 1 <= limit <= 200:
            raise HTTPException(422, 'Invalid activity page')
        query = select(Activity).where(Activity.state == 'recorded')
        if task_id is not None:
            query = query.where(Activity.task_id == task_id)
        if category_id is not None:
            query = query.where(Activity.category_id == category_id)
        query = query.order_by(Activity.id.desc()).offset(offset).limit(limit)
        return list(self.session.scalars(query.execution_options(populate_existing=True)))

    def apply_create(self, data: ActivityInput, *, context: ExecutionContext) -> Activity:
        row = self.check_create(data, context=context)
        self.session.add(row)
        return self._audit(row, 'activity_create', context)

    def check_create(self, data, *, context):
        _owner(context)
        acquire_core_lock(self.session)
        return self._prepare_record(data.task_id, data)

    def _prepare_record(self, task_id: int | None, data: ActivityPatch) -> Activity:
        task_id, category_id = self._links(task_id, data.category_id, topic_id=data.learning_topic_id, adding_topic=True)
        now = self._timestamp()
        timing = self._timing(data) if data.model_fields_set & TIMING_FIELDS else {}
        row = Activity(task_id=task_id, category_id=category_id, learning_topic_id=data.learning_topic_id,
                       outcome=data.outcome, comment=data.comment,
                       source='manual', state='recorded', created_at=now, updated_at=now, **timing)
        self._check_overlap(row)
        return row

    def active(self, *, context: ExecutionContext) -> Activity | None:
        _owner(context)
        query = select(Activity).where(Activity.state == 'running').limit(1)
        return self.session.scalar(query.execution_options(populate_existing=True))

    def apply_start(self, data: TimerStart, *, context: ExecutionContext) -> Activity:
        row = self.check_start(data, context=context)
        self.session.add(row)
        return self._audit(row, 'timer_start', context)

    def check_start(self, data, *, context):
        _owner(context)
        acquire_core_lock(self.session)
        if self.active(context=context) is not None:
            raise HTTPException(409, 'An activity timer is already running')
        task_id, category_id = self._links(data.task_id, None, topic_id=data.learning_topic_id, adding_topic=True)
        now = self.now().astimezone(UTC)
        row = Activity(task_id=task_id, category_id=category_id, learning_topic_id=data.learning_topic_id,
                       source='timer', state='running',
                       started_at=now.replace(microsecond=0), created_at=now, updated_at=now)
        self._check_overlap(row)
        return row

    def apply_stop(self, record_id: int, *, context: ExecutionContext) -> Activity:
        row, now, end, duration = self.check_stop(record_id, context=context)
        if row.state == 'recorded':
            return row
        row.state, row.ended_at, row.duration_seconds = 'recorded', end, duration
        return self._changed(row, 'timer_stop', context, now=now)

    def check_stop(self, record_id, *, context):
        _owner(context)
        acquire_core_lock(self.session)
        row, _ = self.get(record_id, context=context)
        if row.source != 'timer' or row.state == 'cancelled':
            raise HTTPException(409, 'Activity cannot be stopped as a timer')
        if row.state == 'recorded':
            return row, None, None, None
        now = self.now().astimezone(UTC)
        # The timer interval has whole-second bounds, but the early-stop guard uses the actual start instant.
        if (now - row.created_at).total_seconds() < 1:
            raise HTTPException(409, 'Wait at least one second before stopping the timer')
        end = now.replace(microsecond=0)
        duration = int((end - row.started_at).total_seconds())
        if not 0 < duration <= MAX_DURATION:
            raise HTTPException(409, 'Timer duration is outside the supported range')
        self._check_overlap(Activity(id=row.id, task_id=row.task_id, category_id=row.category_id,
                                     started_at=row.started_at, ended_at=end))
        return row, now, end, duration

    def apply_cancel_timer(self, record_id: int, *, context: ExecutionContext, if_match: str | None) -> Activity:
        row = self.check_cancel_timer(record_id, context=context, if_match=if_match)
        return self._cancel(row, context)

    def check_cancel_timer(self, record_id, *, context, if_match):
        row = self._for_change(record_id, context, if_match)
        if row.source != 'timer' or row.state != 'running':
            raise HTTPException(409, 'Only a running timer can be cancelled here')
        return row

    def apply_complete_task(self, task_id: int, data: CompletionActivityInput | None, *,
                            context: ExecutionContext, if_match: str | None) -> tuple[Task, Activity | None]:
        command, activity = self.check_complete_task(task_id, data, context=context, if_match=if_match)
        task = CoreService(self.session, Task).apply(command, context, if_match=if_match, require_if_match=True)
        if activity is not None:
            self.session.add(activity)
            self._audit(activity, 'activity_create', context)
        return task, activity

    def check_complete_task(self, task_id, data, *, context, if_match):
        _owner(context)
        core = CoreService(self.session, Task)
        command = core.prepare(Operation.UPDATE, record_id=task_id, values={'status': 'done'})
        current = core.review_owner_command(command, context, if_match=if_match)
        if current.status == 'done':
            raise HTTPException(409, 'Task is already complete')
        if data is not None and data.task_id is not None and data.task_id != task_id:
            raise HTTPException(422, 'Activity must refer to the task being completed')
        activity = self._prepare_record(task_id, data) if data is not None and data.model_fields_set else None
        return command, activity

    def apply_update(self, record_id: int, data: ActivityPatch, *, context: ExecutionContext,
                     if_match: str | None) -> Activity:
        row, changes = self.check_update(record_id, data, context=context, if_match=if_match)
        if not changes:
            return row
        for key, value in changes.items():
            setattr(row, key, value)
        return self._changed(row, 'activity_update', context)

    def check_update(self, record_id, data, *, context, if_match):
        row = self._for_change(record_id, context, if_match)
        if row.state != 'recorded':
            raise HTTPException(409, 'Only recorded activities can be corrected')
        values = data.model_dump(exclude_unset=True, exclude=TIMING_FIELDS)
        task_id = values.get('task_id', row.task_id)
        topic_id = values.get('learning_topic_id', row.learning_topic_id)
        adding_topic = topic_id is not None and topic_id != row.learning_topic_id
        if 'category_id' in values or task_id != row.task_id or topic_id != row.learning_topic_id:
            fallback = row.category_id if 'category_id' not in values else None
            requested_category = values.get('category_id', fallback if adding_topic else None)
            values['task_id'], values['category_id'] = self._links(
                task_id, requested_category, fallback_category_id=fallback, topic_id=topic_id, adding_topic=adding_topic,
            )
        if data.model_fields_set & TIMING_FIELDS:
            # Resubmitting the same report keeps its original calendar interpretation.
            if data.local_date != row.local_date or data.local_date is None:
                values.update(self._timing(data))
            else:
                values['duration_seconds'] = data.duration_seconds
        changes = {key: value for key, value in values.items() if getattr(row, key) != value}
        if changes.keys() & (TIMING_FIELDS | {'task_id', 'category_id'}):
            fields = TIMING_FIELDS | {'id', 'task_id', 'category_id', 'day_start_at', 'day_end_at'}
            candidate = {key: changes.get(key, getattr(row, key)) for key in fields}
            self._check_overlap(Activity(**candidate))
        return row, changes

    def apply_cancel(self, record_id: int, *, context: ExecutionContext, if_match: str | None) -> Activity:
        row = self.check_cancel(record_id, context=context, if_match=if_match)
        return self._cancel(row, context)

    def check_cancel(self, record_id, *, context, if_match):
        return self._for_change(record_id, context, if_match)

    def _cancel(self, row: Activity, context: ExecutionContext) -> Activity:
        row.state = 'cancelled'
        return self._changed(row, 'activity_cancel', context)

    def _timestamp(self) -> datetime:
        return self.now().astimezone(UTC).replace(microsecond=0)

    def _for_change(self, record_id: int, context: ExecutionContext, if_match: str | None) -> Activity:
        _owner(context)
        acquire_core_lock(self.session)
        row, tag = self.get(record_id, context=context)
        if if_match is None:
            raise HTTPException(428, 'Supply the current strong ETag in If-Match')
        if if_match != tag:
            raise HTTPException(412, 'If-Match must be the exact current strong resource ETag')
        if row.state == 'cancelled':
            raise HTTPException(409, 'Activity is cancelled')
        return row

    def _links(self, task_id: int | None, category_id: int | None, *,
               fallback_category_id: int | None = None, topic_id: int | None = None,
               adding_topic: bool = False) -> tuple[int | None, int | None]:
        if topic_id is not None:
            topic = self.session.get(LearningTopic, topic_id, populate_existing=True)
            if topic is None:
                raise InvalidReference()
            roadmap = self.session.get(LearningRoadmap, topic.roadmap_id, populate_existing=True)
            if adding_topic and (topic.archived or roadmap.status == 'archived'):
                raise HTTPException(422, 'New activity links require an unarchived learning topic')
            if roadmap.category_id is not None:
                if category_id is not None and category_id != roadmap.category_id:
                    raise HTTPException(422, 'Activity area conflicts with the learning roadmap area')
                category_id = roadmap.category_id
        if task_id is not None:
            task = self.session.get(Task, task_id, populate_existing=True)
            if task is None:
                raise InvalidReference()
            area = resolve_task_area(self.session, {
                'category_id': task.category_id, 'project_id': task.project_id, 'goal_id': task.goal_id,
            })
            if area is not None:
                if category_id is not None and category_id != area.id:
                    raise HTTPException(422, 'Activity area conflicts with the task area')
                category_id = area.id
        if category_id is None:
            category_id = fallback_category_id
        if category_id is not None and self.session.get(Category, category_id, populate_existing=True) is None:
            raise InvalidReference()
        return task_id, category_id

    def _timing(self, data: ActivityPatch) -> dict:
        if data.local_date is not None:
            settings = self.session.get(SchedulingSettings, 1, populate_existing=True)
            # Reports can precede calendar setup. Interpret their day in UTC until a zone is configured.
            window = day_window(data.local_date, ZoneInfo(settings.timezone or 'UTC'))
            return dict(local_date=data.local_date, day_start_at=window.start_at, day_end_at=window.end_at,
                        started_at=None, ended_at=None, duration_seconds=data.duration_seconds)
        return dict(local_date=None, day_start_at=None, day_end_at=None, started_at=data.started_at,
                    ended_at=data.ended_at, duration_seconds=int((data.ended_at - data.started_at).total_seconds()))

    def _check_overlap(self, row: Activity) -> None:
        identity = Activity.task_id == row.task_id
        if row.task_id is None:
            identity = and_(identity, Activity.category_id == row.category_id)
        if row.started_at is not None:
            exact = and_(Activity.started_at.is_not(None),
                         or_(Activity.ended_at.is_(None), Activity.ended_at > row.started_at))
            reported = and_(identity, Activity.day_end_at > row.started_at)
            if row.ended_at is not None:
                exact = and_(exact, Activity.started_at < row.ended_at)
                reported = and_(reported, Activity.day_start_at < row.ended_at)
            conflict = or_(exact, reported)
        elif row.local_date is not None:
            exact = and_(Activity.started_at < row.day_end_at,
                         or_(Activity.ended_at.is_(None), Activity.ended_at > row.day_start_at))
            duplicate = and_(Activity.local_date == row.local_date, Activity.duration_seconds == row.duration_seconds)
            conflict = and_(identity, or_(exact, duplicate))
        else:
            return
        query = select(Activity.id).where(Activity.state != 'cancelled', conflict)
        if row.id is not None:
            query = query.where(Activity.id != row.id)
        if self.session.scalar(select(query.exists())):
            raise HTTPException(409, 'Activity conflicts with an existing time record')

    def _changed(self, row: Activity, operation: str, context: ExecutionContext, *,
                 now: datetime | None = None) -> Activity:
        if now is None:
            now = self.now().astimezone(UTC) if row.source == 'timer' else self._timestamp()
        row.version += 1
        row.updated_at = max(row.updated_at, now)
        return self._audit(row, operation, context)

    def _audit(self, row: Activity, operation: str, context: ExecutionContext) -> Activity:
        self.session.flush()
        self.session.add(OperationAudit(
            request_id=context.request_id, origin=context.origin.value, actor_class='owner',
            operation=operation, object_type='activity', object_id=row.id, result='applied',
        ))
        self.session.flush()
        return row
