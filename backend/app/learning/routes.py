"""Protected owner endpoints for learning roadmaps and topics."""

from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.activity.analytics import LearningProgress, learning_progress
from app.activity.routes import Database, IfMatch, Owner
from app.knowledge.schemas import LinkId
from app.knowledge.service import resource_etag
from app.learning.schemas import (
    EvidenceKind, LearningRecordInput, LearningRecordView, ReviewTaskInput, RoadmapInput, RoadmapPatch, RoadmapView,
    TopicInput, TopicPatch, TopicView,
)
from app.scheduling.schemas import LocalDate
from app.learning.service import LearningService


router = APIRouter(prefix='/api/learning', tags=['learning'])
Offset = Annotated[int, Query(ge=0)]
Limit = Annotated[int, Query(ge=1, le=200)]


@contextmanager
def _write(session):
    try:
        yield LearningService(session)
        session.commit()
    except Exception:
        session.rollback()
        raise


def _view(row, response, model):
    response.headers['ETag'] = resource_etag(row)
    return model.model_validate(row)


@router.get('/progress')
def get_learning_progress(context: Owner, session: Database, roadmap_id: LinkId | None = None,
                          topic_id: LinkId | None = None) -> LearningProgress:
    return learning_progress(session, roadmap_id=roadmap_id, topic_id=topic_id)


@router.get('/roadmaps')
def list_roadmaps(context: Owner, session: Database, offset: Offset = 0, limit: Limit = 50) -> list[RoadmapView]:
    return [RoadmapView.model_validate(row) for row in
            LearningService(session).list_roadmaps(context=context, offset=offset, limit=limit)]


@router.post('/roadmaps', status_code=201)
def create_roadmap(data: RoadmapInput, response: Response, context: Owner, session: Database) -> RoadmapView:
    with _write(session) as service:
        return _view(service.apply_create_roadmap(data, context=context), response, RoadmapView)


@router.get('/roadmaps/{record_id}')
def get_roadmap(record_id: LinkId, response: Response, context: Owner, session: Database) -> RoadmapView:
    row, response.headers['ETag'] = LearningService(session).get_roadmap(record_id, context=context)
    return RoadmapView.model_validate(row)


@router.patch('/roadmaps/{record_id}')
def patch_roadmap(record_id: LinkId, data: RoadmapPatch, response: Response, context: Owner, session: Database,
                  if_match: IfMatch) -> RoadmapView:
    with _write(session) as service:
        row = service.apply_update_roadmap(record_id, data, context=context, if_match=if_match)
        return _view(row, response, RoadmapView)


@router.delete('/roadmaps/{record_id}', status_code=204)
def archive_roadmap(record_id: LinkId, context: Owner, session: Database, if_match: IfMatch) -> Response:
    with _write(session) as service:
        service.apply_archive_roadmap(record_id, context=context, if_match=if_match)
    return Response(status_code=204)


@router.get('/topics')
def list_topics(context: Owner, session: Database, offset: Offset = 0, limit: Limit = 50,
                roadmap_id: LinkId | None = None) -> list[TopicView]:
    rows = LearningService(session).list_topics(context=context, offset=offset, limit=limit, roadmap_id=roadmap_id)
    return [TopicView.model_validate(row) for row in rows]


@router.post('/topics', status_code=201)
def create_topic(data: TopicInput, response: Response, context: Owner, session: Database) -> TopicView:
    with _write(session) as service:
        return _view(service.apply_create_topic(data, context=context), response, TopicView)


@router.get('/topics/{record_id}')
def get_topic(record_id: LinkId, response: Response, context: Owner, session: Database) -> TopicView:
    row, response.headers['ETag'] = LearningService(session).get_topic(record_id, context=context)
    return TopicView.model_validate(row)


@router.patch('/topics/{record_id}')
def patch_topic(record_id: LinkId, data: TopicPatch, response: Response, context: Owner, session: Database,
                if_match: IfMatch) -> TopicView:
    with _write(session) as service:
        row = service.apply_update_topic(record_id, data, context=context, if_match=if_match)
        return _view(row, response, TopicView)


@router.delete('/topics/{record_id}', status_code=204)
def archive_topic(record_id: LinkId, context: Owner, session: Database, if_match: IfMatch) -> Response:
    with _write(session) as service:
        service.apply_archive_topic(record_id, context=context, if_match=if_match)
    return Response(status_code=204)


@router.get('/records')
def list_records(context: Owner, session: Database, offset: Offset = 0, limit: Limit = 50,
                 topic_id: LinkId | None = None, kind: EvidenceKind | None = None) -> list[LearningRecordView]:
    rows = LearningService(session).list_records(
        context=context, offset=offset, limit=limit, topic_id=topic_id, kind=kind,
    )
    return [LearningRecordView.model_validate(row) for row in rows]


@router.get('/reviews')
def list_reviews(context: Owner, session: Database, as_of: LocalDate | None = None, overdue_only: bool = False,
                 offset: Offset = 0, limit: Limit = 50) -> list[TopicView]:
    rows = LearningService(session).list_due(
        context=context, as_of=as_of, overdue_only=overdue_only, offset=offset, limit=limit,
    )
    return [TopicView.model_validate(row) for row in rows]


@router.post('/topics/{record_id}/records', status_code=201)
def append_record(record_id: LinkId, data: LearningRecordInput, response: Response, context: Owner,
                  session: Database, if_match: IfMatch) -> LearningRecordView:
    with _write(session) as service:
        record = service.apply_record(record_id, data, context=context, if_match=if_match)
        _, response.headers['ETag'] = service.get_topic(record_id, context=context)
        return LearningRecordView.model_validate(record)


@router.post('/topics/{record_id}/review-task', status_code=201)
def create_review_task(record_id: LinkId, data: ReviewTaskInput, response: Response, context: Owner,
                       session: Database, if_match: IfMatch) -> TopicView:
    with _write(session) as service:
        topic = service.apply_review_task(record_id, data, context=context, if_match=if_match)
        return _view(topic, response, TopicView)
