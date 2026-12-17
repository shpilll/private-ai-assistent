"""Protected owner endpoints for the actual-time ledger."""

from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session

from app.activity.schemas import ActivityInput, ActivityPatch, ActivityView
from app.activity.service import ActivityService
from app.knowledge.routes import session_for_request
from app.knowledge.schemas import LinkId
from app.knowledge.service import resource_etag
from app.policy import ExecutionContext
from app.security import owner_execution


router = APIRouter(prefix='/api/activities', tags=['activities'])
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


@router.get('')
def list_activities(context: Owner, session: Database, offset: Annotated[int, Query(ge=0)] = 0,
                    limit: Annotated[int, Query(ge=1, le=200)] = 50, task_id: LinkId | None = None,
                    category_id: LinkId | None = None) -> list[ActivityView]:
    rows = ActivityService(session).list(context=context, offset=offset, limit=limit, task_id=task_id,
                                         category_id=category_id)
    return [ActivityView.model_validate(row) for row in rows]


@router.post('', status_code=201)
def create_activity(data: ActivityInput, response: Response, context: Owner, session: Database) -> ActivityView:
    with _write(session) as service:
        row = service.apply_create(data, context=context)
        view, tag = ActivityView.model_validate(row), resource_etag(row)
    response.headers['ETag'] = tag
    return view


@router.get('/{record_id}')
def get_activity(record_id: LinkId, response: Response, context: Owner, session: Database) -> ActivityView:
    row, response.headers['ETag'] = ActivityService(session).get(record_id, context=context)
    return ActivityView.model_validate(row)


@router.patch('/{record_id}')
def patch_activity(record_id: LinkId, data: ActivityPatch, response: Response, context: Owner, session: Database,
                   if_match: IfMatch) -> ActivityView:
    with _write(session) as service:
        row = service.apply_update(record_id, data, context=context, if_match=if_match)
        view, tag = ActivityView.model_validate(row), resource_etag(row)
    response.headers['ETag'] = tag
    return view


@router.delete('/{record_id}', status_code=204)
def cancel_activity(record_id: LinkId, context: Owner, session: Database, if_match: IfMatch) -> Response:
    with _write(session) as service:
        service.apply_cancel(record_id, context=context, if_match=if_match)
    return Response(status_code=204)
