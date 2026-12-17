"""Persisted owner roadmaps and topics."""

from datetime import date, datetime

from sqlalchemy import CheckConstraint, Date, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.db.database import Base
from app.scheduling.models import UtcDateTime


TOPIC_STATES = "('not_started', 'in_progress', 'mastered', 'needs_review')"


class LearningResource:
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(String(4000))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())
    version: Mapped[int] = mapped_column(server_default='1')


class LearningRoadmap(LearningResource, Base):
    __tablename__ = 'learning_roadmaps'
    __table_args__ = (
        CheckConstraint("status IN ('draft', 'active', 'archived')", name='learning_roadmap_status'),
        CheckConstraint('version >= 1', name='learning_roadmap_version'),
    )

    category_id: Mapped[int | None] = mapped_column(
        ForeignKey('categories.id', ondelete='SET NULL'), index=True,
    )
    learning_goal: Mapped[str] = mapped_column(String(4000))
    status: Mapped[str] = mapped_column(String(16))


class LearningTopic(LearningResource, Base):
    __tablename__ = 'learning_topics'
    __table_args__ = (
        CheckConstraint('position >= 0', name='learning_topic_position'),
        CheckConstraint('parent_id IS NULL OR parent_id <> id', name='learning_topic_not_own_parent'),
        CheckConstraint('version >= 1', name='learning_topic_version'),
        CheckConstraint(f'status IN {TOPIC_STATES}', name='learning_topic_status'),
        Index('ix_learning_topics_roadmap_order', 'roadmap_id', 'position', 'id'),
    )

    roadmap_id: Mapped[int] = mapped_column(ForeignKey('learning_roadmaps.id', ondelete='RESTRICT'))
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey('learning_topics.id', ondelete='RESTRICT'), index=True,
    )
    position: Mapped[int]
    status: Mapped[str] = mapped_column(String(24))
    archived: Mapped[bool] = mapped_column(server_default='false')
    review_task_id: Mapped[int | None] = mapped_column(ForeignKey('tasks.id', ondelete='SET NULL'), index=True)
    last_studied_on: Mapped[date | None] = mapped_column(Date)
    next_review_on: Mapped[date | None] = mapped_column(Date)
    # Exact historical identifiers may outlive their targets.
    linked_task_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer))
    linked_note_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer))
    linked_document_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer))


class LearningRecord(Base):
    __tablename__ = 'learning_records'
    __table_args__ = (
        CheckConstraint("kind IN ('study', 'review')", name='learning_record_kind'),
        CheckConstraint(f'previous_status IN {TOPIC_STATES}', name='learning_record_previous_status'),
        CheckConstraint(f'status IN {TOPIC_STATES}', name='learning_record_status'),
        Index('ix_learning_records_topic_date', 'topic_id', 'local_date', 'id'),
        Index('ix_learning_records_date', 'local_date', 'id'),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    topic_id: Mapped[int] = mapped_column(ForeignKey('learning_topics.id', ondelete='RESTRICT'))
    kind: Mapped[str] = mapped_column(String(8))
    local_date: Mapped[date] = mapped_column(Date)
    previous_status: Mapped[str] = mapped_column(String(24))
    status: Mapped[str] = mapped_column(String(24))
    result: Mapped[str | None] = mapped_column(String(4000))
    gaps: Mapped[str | None] = mapped_column(String(4000))
    comment: Mapped[str | None] = mapped_column(String(4000))
    review_instructions: Mapped[str | None] = mapped_column(String(4000))
    next_review_on: Mapped[date | None] = mapped_column(Date)
    review_task_id: Mapped[int | None]
    linked_task_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer))
    linked_note_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer))
    linked_document_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
