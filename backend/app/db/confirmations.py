from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import literal_column, select
from sqlalchemy.orm import Session

from app.db.models import PendingDeletion, Task
from app.db.records import RecordMissing
from app.knowledge.service import CoreService, Operation, acquire_core_lock, resource_etag
from app.policy import ExecutionContext, Origin


class ConfirmationConflict(Exception):
    pass


def _task_version(db: Session, task_id: int):
    # PostgreSQL changes xmin on every UPDATE, including foreign-key actions.
    row = db.execute(select(Task, literal_column("xmin::text")).where(Task.id == task_id)
                     .with_for_update().execution_options(populate_existing=True)).one_or_none()
    if row is None:
        raise RecordMissing()
    return row


def decide_deletion(db: Session, action_id: UUID, confirm: bool, *, context: ExecutionContext):
    if not isinstance(context, ExecutionContext) or context.origin is not Origin.OWNER_HTTP:
        raise HTTPException(403, "Owner execution context required")
    try:
        # Match the order of proposal decisions: shared lock, decision row, then target.
        acquire_core_lock(db)
        action = db.get(PendingDeletion, action_id, with_for_update=True, populate_existing=True)
        if action is None:
            raise RecordMissing()
        if action.expires_at <= datetime.now(timezone.utc):
            raise ConfirmationConflict("Confirmation expired")
        task_id = action.task_id
        if confirm:
            task, version = _task_version(db, task_id)
            if version != action.version:
                raise ConfirmationConflict("Task has changed since the deletion request")
            core = CoreService(db, Task)
            command = core.prepare(Operation.DELETE, record_id=task_id)
            core.apply(command, context, if_match=resource_etag(task))
        db.delete(action)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"status": "deleted" if confirm else "cancelled", "task_id": task_id}
