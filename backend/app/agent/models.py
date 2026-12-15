"""Persistent, content-free results of direct owner commands."""

from uuid import UUID

from sqlalchemy import CheckConstraint, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.database import Base


class AgentCommandReceipt(Base):
    __tablename__ = 'agent_command_receipts'
    __table_args__ = (
        CheckConstraint("jsonb_typeof(result) = 'array' AND jsonb_array_length(result) BETWEEN 1 AND 8",
                        name='agent_command_result_array'),
    )

    request_id: Mapped[UUID] = mapped_column(primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    result: Mapped[list[dict]] = mapped_column(JSONB)
