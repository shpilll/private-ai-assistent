"""Learning queries and owner writes within the caller's transaction."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.activity.models import Activity
from app.db.models import Category, Document, Note, OperationAudit, Task
from app.db.records import InvalidReference, RecordMissing
from app.knowledge.service import CoreService, Operation, acquire_core_lock, resolve_task_area, resource_etag
from app.learning.models import LearningRecord, LearningRoadmap, LearningTopic
from app.learning.schemas import (
    EvidenceKind, LearningRecordInput, ReviewTaskInput, RoadmapInput, RoadmapPatch, TopicInput, TopicPatch,
)
from app.policy import ExecutionContext, Origin
from app.scheduling.models import SchedulingSettings


LINK_MODELS = {'linked_task_ids': Task, 'linked_note_ids': Note, 'linked_document_ids': Document}


def _owner(context: ExecutionContext) -> None:
    if not isinstance(context, ExecutionContext) or context.origin is not Origin.OWNER_HTTP:
        raise HTTPException(403, 'Owner execution is required')


class LearningService:
    def __init__(self, session: Session, *, now=None):
        self.session = session
        self.now = now or (lambda: datetime.now(UTC))

    def get_roadmap(self, record_id: int, *, context: ExecutionContext) -> tuple[LearningRoadmap, str]:
        return self._get(LearningRoadmap, record_id, context)

    def get_topic(self, record_id: int, *, context: ExecutionContext) -> tuple[LearningTopic, str]:
        return self._get(LearningTopic, record_id, context)

    def list_roadmaps(self, *, context: ExecutionContext, offset: int = 0, limit: int = 50) -> list[LearningRoadmap]:
        query = select(LearningRoadmap).where(LearningRoadmap.status != 'archived').order_by(LearningRoadmap.id)
        return self._list(query, context, offset, limit)

    def list_topics(self, *, context: ExecutionContext, offset: int = 0, limit: int = 50,
                    roadmap_id: int | None = None) -> list[LearningTopic]:
        query = select(LearningTopic).where(LearningTopic.archived.is_(False))
        if roadmap_id is not None:
            query = query.where(LearningTopic.roadmap_id == roadmap_id)
        return self._list(query.order_by(LearningTopic.position, LearningTopic.id), context, offset, limit)

    def list_records(self, *, context: ExecutionContext, topic_id: int | None = None,
                     kind: EvidenceKind | None = None, offset: int = 0, limit: int = 50) -> list[LearningRecord]:
        query = select(LearningRecord)
        if topic_id is not None:
            query = query.where(LearningRecord.topic_id == topic_id)
        if kind is not None:
            query = query.where(LearningRecord.kind == kind)
        return self._list(query.order_by(LearningRecord.local_date.desc(), LearningRecord.id.desc()),
                          context, offset, limit)

    def list_due(self, *, context: ExecutionContext, as_of: date | None = None,
                 overdue_only: bool = False, offset: int = 0, limit: int = 50) -> list[LearningTopic]:
        _owner(context)
        if as_of is None:
            settings = self.session.get(SchedulingSettings, 1, populate_existing=True)
            timezone = (settings.timezone if settings is not None else None) or 'UTC'
            as_of = self.now().astimezone(ZoneInfo(timezone)).date()
        review_date = LearningTopic.next_review_on
        due = review_date < as_of if overdue_only else or_(
            review_date <= as_of, and_(review_date.is_(None), LearningTopic.status == 'needs_review'),
        )
        query = (
            select(LearningTopic)
            .join(LearningRoadmap, LearningTopic.roadmap_id == LearningRoadmap.id)
            .where(LearningRoadmap.status == 'active', LearningTopic.archived.is_(False), due)
            .order_by(review_date.asc().nulls_last(), LearningTopic.id)
        )
        return self._list(query, context, offset, limit)

    def apply_record(self, topic_id: int, data: LearningRecordInput, *, context: ExecutionContext,
                     if_match: str | None) -> LearningRecord:
        topic, roadmap, values = self._prepare_record(topic_id, data, context, if_match)
        status = data.status if data.status is not None else topic.status
        next_review_on = (
            data.next_review_on if 'next_review_on' in data.model_fields_set else topic.next_review_on
        )
        review_task_id = None
        if data.review_task is not None:
            review_task_id = self._review_task(topic, roadmap, data.review_task, context)

        now = self.now().astimezone(UTC)
        record = LearningRecord(
            **values, topic_id=topic.id, previous_status=topic.status, status=status, next_review_on=next_review_on,
            review_task_id=review_task_id, created_at=now,
        )
        self.session.add(record)
        topic.status = status
        topic.last_studied_on = max(topic.last_studied_on or data.local_date, data.local_date)
        topic.next_review_on = next_review_on
        if review_task_id is not None:
            topic.review_task_id = review_task_id
        topic.version += 1
        topic.updated_at = max(topic.updated_at, now)
        return self._audit(record, 'append', context)

    def check_record(self, topic_id: int, data: LearningRecordInput, *, context: ExecutionContext,
                     if_match: str | None) -> None:
        topic, roadmap, _ = self._prepare_record(topic_id, data, context, if_match)
        if data.review_task is not None:
            self._check_review_task(topic, roadmap, data.review_task, context)

    def _prepare_record(self, topic_id, data, context, if_match):
        topic = self._for_change(LearningTopic, topic_id, context, if_match)
        roadmap = self._reference(LearningRoadmap, topic.roadmap_id)
        if topic.archived or roadmap.status == 'archived':
            raise HTTPException(409, 'Restore the topic and roadmap before recording evidence')

        values = data.model_dump(exclude={'review_task', 'next_review_on', 'status'})
        self._validate_links(values, roadmap.category_id)
        return topic, roadmap, values

    def check_review_task(self, topic_id, data, *, context, if_match):
        topic = self._for_change(LearningTopic, topic_id, context, if_match)
        roadmap = self._reference(LearningRoadmap, topic.roadmap_id)
        self._check_review_task(topic, roadmap, data, context)

    def apply_review_task(self, topic_id: int, data: ReviewTaskInput, *, context: ExecutionContext,
                          if_match: str | None) -> LearningTopic:
        topic = self._for_change(LearningTopic, topic_id, context, if_match)
        roadmap = self._reference(LearningRoadmap, topic.roadmap_id)
        task_id = self._review_task(topic, roadmap, data, context)
        return self._update(topic, {'review_task_id': task_id}, 'review', context)

    def _review_task(self, topic, roadmap, data, context):
        task, command = self._check_review_task(topic, roadmap, data, context)
        if command is not None:
            task = CoreService(self.session, Task).apply(command, context)
        return task.id

    def _check_review_task(self, topic, roadmap, data, context):
        area = self.session.get(Category, roadmap.category_id, populate_existing=True) if roadmap.category_id else None
        if topic.archived or roadmap.status != 'active' or area is None or not area.active:
            raise HTTPException(409, 'A review task requires an active roadmap, topic and area')
        terminal = {'done', 'cancelled'}
        if topic.review_task_id is not None:
            current = self._reference(Task, topic.review_task_id)
            if current.status not in terminal:
                raise HTTPException(409, {
                    'message': 'The topic already has an active review task', 'review_task_id': current.id,
                })
        if data.task_id is not None:
            task = self._reference(Task, data.task_id)
            if self._resolved_area_id(task) != area.id or task.status in terminal:
                raise HTTPException(422, 'Select an open review task in the roadmap area')
            return task, None
        core = CoreService(self.session, Task)
        command = core.prepare(Operation.CREATE, values={
            'title': data.title, 'due_date': data.due_date, 'category_id': area.id,
        })
        core.review_owner_command(command, context, if_match=None)
        return None, command

    def apply_create_roadmap(self, data: RoadmapInput, *, context: ExecutionContext) -> LearningRoadmap:
        values = self.check_create_roadmap(data, context=context)
        return self._create(LearningRoadmap, values, context)

    def check_create_roadmap(self, data, *, context):
        _owner(context)
        acquire_core_lock(self.session)
        self._reference(Category, data.category_id)
        values = data.model_dump()
        return values

    def apply_update_roadmap(self, record_id: int, data: RoadmapPatch, *, context: ExecutionContext,
                             if_match: str | None) -> LearningRoadmap:
        row, values = self.check_update_roadmap(record_id, data, context=context, if_match=if_match)
        return self._update(row, values, 'update', context)

    def check_update_roadmap(self, record_id, data, *, context, if_match):
        row = self._for_change(LearningRoadmap, record_id, context, if_match)
        values = data.model_dump(exclude_unset=True)
        if 'category_id' in values and values['category_id'] != row.category_id:
            category_id = values['category_id']
            self._reference(Category, category_id)
            topics = self._dependents(LearningTopic.roadmap_id, row.id)
            for topic in self.session.scalars(topics):
                if not topic.archived:
                    links = {key: getattr(topic, key) for key in LINK_MODELS}
                    self._validate_links(links, category_id, historical_links=links)
                self._validate_activity_areas(topic.id, category_id)
        if values.get('status') == 'archived':
            self._require_no_active_topics(LearningTopic.roadmap_id, row.id)
        return row, values

    def apply_archive_roadmap(self, record_id: int, *, context: ExecutionContext,
                              if_match: str | None) -> LearningRoadmap:
        row = self.check_archive_roadmap(record_id, context=context, if_match=if_match)
        return self._update(row, {'status': 'archived'}, 'archive', context)

    def check_archive_roadmap(self, record_id, *, context, if_match):
        row = self._for_change(LearningRoadmap, record_id, context, if_match)
        self._require_no_active_topics(LearningTopic.roadmap_id, row.id)
        return row

    def apply_create_topic(self, data: TopicInput, *, context: ExecutionContext) -> LearningTopic:
        values = self.check_create_topic(data, context=context)
        return self._create(LearningTopic, {**values, 'status': 'not_started'}, context)

    def check_create_topic(self, data, *, context):
        _owner(context)
        acquire_core_lock(self.session)
        roadmap = self._reference(LearningRoadmap, data.roadmap_id)
        self._validate_hierarchy(None, roadmap, data.parent_id, active=True)
        values = data.model_dump()
        self._validate_links(values, roadmap.category_id)
        return values

    def apply_update_topic(self, record_id: int, data: TopicPatch, *, context: ExecutionContext,
                           if_match: str | None) -> LearningTopic:
        row, values = self.check_update_topic(record_id, data, context=context, if_match=if_match)
        return self._update(row, values, 'update', context)

    def check_update_topic(self, record_id, data, *, context, if_match):
        row = self._for_change(LearningTopic, record_id, context, if_match)
        values = data.model_dump(exclude_unset=True)
        roadmap = self._reference(LearningRoadmap, values.get('roadmap_id', row.roadmap_id))
        moving = roadmap.id != row.roadmap_id
        if moving and self.session.scalar(select(self._dependents(LearningTopic.parent_id, row.id).exists())):
            raise HTTPException(409, 'Move child topics before moving this topic to another roadmap')
        active = not values.get('archived', row.archived)
        if not active and not row.archived:
            self._require_no_active_topics(LearningTopic.parent_id, row.id)
        self._validate_hierarchy(row.id, roadmap, values.get('parent_id', row.parent_id), active=active)
        if moving or (active and row.archived):
            historical_links = {key: getattr(row, key) for key in LINK_MODELS}
            links = {key: values.get(key, ids) for key, ids in historical_links.items()}
            self._validate_links(links, roadmap.category_id, historical_links=historical_links)
        else:
            self._validate_links(values, roadmap.category_id)
        if moving:
            self._validate_activity_areas(row.id, roadmap.category_id)
        return row, values

    def apply_archive_topic(self, record_id: int, *, context: ExecutionContext,
                            if_match: str | None) -> LearningTopic:
        row = self.check_archive_topic(record_id, context=context, if_match=if_match)
        return self._update(row, {'archived': True}, 'archive', context)

    def check_archive_topic(self, record_id, *, context, if_match):
        row = self._for_change(LearningTopic, record_id, context, if_match)
        self._require_no_active_topics(LearningTopic.parent_id, row.id)
        return row

    def _get(self, model, record_id, context):
        _owner(context)
        row = self.session.get(model, record_id, populate_existing=True)
        if row is None:
            raise RecordMissing()
        return row, resource_etag(row)

    def _list(self, query, context, offset, limit):
        _owner(context)
        if offset < 0 or not 1 <= limit <= 200:
            raise HTTPException(422, 'Invalid learning page')
        return list(self.session.scalars(query.offset(offset).limit(limit).execution_options(populate_existing=True)))

    def _reference(self, model, record_id):
        row = self.session.get(model, record_id, populate_existing=True)
        if row is None:
            raise InvalidReference()
        return row

    def _for_change(self, model, record_id, context, if_match):
        _owner(context)
        acquire_core_lock(self.session)
        row, tag = self._get(model, record_id, context)
        if if_match is None:
            raise HTTPException(428, 'Supply the current strong ETag in If-Match')
        if if_match != tag:
            raise HTTPException(412, 'If-Match must be the exact current strong resource ETag')
        return row

    @staticmethod
    def _dependents(column, record_id):
        return select(LearningTopic).where(column == record_id).execution_options(populate_existing=True)

    def _require_no_active_topics(self, column, record_id):
        query = self._dependents(column, record_id).where(LearningTopic.archived.is_(False))
        if self.session.scalar(select(query.exists())):
            raise HTTPException(409, 'Archive dependent topics first')

    def _validate_hierarchy(self, topic_id, roadmap, parent_id, *, active):
        if active and roadmap.status == 'archived':
            raise HTTPException(409, 'An active topic requires an unarchived roadmap')
        seen = {topic_id}
        while parent_id is not None:
            if parent_id in seen:
                raise HTTPException(422, 'Topic hierarchy cannot contain a cycle')
            seen.add(parent_id)
            parent = self._reference(LearningTopic, parent_id)
            if parent.roadmap_id != roadmap.id:
                raise HTTPException(422, 'Parent topic belongs to another roadmap')
            if active and parent.archived:
                raise HTTPException(409, 'An active topic requires an unarchived parent')
            parent_id = parent.parent_id

    def _resolved_area_id(self, row):
        area = resolve_task_area(self.session, {
            'category_id': row.category_id,
            'project_id': getattr(row, 'project_id', None),
            'goal_id': getattr(row, 'goal_id', None),
        })
        return area.id if area is not None else None

    def _validate_links(self, values, category_id, *, historical_links=None):
        for name, model in LINK_MODELS.items():
            if name not in values:
                continue
            ids = values[name]
            if len(set(ids)) != len(ids):
                raise HTTPException(422, f'{name} must not contain duplicate IDs')
            previous_ids = set(historical_links.get(name, ())) if historical_links is not None else set()
            for record_id in ids:
                row = self.session.get(model, record_id, populate_existing=True)
                if row is None and record_id in previous_ids:
                    continue
                if row is None:
                    raise InvalidReference()
                area_id = self._resolved_area_id(row)
                if area_id is not None and area_id != category_id:
                    raise HTTPException(422, f'{name} includes a record from another area')

    def _validate_activity_areas(self, topic_id, category_id):
        query = select(Activity).where(Activity.learning_topic_id == topic_id)
        for row in self.session.scalars(query.execution_options(populate_existing=True)):
            task = self.session.get(Task, row.task_id, populate_existing=True) if row.task_id is not None else None
            areas = {row.category_id, self._resolved_area_id(task) if task is not None else None} - {None}
            if areas - {category_id}:
                raise HTTPException(422, 'Linked activity conflicts with the destination area')

    def _create(self, model, values, context):
        now = self.now().astimezone(UTC)
        row = model(**values, created_at=now, updated_at=now)
        self.session.add(row)
        return self._audit(row, 'create', context)

    def _update(self, row, values, operation, context):
        changes = {key: value for key, value in values.items() if getattr(row, key) != value}
        if not changes:
            return row
        for key, value in changes.items():
            setattr(row, key, value)
        row.version += 1
        row.updated_at = max(row.updated_at, self.now().astimezone(UTC))
        return self._audit(row, operation, context)

    def _audit(self, row, operation, context):
        self.session.flush()
        object_type = {
            LearningRecord: 'learning_record', LearningTopic: 'learning_topic', LearningRoadmap: 'learning_roadmap',
        }[type(row)]
        self.session.add(OperationAudit(
            request_id=context.request_id, origin=context.origin.value, actor_class='owner',
            operation=f'{object_type}_{operation}', object_type=object_type, object_id=row.id, result='applied',
        ))
        self.session.flush()
        return row
