"""Durable automation settings, internal work, and notification inbox."""

from datetime import date, datetime

from sqlalchemy import CheckConstraint, DateTime, Index, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.database import Base


JOB_KINDS = ('morning', 'reminder', 'adaptation', 'evening', 'weekly')
STATES = ('pending', 'done', 'failed', 'skipped')
MAX_ATTEMPTS = 3


class AutomationSettings(Base):
    __tablename__ = 'automation_settings'
    __table_args__ = (
        CheckConstraint('id = 1', name='automation_settings_singleton'),
        CheckConstraint('version >= 1', name='automation_settings_version'),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    config: Mapped[dict] = mapped_column(JSONB)
    version: Mapped[int]


class AutomationJob(Base):
    __tablename__ = 'automation_jobs'
    __table_args__ = (
        CheckConstraint(f'kind IN {JOB_KINDS}', name='automation_jobs_kind'),
        CheckConstraint(f'state IN {STATES}', name='automation_jobs_state'),
        CheckConstraint(f'attempts BETWEEN 0 AND {MAX_ATTEMPTS}', name='automation_jobs_attempts'),
        CheckConstraint('due_at < expires_at', name='automation_jobs_duration'),
        Index('ix_automation_jobs_ready', 'available_at', 'id', postgresql_where=text("state = 'pending'")),
        Index('ix_automation_jobs_expiry', 'expires_at', 'id', postgresql_where=text("state = 'pending'")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    key: Mapped[str] = mapped_column(String(255), unique=True)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict] = mapped_column(JSONB)
    state: Mapped[str] = mapped_column(String(16), default='pending')
    attempts: Mapped[int] = mapped_column(default=0)


class Notification(Base):
    __tablename__ = 'notifications'
    __table_args__ = (
        CheckConstraint(f'state IN {STATES}', name='notifications_state'),
        CheckConstraint(f'attempts BETWEEN 0 AND {MAX_ATTEMPTS}', name='notifications_attempts'),
        CheckConstraint('(entity_type IS NULL) = (entity_id IS NULL)', name='notifications_entity_pair'),
        CheckConstraint("lease_until IS NULL OR state = 'pending'", name='notifications_pending_lease'),
        Index('ix_notifications_ready', 'available_at', 'id', postgresql_where=text("state = 'pending'")),
        Index('ix_notifications_expiry', 'expires_at', 'id', postgresql_where=text("state = 'pending'")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    key: Mapped[str] = mapped_column(String(255), unique=True)
    entity_type: Mapped[str | None] = mapped_column(String(32))
    entity_id: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text('now()'))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict] = mapped_column(JSONB)
    state: Mapped[str] = mapped_column(String(16), default='pending')
    attempts: Mapped[int] = mapped_column(default=0)


class AutomationReport(Base):
    __tablename__ = 'automation_reports'
    __table_args__ = (
        CheckConstraint("kind IN ('evening', 'weekly')", name='automation_reports_kind'),
        CheckConstraint("jsonb_typeof(report) = 'object'", name='automation_reports_object'),
        UniqueConstraint('kind', 'local_date', name='automation_reports_occurrence'),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    local_date: Mapped[date]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    report: Mapped[dict] = mapped_column(JSONB)
