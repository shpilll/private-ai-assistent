"""Owner API for calendar settings, events, and availability."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from sqlalchemy.orm import Session

from app.knowledge.routes import session_for_request
from app.knowledge.schemas import LinkId
from app.policy import ExecutionContext
from app.scheduling.schemas import (
    AvailabilityBatch, AvailabilityPatch, AvailabilityView, CalendarDay, EventInput, EventPatch, EventView, LocalDate,
    SettingsPatch, SettingsView,
)
from app.scheduling.service import ScheduleService
from app.security import owner_execution


router = APIRouter(prefix='/api', tags=['scheduling'])


def _schedule_service(session: Annotated[Session, Depends(session_for_request)]) -> ScheduleService:
    return ScheduleService(session)


def _single_if_match(request: Request, if_match: Annotated[str | None, Header()] = None) -> str | None:
    if len(request.headers.getlist('if-match')) > 1:
        raise HTTPException(412, 'Supply one exact strong ETag in If-Match')
    return if_match


Owner = Annotated[ExecutionContext, Depends(owner_execution)]
Schedule = Annotated[ScheduleService, Depends(_schedule_service)]
IfMatch = Annotated[str | None, Depends(_single_if_match)]


@router.get('/schedule/settings')
def get_settings(response: Response, context: Owner, service: Schedule) -> SettingsView:
    view, response.headers['ETag'] = service.get_settings(context=context)
    return view


@router.patch('/schedule/settings')
def update_settings(data: SettingsPatch, response: Response, context: Owner, service: Schedule,
                    if_match: IfMatch) -> SettingsView:
    view, response.headers['ETag'] = service.update_settings(data, context=context, if_match=if_match)
    return view


@router.get('/schedule')
def calendar(start_date: LocalDate, end_date: LocalDate, context: Owner, service: Schedule) -> list[CalendarDay]:
    return service.calendar_days(start_date, end_date, context=context)


@router.get('/events')
def list_events(start_date: LocalDate, end_date: LocalDate, context: Owner, service: Schedule) -> list[EventView]:
    return service.list_events(start_date, end_date, context=context)


@router.post('/events', status_code=201)
def create_event(data: EventInput, response: Response, context: Owner, service: Schedule) -> EventView:
    view, response.headers['ETag'] = service.create_event(data, context=context)
    return view


@router.get('/events/{record_id}')
def get_event(record_id: LinkId, response: Response, context: Owner, service: Schedule) -> EventView:
    view, response.headers['ETag'] = service.get_event(record_id, context=context)
    return view


@router.patch('/events/{record_id}')
def update_event(record_id: LinkId, data: EventPatch, response: Response, context: Owner, service: Schedule,
                 if_match: IfMatch) -> EventView:
    view, response.headers['ETag'] = service.update_event(record_id, data, context=context, if_match=if_match)
    return view


@router.delete('/events/{record_id}', status_code=204)
def cancel_event(record_id: LinkId, context: Owner, service: Schedule, if_match: IfMatch) -> Response:
    service.cancel_event(record_id, context=context, if_match=if_match)
    return Response(status_code=204)


@router.get('/availability')
def list_availability(start_date: LocalDate, end_date: LocalDate, context: Owner,
                      service: Schedule) -> list[AvailabilityView]:
    return service.list_availability(start_date, end_date, context=context)


@router.post('/availability', status_code=201)
def create_availability(data: AvailabilityBatch, context: Owner, service: Schedule) -> list[AvailabilityView]:
    return service.create_availability(data, context=context)


@router.get('/availability/{record_id}')
def get_availability(record_id: LinkId, response: Response, context: Owner, service: Schedule) -> AvailabilityView:
    view, response.headers['ETag'] = service.get_availability(record_id, context=context)
    return view


@router.patch('/availability/{record_id}')
def update_availability(record_id: LinkId, data: AvailabilityPatch, response: Response, context: Owner,
                        service: Schedule, if_match: IfMatch) -> AvailabilityView:
    view, response.headers['ETag'] = service.update_availability(record_id, data, context=context, if_match=if_match)
    return view


@router.delete('/availability/{record_id}', status_code=204)
def delete_availability(record_id: LinkId, context: Owner, service: Schedule, if_match: IfMatch) -> Response:
    service.delete_availability(record_id, context=context, if_match=if_match)
    return Response(status_code=204)
