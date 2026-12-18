"""Claim and execute database-only automation effects atomically."""

from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from time import monotonic

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.automation.models import JOB_KINDS, MAX_ATTEMPTS, AutomationJob


def utc_instant(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError('Automation timestamps require a UTC offset')
    return value.astimezone(UTC)


def retry_delay(attempts: int) -> timedelta:
    return timedelta(minutes=2 ** (attempts - 1))


def insert_once(session: Session, model, values: dict):
    statement = insert(model).values(**values).on_conflict_do_nothing(index_elements=[model.key]).returning(model)
    row = session.scalar(statement)
    if row is not None:
        return row
    return session.scalars(select(model).where(model.key == values['key'])).one()


def enqueue_job(session: Session, *, kind: str, key: str, due_at: datetime, expires_at: datetime,
                payload: dict) -> AutomationJob:
    due_at = utc_instant(due_at)
    expires_at = utc_instant(expires_at)
    if kind not in JOB_KINDS or due_at >= expires_at or not key:
        raise ValueError('Invalid automation kind, key or time window')
    return insert_once(session, AutomationJob, dict(kind=kind, key=key, due_at=due_at, expires_at=expires_at,
                                                   available_at=due_at, payload=payload))


def _skip_expired(session: Session, now: datetime) -> bool:
    rows = list(session.scalars(select(AutomationJob).where(
        AutomationJob.state == 'pending', AutomationJob.expires_at <= now
    ).order_by(AutomationJob.expires_at, AutomationJob.id).limit(50).with_for_update(skip_locked=True)))
    for row in rows:
        row.state = 'skipped'
    return bool(rows)


def run_one(engine: Engine, handlers: Mapping[str, Callable[[Session, AutomationJob], bool | None]],
            *, now: datetime, monotonic_clock: Callable[[], float] = monotonic) -> bool:
    """Process one due job. A handler can return False to record a deliberate skip."""
    now = utc_instant(now)
    started_at = monotonic_clock()
    with Session(engine) as session, session.begin():
        skipped = _skip_expired(session, now)
        row = session.scalar(select(AutomationJob).where(
            AutomationJob.state == 'pending', AutomationJob.available_at <= now, AutomationJob.expires_at > now
        ).order_by(AutomationJob.available_at, AutomationJob.id).limit(1).with_for_update(skip_locked=True))
        if row is None:
            return skipped

        handler = handlers[row.kind]
        row.attempts += 1
        try:
            with session.begin_nested():
                outcome = handler(session, row)
        except Exception as exc:
            if isinstance(exc, DBAPIError) and (
                exc.connection_invalidated or getattr(exc.orig, 'sqlstate', None) in {'40001', '40P01'}
            ):
                raise
            if row.attempts == MAX_ATTEMPTS:
                row.state = 'failed'
            else:
                elapsed = timedelta(seconds=monotonic_clock() - started_at)
                row.available_at = now + elapsed + retry_delay(row.attempts)
        else:
            row.state = 'skipped' if outcome is False else 'done'
        return True
