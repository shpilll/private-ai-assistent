"""Persistent daily plan revisions."""

from datetime import date, datetime

from sqlalchemy import CheckConstraint, Index, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.database import Base
from app.scheduling.models import UtcDateTime


class DailyPlan(Base):
    __tablename__ = 'daily_plans'
    __table_args__ = (
        UniqueConstraint('local_date', 'revision', name='daily_plans_date_revision'),
        Index('daily_plans_one_active', 'local_date', unique=True, postgresql_where=text("status = 'active'")),
        CheckConstraint('revision >= 1 AND version >= 1', name='daily_plans_positive_revision_version'),
        CheckConstraint('base_active_revision > 0 AND base_active_revision < revision', name='daily_plans_base_revision'),
        CheckConstraint("status IN ('draft', 'active', 'superseded', 'closed')", name='daily_plans_status'),
        CheckConstraint("(status = 'draft') = (approved_at IS NULL)", name='daily_plans_approval_time'),
        CheckConstraint("(status = 'closed') = (closed_at IS NOT NULL)", name='daily_plans_close_time'),
        CheckConstraint("isfinite(local_date) AND timezone <> ''", name='daily_plans_date_zone'),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    local_date: Mapped[date]
    timezone: Mapped[str] = mapped_column(String(255))
    revision: Mapped[int]
    version: Mapped[int] = mapped_column(server_default=text('1'))
    status: Mapped[str] = mapped_column(String(16), server_default=text("'draft'"))
    base_active_revision: Mapped[int | None]
    captured_context: Mapped[dict] = mapped_column(JSONB)
    content: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), server_default=func.now())
    approved_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    closed_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
