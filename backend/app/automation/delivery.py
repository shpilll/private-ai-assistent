"""Outbox delivery with short claims and attempt-fenced acknowledgments."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from time import monotonic

from sqlalchemy import or_, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.automation.models import MAX_ATTEMPTS, Notification
from app.automation.queue import insert_once, retry_delay, utc_instant


LEASE_DURATION = timedelta(minutes=5)
_METADATA_CODE = re.compile(r'[a-z][a-z0-9_]{0,31}')


@dataclass(frozen=True)
class DeliveryMessage:
    id: int
    key: str
    kind: str
    entity_type: str | None
    entity_id: int | None
    payload: dict


@dataclass(frozen=True)
class DeliveryClaim:
    message: DeliveryMessage
    attempt: int
    lease_until: datetime


def enqueue_notification(session: Session, *, kind: str, key: str, entity_type: str | None,
                         entity_id: int | None, payload: dict, expires_at: datetime) -> Notification:
    expires_at = utc_instant(expires_at)
    if not key or not _METADATA_CODE.fullmatch(kind) or (
        entity_type is not None and not _METADATA_CODE.fullmatch(entity_type)
    ):
        raise ValueError('Invalid notification key or metadata code')
    return insert_once(session, Notification, dict(kind=kind, key=key, entity_type=entity_type,
                                                   entity_id=entity_id, payload=payload, expires_at=expires_at))


def claim_delivery(session: Session, now: datetime) -> DeliveryClaim | None:
    now = utc_instant(now)
    available_lease = or_(Notification.lease_until.is_(None), Notification.lease_until <= now)
    terminal = list(session.scalars(select(Notification).where(
        Notification.state == 'pending', available_lease,
        or_(Notification.expires_at <= now, Notification.attempts >= MAX_ATTEMPTS)
    ).order_by(Notification.expires_at, Notification.id).limit(50).with_for_update(skip_locked=True)))
    for row in terminal:
        row.state = 'skipped' if row.expires_at <= now else 'failed'
        row.lease_until = None
    row = session.scalar(select(Notification).where(
        Notification.state == 'pending', available_lease,
        Notification.expires_at > now, Notification.attempts < MAX_ATTEMPTS,
        or_(Notification.available_at.is_(None), Notification.available_at <= now)
    ).order_by(Notification.available_at.nulls_first(), Notification.id).limit(1).with_for_update(skip_locked=True))
    if row is None:
        return None
    row.attempts += 1
    row.lease_until = now + LEASE_DURATION
    message = DeliveryMessage(row.id, row.key, row.kind, row.entity_type, row.entity_id, row.payload)
    return DeliveryClaim(message, row.attempts, row.lease_until)


def finish_delivery(session: Session, *, record_id: int, attempt: int, lease_until: datetime,
                    delivered: bool, finished_at: datetime) -> bool:
    available_at = None
    if delivered:
        state = 'done'
    elif attempt == MAX_ATTEMPTS:
        state = 'failed'
    else:
        state = 'pending'
        available_at = utc_instant(finished_at) + retry_delay(attempt)
    return session.scalar(update(Notification).where(
        Notification.id == record_id, Notification.state == 'pending',
        Notification.attempts == attempt, Notification.lease_until == lease_until,
    ).values(state=state, lease_until=None, available_at=available_at).returning(Notification.id)) is not None


def deliver_one(engine: Engine, transport: Callable[[DeliveryMessage], None] | None,
                *, now: datetime, monotonic_clock: Callable[[], float] = monotonic) -> bool:
    """Attempt a send with a stable idempotency key and no open database transaction."""
    now = utc_instant(now)
    if transport is None:
        return False
    started_at = monotonic_clock()

    with Session(engine) as session, session.begin():
        claim = claim_delivery(session, now)
    if claim is None:
        return False

    finished_at = now
    try:
        transport(claim.message)
    except Exception:
        delivered = False
        if claim.attempt < MAX_ATTEMPTS:
            finished_at += timedelta(seconds=monotonic_clock() - started_at)
    else:
        delivered = True

    with Session(engine) as session, session.begin():
        finish_delivery(session, record_id=claim.message.id, attempt=claim.attempt, lease_until=claim.lease_until,
                        delivered=delivered, finished_at=finished_at)
    return True
