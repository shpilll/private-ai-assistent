"""Owner-only automation configuration, jobs, and notification metadata."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.automation.delivery import claim_delivery, finish_delivery
from app.automation.models import AutomationJob, AutomationReport, Notification
from app.automation.schemas import (
    AutomationConfig, JobView, NotificationClaim, NotificationFinish, NotificationView, ReportView, SettingsView,
)
from app.automation.service import get_settings_view, replace_settings
from app.knowledge.routes import session_for_request
from app.security import owner_execution


router = APIRouter(prefix='/api', tags=['automation'], dependencies=[Depends(owner_execution)])
Database = Annotated[Session, Depends(session_for_request)]
Limit = Annotated[int, Query(ge=1, le=200)]
Before = Annotated[int | None, Query(ge=1, le=2147483647)]
RecordId = Annotated[int, Path(ge=1, le=2147483647)]
_DELIVERY_ENTITIES = {
    'morning': 'daily_plan', 'adaptation': 'daily_plan', 'evening': 'automation_report', 'weekly': 'automation_report',
    'deadline_reminder': 'task', 'event_reminder': 'event', 'review_reminder': 'learning_topic',
}


@router.get('/automation/settings')
def settings(response: Response, session: Database) -> SettingsView:
    view, response.headers['ETag'] = get_settings_view(session)
    return view


@router.put('/automation/settings')
def put_settings(config: AutomationConfig, request: Request, response: Response, session: Database,
                 if_match: Annotated[str | None, Header()] = None) -> SettingsView:
    if len(request.headers.getlist('if-match')) > 1:
        raise HTTPException(412, 'Supply one exact strong ETag in If-Match')
    view, response.headers['ETag'] = replace_settings(session, config, if_match)
    session.commit()
    return view


def _list(session, model, limit, before_id):
    statement = select(model).order_by(model.id.desc()).limit(limit)
    if before_id is not None:
        statement = statement.where(model.id < before_id)
    return list(session.scalars(statement))


def _detail(session, model, record_id):
    row = session.get(model, record_id)
    if row is None:
        raise HTTPException(404, 'Record not found')
    return row


@router.get('/automation/jobs')
def jobs(session: Database, limit: Limit = 50, before_id: Before = None) -> list[JobView]:
    return _list(session, AutomationJob, limit, before_id)


@router.get('/automation/jobs/{record_id}')
def job(record_id: RecordId, session: Database) -> JobView:
    return _detail(session, AutomationJob, record_id)


@router.get('/automation/reports/{record_id}')
def stored_report(record_id: RecordId, session: Database) -> ReportView:
    return _detail(session, AutomationReport, record_id)


@router.get('/notifications')
def notifications(session: Database, limit: Limit = 50, before_id: Before = None) -> list[NotificationView]:
    return _list(session, Notification, limit, before_id)


@router.post('/notifications/claim', response_model=NotificationClaim,
             responses={204: {'description': 'No notification ready'}})
def claim_notification(session: Database) -> NotificationClaim | Response:
    with session.begin():
        claim = claim_delivery(session, datetime.now(UTC))
        if claim is None:
            return Response(status_code=204)
        message = claim.message
        kind, entity_id = 'notice', None
        expected = _DELIVERY_ENTITIES.get(message.kind)
        if expected and message.entity_type == expected and message.entity_id is not None and message.entity_id > 0:
            kind, entity_id = message.kind, message.entity_id
        return NotificationClaim(id=message.id, kind=kind, entity_id=entity_id,
                                 attempt=claim.attempt, lease_until=claim.lease_until)


@router.post('/notifications/finish', status_code=204)
def finish_notification(finish: NotificationFinish, session: Database) -> Response:
    with session.begin():
        now = datetime.now(UTC)
        if finish.lease_until <= now or not finish_delivery(
            session, record_id=finish.id, attempt=finish.attempt, lease_until=finish.lease_until,
            delivered=finish.delivered, finished_at=now,
        ):
            raise HTTPException(409, 'Notification claim is no longer current')
    return Response(status_code=204)


@router.get('/notifications/{record_id}')
def notification(record_id: RecordId, session: Database) -> NotificationView:
    return _detail(session, Notification, record_id)
