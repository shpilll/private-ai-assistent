"""Owner API for bounded, deterministic reports."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.analytics.service import build_report, report_period
from app.knowledge.routes import session_for_request
from app.knowledge.service import acquire_core_lock
from app.scheduling.models import SchedulingSettings
from app.scheduling.schemas import LocalDate
from app.security import owner_execution


router = APIRouter(prefix='/api', tags=['analytics'], dependencies=[Depends(owner_execution)])
Database = Annotated[Session, Depends(session_for_request)]


@router.get('/analytics')
def analytics(session: Database, period: Literal['day', 'week', 'month', 'custom'] = 'day',
              anchor: Annotated[LocalDate | None, Query(alias='date')] = None,
              start_date: LocalDate | None = None, end_date: LocalDate | None = None) -> dict:
    now = datetime.now(UTC)
    if period != 'custom' and anchor is None:
        acquire_core_lock(session, shared=True)
        zone = session.scalar(select(SchedulingSettings.timezone).where(SchedulingSettings.id == 1)) or 'UTC'
        anchor = now.astimezone(ZoneInfo(zone)).date()
    start, end = report_period(period, anchor=anchor, start_date=start_date, end_date=end_date)
    return build_report(session, start_date=start, end_date=end, now=now)
