"""Persistence for explicitly saved owner memory."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.database import Base


class MemoryEntry(Base):
    __tablename__ = "explicit_memory"
    __table_args__ = (
        CheckConstraint(
            "(kind IN ('fact','preference','observation') AND title IS NOT NULL AND content IS NOT NULL "
            "AND url IS NULL AND note_id IS NULL) OR "
            "(kind = 'reference' AND title IS NOT NULL AND content IS NULL AND url IS NOT NULL AND note_id IS NULL) OR "
            "(kind = 'note' AND title IS NULL AND content IS NULL AND url IS NULL AND note_id IS NOT NULL "
            "AND category_id IS NULL AND project_id IS NULL)",
            name="explicit_memory_kind_fields",
        ),
        CheckConstraint("source = 'owner_direct'", name="explicit_memory_owner_source"),
        CheckConstraint("version > 0", name="explicit_memory_version"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    source: Mapped[str] = mapped_column(String(16), server_default="owner_direct")
    title: Mapped[str | None] = mapped_column(String(200))
    content: Mapped[str | None] = mapped_column(String(8000))
    url: Mapped[str | None] = mapped_column(String(2083))
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id", ondelete="SET NULL"), index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"), index=True)
    note_id: Mapped[int | None] = mapped_column(ForeignKey("notes.id", ondelete="CASCADE"), unique=True)
    version: Mapped[int] = mapped_column(server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
