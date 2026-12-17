"""Actual-time ledger records."""

from datetime import date, datetime

from sqlalchemy import CheckConstraint, Date, ForeignKey, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.database import Base
from app.scheduling.models import UtcDateTime


class Activity(Base):
    __tablename__ = 'activities'
    __table_args__ = (
        CheckConstraint('version >= 1', name='activity_version'),
        CheckConstraint("source IN ('manual', 'timer')", name='activity_source'),
        CheckConstraint("state IN ('recorded', 'running', 'cancelled')", name='activity_state'),
        CheckConstraint(
            "state <> 'running' OR "
            "(source = 'timer' AND started_at IS NOT NULL AND ended_at IS NULL AND local_date IS NULL)",
            name='activity_running',
        ),
        CheckConstraint(
            "((local_date IS NULL AND day_start_at IS NULL AND day_end_at IS NULL) OR "
            "(local_date IS NOT NULL AND isfinite(local_date) AND "
            "day_start_at IS NOT NULL AND day_end_at IS NOT NULL AND "
            "isfinite(day_start_at) AND isfinite(day_end_at) AND day_start_at < day_end_at))",
            name='activity_local_day',
        ),
        CheckConstraint(
            "((started_at IS NULL AND ended_at IS NULL AND "
            "((local_date IS NOT NULL AND duration_seconds IS NOT NULL AND duration_seconds > 0) OR "
            "(local_date IS NULL AND duration_seconds IS NULL))) OR "
            "(started_at IS NOT NULL AND isfinite(started_at) AND "
            "date_trunc('second', started_at) = started_at AND local_date IS NULL AND "
            "((ended_at IS NULL AND duration_seconds IS NULL AND source = 'timer' AND state <> 'recorded') OR "
            "(ended_at IS NOT NULL AND isfinite(ended_at) AND ended_at > started_at AND "
            "duration_seconds IS NOT NULL AND duration_seconds = extract(epoch FROM ended_at - started_at)))))",
            name='activity_timing',
        ),
        Index('ix_activity_running', 'state', unique=True, postgresql_where=text("state = 'running'")),
        Index('ix_activity_exact', 'started_at', postgresql_where=text("state <> 'cancelled'")),
        Index('ix_activity_reported_day', 'day_start_at', postgresql_where=text("state <> 'cancelled'")),
        Index('ix_activity_task', 'task_id', 'id'),
        Index('ix_activity_category', 'category_id', 'id'),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int | None] = mapped_column(ForeignKey('tasks.id', ondelete='SET NULL'))
    category_id: Mapped[int | None] = mapped_column(ForeignKey('categories.id', ondelete='SET NULL'))
    learning_topic_id: Mapped[int | None] = mapped_column(
        ForeignKey('learning_topics.id', name='fk_activities_learning_topic', ondelete='SET NULL'), index=True,
    )
    started_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    ended_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    local_date: Mapped[date | None] = mapped_column(Date)
    day_start_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    day_end_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    duration_seconds: Mapped[int | None]
    outcome: Mapped[str | None] = mapped_column(String(2000))
    comment: Mapped[str | None] = mapped_column(String(4000))
    source: Mapped[str] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())
    version: Mapped[int] = mapped_column(server_default=text('1'))
