from datetime import date, datetime
from uuid import UUID, uuid4

from pgvector.sqlalchemy import Vector
from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text, UniqueConstraint, func, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.database import Base


class Record(Base):
    __abstract__ = True

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))


class Category(Record):
    __tablename__ = "categories"
    __table_args__ = (
        CheckConstraint("strategic_priority BETWEEN 1 AND 5", name="area_priority"),
        CheckConstraint("autonomy_level IN ('L0','L1','L2')", name="area_autonomy"),
    )

    strategic_priority: Mapped[int] = mapped_column(server_default="3")
    autonomy_level: Mapped[str] = mapped_column(String(2), server_default="L0")
    active: Mapped[bool] = mapped_column(server_default=true())


class Conversation(Base):
    __tablename__ = "conversations"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    title: Mapped[str] = mapped_column(String(120))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ChatTurn(Base):
    __tablename__ = "chat_turns"
    __table_args__ = (UniqueConstraint("conversation_id", "request_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    request_id: Mapped[UUID]
    prompt: Mapped[str] = mapped_column(Text)
    result: Mapped[dict] = mapped_column(JSONB)


class PendingDeletion(Base):
    __tablename__ = "pending_deletions"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    task_id: Mapped[int]
    version: Mapped[str]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ClassifiedRecord(Record):
    __abstract__ = True

    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id", ondelete="SET NULL"))


class Project(ClassifiedRecord):
    __tablename__ = "projects"
    __table_args__ = (CheckConstraint("status IN ('active','done','cancelled')", name="projects_status"),)

    status: Mapped[str] = mapped_column(String(16), server_default="active")
    goal_id: Mapped[int | None] = mapped_column(ForeignKey("goals.id", ondelete="SET NULL"))

    description: Mapped[str] = mapped_column(Text, server_default="")


class Goal(ClassifiedRecord):
    __tablename__ = "goals"
    __table_args__ = (CheckConstraint("status IN ('active','done','cancelled')", name="goals_status"),)

    status: Mapped[str] = mapped_column(String(16), server_default="active")
    success_criteria: Mapped[str] = mapped_column(Text, server_default="")

    description: Mapped[str] = mapped_column(Text, server_default="")
    target_date: Mapped[date | None]


TASK_STATES = "('inbox','todo','in_progress','waiting','deferred','done','cancelled')"
TASK_SOURCES = "('legacy_unknown','owner_direct','agent','scheduled','approved_proposal')"


class Task(ClassifiedRecord):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint(f"status IN {TASK_STATES}", name="task_status"),
        CheckConstraint("priority IN ('critical','high','normal','low')", name="task_priority"),
        CheckConstraint("estimated_minutes > 0", name="task_estimate"),
        CheckConstraint("version >= 1", name="task_version"),
        CheckConstraint(f"source IN {TASK_SOURCES}", name="task_source"),
    )

    description: Mapped[str] = mapped_column(Text, server_default="")
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"))
    goal_id: Mapped[int | None] = mapped_column(ForeignKey("goals.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(16), server_default="todo")
    priority: Mapped[str] = mapped_column(String(16), server_default="normal")
    due_date: Mapped[date | None]
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    estimated_minutes: Mapped[int | None]
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deferred_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    waiting_reason: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = mapped_column(server_default="1")
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), server_default=func.now())
    source: Mapped[str] = mapped_column(String(24), server_default="owner_direct")


CORE_MODELS = (Category, Goal, Project, Task)


class OperationAudit(Base):
    __tablename__ = "operation_audit"

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[UUID]
    origin: Mapped[str] = mapped_column(String(16))
    actor_class: Mapped[str] = mapped_column(String(24))
    operation: Mapped[str] = mapped_column(String(24))
    object_type: Mapped[str] = mapped_column(String(16))
    object_id: Mapped[int]
    result: Mapped[str] = mapped_column(String(16))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Proposal(Base):
    __tablename__ = "proposals"
    __table_args__ = (
        CheckConstraint("(operation IN ('plan_activate','owner_action') AND origin = 'owner_http') OR "
                        "(operation = 'plan_activate' AND origin = 'scheduled' AND actor = 'plan_worker' AND "
                        "allowed_actions = '[\"plan_adapt\"]'::jsonb AND allowed_area_ids = '[]'::jsonb) OR "
                        "(operation IN ('task_create','task_update','task_delete') AND origin IN ('agent','scheduled'))",
                        name="proposal_origin"),
        CheckConstraint("operation IN ('task_create','task_update','task_delete','plan_activate','owner_action')",
                        name="proposal_operation"),
        CheckConstraint("((operation = 'task_create') OR (operation = 'owner_action' "
                        "AND payload->>'operation' = 'propose_task')) = (target_id IS NULL)", name="proposal_target"),
        CheckConstraint("(operation IN ('plan_activate','owner_action')) = (area_id IS NULL)", name="proposal_area"),
        CheckConstraint("status IN ('pending','approved','rejected','expired','conflict')", name="proposal_status"),
        CheckConstraint("(status = 'pending') = (decided_at IS NULL)", name="proposal_decision_time"),
        CheckConstraint("(status = 'approved' AND operation IN ('task_create','task_update','task_delete')) "
                        "= (result_task_id IS NOT NULL) AND "
                        "(status = 'approved' AND operation = 'plan_activate') = (result_plan_id IS NOT NULL) AND "
                        "(result_plan_id IS NULL OR result_plan_id = target_id) AND "
                        "(status = 'approved' AND operation = 'owner_action') = (result_object_id IS NOT NULL) AND "
                        "(result_object_id IS NULL) = (result_object_type IS NULL) AND "
                        "(result_object_id IS NULL OR (result_object_id > 0 "
                        "AND (target_id IS NULL OR result_object_id = target_id) "
                        "AND result_object_type = CASE payload->>'operation' "
                        "WHEN 'update_goal' THEN 'goal' WHEN 'propose_memory_deletion' THEN 'memory' ELSE 'task' END))",
                        name="proposal_result"),
        CheckConstraint("expires_at > created_at", name="proposal_expiry"),
        CheckConstraint("jsonb_typeof(payload) = 'object'", name="proposal_payload_object"),
        CheckConstraint("operation <> 'owner_action' OR COALESCE(payload->>'operation' IN "
                        "('propose_task','propose_task_deletion','update_goal','propose_memory_deletion'), false)",
                        name="proposal_owner_action"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    request_id: Mapped[UUID]
    origin: Mapped[str] = mapped_column(String(16))
    actor: Mapped[str] = mapped_column(Text)
    allowed_actions: Mapped[list[str]] = mapped_column(JSONB)
    allowed_area_ids: Mapped[list[int]] = mapped_column(JSONB)
    operation: Mapped[str] = mapped_column(String(16))
    # Keep historical identity even if the core record is deleted.
    target_id: Mapped[int | None]
    area_id: Mapped[int | None]
    payload: Mapped[dict] = mapped_column(JSONB)
    reason: Mapped[str] = mapped_column(String(500))
    expected_versions: Mapped[dict[str, str]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result_task_id: Mapped[int | None]
    result_plan_id: Mapped[int | None]
    result_object_id: Mapped[int | None]
    result_object_type: Mapped[str | None] = mapped_column(String(16))


class WorkflowReceipt(Base):
    __tablename__ = "workflow_receipts"
    __table_args__ = (
        CheckConstraint("origin IN ('agent','scheduled','owner_http') AND "
                        "(origin <> 'owner_http' OR "
                        "(proposal_id IS NOT NULL AND scenario_key IS NULL AND proposal_digest IS NOT NULL))",
                        name="receipt_origin"),
        CheckConstraint("num_nonnulls(proposal_id, task_id) = 1", name="receipt_result"),
        UniqueConstraint("proposal_id", name="receipt_proposal"),
        CheckConstraint("proposal_digest IS NULL OR proposal_id IS NOT NULL", name="receipt_proposal_digest"),
    )

    origin: Mapped[str] = mapped_column(String(16), primary_key=True)
    request_id: Mapped[UUID] = mapped_column(primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    proposal_digest: Mapped[str | None] = mapped_column(String(64))
    scenario_key: Mapped[str | None] = mapped_column(String(64), index=True)
    proposal_id: Mapped[UUID | None] = mapped_column(ForeignKey("proposals.id"))
    task_id: Mapped[int | None]


class TaskStatusHistory(Base):
    __tablename__ = "task_status_history"
    __table_args__ = (
        CheckConstraint(f"from_status IN {TASK_STATES}", name="history_from_status"),
        CheckConstraint(f"to_status IN {TASK_STATES}", name="history_to_status"),
        CheckConstraint("from_status <> to_status", name="history_status_change"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"))
    from_status: Mapped[str] = mapped_column(String(16))
    to_status: Mapped[str] = mapped_column(String(16))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Indexable:
    revision: Mapped[int] = mapped_column(server_default="1")
    index_state: Mapped[str] = mapped_column(server_default="pending")
    profile: Mapped[str | None]
    index_error: Mapped[str | None]

    def invalidate(self):
        self.revision += 1
        self.index_state = "pending"
        self.index_error = None


class Note(Indexable, ClassifiedRecord):
    __tablename__ = "notes"

    body: Mapped[str] = mapped_column(Text)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"))
    version: Mapped[int] = mapped_column(server_default="1")
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Document(Indexable, ClassifiedRecord):
    __tablename__ = "documents"

    body: Mapped[str] = mapped_column(Text, deferred=True)


class Chunk(Base):
    __tablename__ = "chunks"
    __table_args__ = (
        CheckConstraint("num_nonnulls(note_id, document_id) = 1", name="chunk_source"),
        UniqueConstraint("note_id", "start"), UniqueConstraint("document_id", "start"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    note_id: Mapped[int | None] = mapped_column(ForeignKey("notes.id", ondelete="CASCADE"))
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"))
    start: Mapped[int]
    text: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float]] = mapped_column(Vector(1536))
