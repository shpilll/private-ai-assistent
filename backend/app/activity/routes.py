"""Protected owner endpoints for the actual-time ledger."""

from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session

from app.activity.analytics import ActivitySummary, activity_summary
from app.activity.schemas import (
    ActivityInput, ActivityPatch, ActivityView, CompletionActivityInput, CompletionActivityView, TimerStart,
)
from app.activity.service import ActivityService, activity_etag
from app.knowledge.routes import session_for_request
from app.knowledge.schemas import LinkId, TaskView
from app.knowledge.service import resource_etag
from app.policy import ExecutionContext
from app.scheduling.schemas import LocalDate
from app.security import owner_execution


router = APIRouter(prefix='/api', tags=['activities'])
ledger = APIRouter(prefix='/activities')
timers = APIRouter(prefix='/activity-timer')
Owner = Annotated[ExecutionContext, Depends(owner_execution)]
Database = Annotated[Session, Depends(session_for_request)]


def _single_if_match(request: Request, if_match: Annotated[str | None, Header()] = None) -> str | None:
    if len(request.headers.getlist('if-match')) > 1:
        raise HTTPException(412, 'Supply one exact strong ETag in If-Match')
    return if_match


IfMatch = Annotated[str | None, Depends(_single_if_match)]


@contextmanager
def _write(session: Session):
    try:
        yield ActivityService(session)
        session.commit()
    except Exception:
        session.rollback()
        raise


@ledger.get('')
def list_activities(context: Owner, session: Database, offset: Annotated[int, Query(ge=0)] = 0,
                    limit: Annotated[int, Query(ge=1, le=200)] = 50, task_id: LinkId | None = None,
                    category_id: LinkId | None = None) -> list[ActivityView]:
    rows = ActivityService(session).list(context=context, offset=offset, limit=limit, task_id=task_id,
                                         category_id=category_id)
    return [ActivityView.model_validate(row) for row in rows]


@ledger.post('', status_code=201)
def create_activity(data: ActivityInput, response: Response, context: Owner, session: Database) -> ActivityView:
    with _write(session) as service:
        row = service.apply_create(data, context=context)
        view, tag = ActivityView.model_validate(row), activity_etag(row)
    response.headers['ETag'] = tag
    return view


@ledger.get('/summary')
def get_activity_summary(start_date: LocalDate, end_date: LocalDate, context: Owner, session: Database,
                         task_id: LinkId | None = None, category_id: LinkId | None = None,
                         topic_id: LinkId | None = None) -> ActivitySummary:
    return activity_summary(
        session, start_date=start_date, end_date=end_date, task_id=task_id,
        category_id=category_id, topic_id=topic_id,
    )


@ledger.get('/{record_id}')
def get_activity(record_id: LinkId, response: Response, context: Owner, session: Database) -> ActivityView:
    row, response.headers['ETag'] = ActivityService(session).get(record_id, context=context)
    return ActivityView.model_validate(row)


@ledger.patch('/{record_id}')
def patch_activity(record_id: LinkId, data: ActivityPatch, response: Response, context: Owner, session: Database,
                   if_match: IfMatch) -> ActivityView:
    with _write(session) as service:
        row = service.apply_update(record_id, data, context=context, if_match=if_match)
        view, tag = ActivityView.model_validate(row), activity_etag(row)
    response.headers['ETag'] = tag
    return view


@ledger.delete('/{record_id}', status_code=204)
def cancel_activity(record_id: LinkId, context: Owner, session: Database, if_match: IfMatch) -> Response:
    with _write(session) as service:
        service.apply_cancel(record_id, context=context, if_match=if_match)
    return Response(status_code=204)


@timers.get('')
def active_timer(response: Response, context: Owner, session: Database) -> ActivityView | None:
    row = ActivityService(session).active(context=context)
    if row is None:
        return None
    response.headers['ETag'] = activity_etag(row)
    return ActivityView.model_validate(row)


@timers.post('', status_code=201)
def start_timer(data: TimerStart, response: Response, context: Owner, session: Database) -> ActivityView:
    with _write(session) as service:
        row = service.apply_start(data, context=context)
        view, tag = ActivityView.model_validate(row), activity_etag(row)
    response.headers['ETag'] = tag
    return view


@timers.post('/{record_id}/stop')
def stop_timer(record_id: LinkId, response: Response, context: Owner, session: Database) -> ActivityView:
    with _write(session) as service:
        row = service.apply_stop(record_id, context=context)
        view, tag = ActivityView.model_validate(row), activity_etag(row)
    response.headers['ETag'] = tag
    return view


@timers.delete('/{record_id}', status_code=204)
def cancel_timer(record_id: LinkId, context: Owner, session: Database, if_match: IfMatch) -> Response:
    with _write(session) as service:
        service.apply_cancel_timer(record_id, context=context, if_match=if_match)
    return Response(status_code=204)


@router.post('/tasks/{task_id}/complete-with-activity')
def complete_task(task_id: LinkId, response: Response, context: Owner, session: Database, if_match: IfMatch,
                  data: CompletionActivityInput | None = None) -> CompletionActivityView:
    with _write(session) as service:
        task, activity = service.apply_complete_task(task_id, data, context=context, if_match=if_match)
        view = CompletionActivityView(task=TaskView.model_validate(task),
                                      activity=ActivityView.model_validate(activity) if activity is not None else None)
        tag = resource_etag(task)
    response.headers['ETag'] = tag
    return view


router.include_router(ledger)
router.include_router(timers)
