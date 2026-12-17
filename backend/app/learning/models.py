"""Persisted owner roadmaps and topics."""

from datetime import date, datetime

from sqlalchemy import CheckConstraint, Date, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.db.database import Base
from app.scheduling.models import UtcDateTime


class LearningRecord:
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(String(4000))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())
    version: Mapped[int] = mapped_column(server_default='1')


class LearningRoadmap(LearningRecord, Base):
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


class LearningTopic(LearningRecord, Base):
    __tablename__ = 'learning_topics'
    __table_args__ = (
        CheckConstraint('position >= 0', name='learning_topic_position'),
        CheckConstraint('parent_id IS NULL OR parent_id <> id', name='learning_topic_not_own_parent'),
        CheckConstraint('version >= 1', name='learning_topic_version'),
        Index('ix_learning_topics_roadmap_order', 'roadmap_id', 'position', 'id'),
    )

    roadmap_id: Mapped[int] = mapped_column(ForeignKey('learning_roadmaps.id', ondelete='RESTRICT'))
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey('learning_topics.id', ondelete='RESTRICT'), index=True,
    )
    position: Mapped[int]
    status: Mapped[str] = mapped_column(String(24))
    archived: Mapped[bool] = mapped_column(server_default='false')
    last_studied_on: Mapped[date | None] = mapped_column(Date)
    next_review_on: Mapped[date | None] = mapped_column(Date)
    # Exact historical identifiers may outlive their targets.
    linked_task_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer))
    linked_note_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer))
    linked_document_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer))
