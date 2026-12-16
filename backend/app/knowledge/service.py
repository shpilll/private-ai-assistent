"""Core reads and authorized commands sharing one PostgreSQL transaction lock."""

from collections.abc import Mapping
from dataclasses import InitVar, dataclass
from datetime import datetime, timezone
from enum import StrEnum
import hashlib
import json
from types import MappingProxyType

from fastapi import HTTPException
from pydantic import TypeAdapter
from sqlalchemy import inspect, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import CORE_MODELS, Category, Goal, OperationAudit, Project, Record, Task, TaskStatusHistory
from app.db.records import Records, InvalidReference
from app.knowledge import schemas
from app.policy import Action, AreaPolicy, ExecutionContext, Origin, Outcome, decide

SCHEMAS = {
    Category: (schemas.CategoryInput, schemas.CategoryPatch),
    Goal: (schemas.GoalInput, schemas.GoalPatch),
    Project: (schemas.ProjectInput, schemas.ProjectPatch),
    Task: (schemas.TaskInput, schemas.TaskPatch),
}
_LINKS = {"category_id": Category, "project_id": Project, "goal_id": Goal}
_AREA_POLICY_FIELDS = {"strategic_priority", "autonomy_level", "active"}
_SCOPED_CREATE_SENSITIVE_FIELDS = ("due_date", "due_at", "deferred_until", "waiting_reason")
_ACTOR_CLASSES = {
    Origin.OWNER_HTTP: "owner", Origin.AGENT: "agent",
    Origin.SCHEDULED: "scheduled", Origin.APPROVAL: "approval_executor",
}
_TASK_SOURCES = {
    Origin.OWNER_HTTP: "owner_direct", Origin.AGENT: "agent",
    Origin.SCHEDULED: "scheduled", Origin.APPROVAL: "approved_proposal",
}
_OBJECT_TYPES = {Category: "category", Goal: "goal", Project: "project", Task: "task"}
_COMMAND_PREPARER = object()


class Operation(StrEnum):
    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"


@dataclass(frozen=True, slots=True)
class CoreCommand:
    operation: Operation
    model: type[Record]
    record_id: int | None
    values: Mapping
    _preparer: InitVar[object]

    def __post_init__(self, _preparer: object):
        if _preparer is not _COMMAND_PREPARER:
            raise TypeError("Use CoreService.prepare to validate commands")

    @property
    def action(self) -> Action:
        if self.model is Task:
            return Action(f"task_{self.operation}")
        if (self.model is Category and self.operation is Operation.UPDATE
                and _AREA_POLICY_FIELDS & self.values.keys()):
            return Action.AREA_POLICY_UPDATE
        return Action(f"core_{self.operation}")


@dataclass(frozen=True, slots=True)
class CommandPolicy:
    action: Action
    area: AreaPolicy | None
    sensitive: bool
    outcome: Outcome


def acquire_core_lock(session: Session, *, shared: bool = False) -> None:
    """Serialize mutations and let read-only snapshots share the same lock."""
    function = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    session.execute(text(f"SELECT {function}(1731186511, 1)"))


def resource_etag(row):
    """Strong, resource-specific validator of all persisted representation fields."""
    values = {column.key: getattr(row, column.key) for column in inspect(type(row)).columns}
    return strong_etag(row.__tablename__, values)


def strong_etag(resource: str, values: Mapping) -> str:
    payload = json.dumps([resource, values], sort_keys=True, default=str).encode()
    return '"' + hashlib.sha256(payload).hexdigest() + '"'


def _reference(session: Session, model: type[Record], record_id: int | None):
    if record_id is None:
        return None
    # The lock orders writes. Refresh ORM instances retained by the caller too.
    row = session.get(model, record_id, populate_existing=True)
    if row is None:
        raise InvalidReference()
    return row


class _EffectiveAreas:
    def __init__(self, session: Session):
        self.session = session
        self.goals = {}
        self.projects = {}

    def goal(self, goal_id):
        if goal_id not in self.goals:
            goal = _reference(self.session, Goal, goal_id)
            self.goals[goal_id] = goal.category_id if goal is not None else None
        return {self.goals[goal_id]} - {None}

    def project(self, project_id):
        if project_id not in self.projects:
            project = _reference(self.session, Project, project_id)
            self.projects[project_id] = (
                ({project.category_id} - {None}) | self.goal(project.goal_id)
                if project is not None else set()
            )
        return self.projects[project_id]

    def task(self, links: Mapping[str, int | None]) -> int | None:
        areas = (({links.get("category_id")} - {None}) | self.goal(links.get("goal_id"))
                 | self.project(links.get("project_id")))
        return self.single(areas)

    @staticmethod
    def single(areas: set[int]) -> int | None:
        if len(areas) > 1:
            raise HTTPException(422, "Linked records must have a consistent effective area")
        return next(iter(areas), None)


def resolve_task_area(session: Session, links: Mapping[str, int | None]) -> AreaPolicy | None:
    """Resolve validated task links and read fresh policy under the core lock."""
    acquire_core_lock(session)
    return _area_policy(session, _EffectiveAreas(session).task(links))


def _area_policy(session: Session, area_id: int | None) -> AreaPolicy | None:
    area = _reference(session, Category, area_id)
    return AreaPolicy(area.id, area.active, area.autonomy_level) if area is not None else None


class CoreService(Records):
    def __init__(self, session: Session, model: type[Record]):
        if model not in CORE_MODELS:
            raise ValueError("Command service requires a registered core model")
        super().__init__(session, model)

    def prepare(self, operation: Operation, *, record_id: int | None = None,
                values: Mapping | None = None) -> CoreCommand:
        """Validate a registered command without accessing the database."""
        if not isinstance(operation, Operation):
            raise ValueError("No such core operation")
        if operation is Operation.CREATE:
            if record_id is not None:
                raise ValueError("Creation does not take a target ID")
            validated = SCHEMAS[self.model][0].model_validate(dict(values or {})).model_dump()
        else:
            record_id = TypeAdapter(schemas.LinkId).validate_python(record_id)
            if operation is Operation.UPDATE:
                validated = TypeAdapter(SCHEMAS[self.model][1]).validate_python(dict(values or {}))
            else:
                if values:
                    raise ValueError("Deletion does not take mutation fields")
                validated = {}
        return CoreCommand(operation, self.model, record_id, MappingProxyType(validated), _COMMAND_PREPARER)

    def assess(self, command: CoreCommand, context: ExecutionContext) -> CommandPolicy:
        """Resolve current policy under the core lock without applying the command."""
        assessment, _ = self._inspect(command, context)
        return assessment

    def review_owner_command(self, command: CoreCommand, context: ExecutionContext, *, if_match: str | None):
        """Validate an owner's exact proposal against the live target and links."""
        if not isinstance(context, ExecutionContext) or context.origin is not Origin.OWNER_HTTP:
            raise HTTPException(403, "Owner execution context required")
        _, row = self._inspect(command, context)
        if row is not None:
            self._confirm(row, if_match)
        if command.operation is Operation.CREATE:
            self._references(command.values)
            self._validate_area(command.values)
        elif command.operation is Operation.UPDATE:
            self._validated_changes(row, command.values)
        return row

    def apply(self, command: CoreCommand, context: ExecutionContext, *, if_match: str | None = None,
              require_if_match: bool = False):
        """Apply an owner command inside the caller's transaction."""
        if not isinstance(context, ExecutionContext) or context.origin is not Origin.OWNER_HTTP:
            raise HTTPException(403, "Owner execution context required")
        return self._apply(command, context, if_match=if_match, require_if_match=require_if_match)

    def _apply(self, command: CoreCommand, context: ExecutionContext, *, if_match: str | None = None,
               require_if_match: bool = False):
        """Authorize, apply, and audit inside the caller's transaction.

        ProposalService owns scoped receipts and deduplication and validates the
        locked proposal and exact stored command before approval execution.
        """
        assessment, row = self._inspect(command, context)
        if assessment.outcome is Outcome.REQUIRE_APPROVAL and context.origin is Origin.OWNER_HTTP:
            self._confirm(row, if_match)
        elif assessment.outcome is not Outcome.ALLOW:
            raise HTTPException(403, "Operation is outside the authorized policy")
        elif require_if_match and row is not None:
            self._confirm(row, if_match)

        try:
            if command.operation is Operation.CREATE:
                row = self._insert(command.values, context.origin)
            elif command.operation is Operation.UPDATE:
                self._update(row, command.values)
            else:
                self._delete(row)
            self.session.flush()
            self.session.add(OperationAudit(
                request_id=context.request_id, origin=context.origin.value, actor_class=_ACTOR_CLASSES[context.origin],
                operation=assessment.action.value, object_type=_OBJECT_TYPES[self.model], object_id=row.id, result="applied",
            ))
            self.session.flush()
        except IntegrityError as error:
            if getattr(error.orig, "sqlstate", None) == "23503":
                raise InvalidReference() from error
            raise
        return row

    def create(self, values, *, context: ExecutionContext):
        command = self.prepare(Operation.CREATE, values=values)
        return self._owner_command(command, context)

    def update(self, record_id, values, *, context: ExecutionContext, if_match=None):
        command = self.prepare(Operation.UPDATE, record_id=record_id, values=values)
        return self._owner_command(command, context, if_match=if_match)

    def delete(self, record_id, *, context: ExecutionContext, if_match=None):
        command = self.prepare(Operation.DELETE, record_id=record_id)
        self._owner_command(command, context, if_match=if_match)

    def _owner_command(self, command, context, *, if_match=None):
        try:
            row = self.apply(command, context, if_match=if_match)
            self._commit()
            return row
        except Exception:
            self.session.rollback()
            raise

    def _inspect(self, command: CoreCommand, context: ExecutionContext):
        if not isinstance(command, CoreCommand) or command.model is not self.model:
            raise ValueError("Use a prepared command for this core model")
        if not isinstance(context, ExecutionContext):
            raise HTTPException(403, "Trusted execution context required")
        action = command.action
        acquire_core_lock(self.session)
        row = self.get(command.record_id, lock=True) if command.record_id is not None else None

        if context.origin is Origin.OWNER_HTTP:
            # Phase 1 permits edits to unrelated fields even on old conflicting links.
            sensitive = (command.operation is Operation.DELETE or action is Action.AREA_POLICY_UPDATE
                         or self.model is Goal and command.operation is Operation.UPDATE)
            return CommandPolicy(action, None, sensitive, decide(context, action, None, sensitive=sensitive)), row
        if self.model is not Task:
            return CommandPolicy(action, None, False, Outcome.DENY), row

        current = {name: getattr(row, name) for name in _LINKS} if row is not None else {}
        proposed = {name: command.values.get(name, current.get(name)) for name in _LINKS}
        areas = _EffectiveAreas(self.session)
        area_id = areas.task(proposed)
        area = _area_policy(self.session, area_id)
        sensitive = command.operation is Operation.DELETE
        if command.operation is Operation.CREATE:
            if command.values["status"] not in {"inbox", "todo"}:
                return CommandPolicy(action, area, False, Outcome.DENY), row
            sensitive = any(command.values[name] is not None for name in _SCOPED_CREATE_SENSITIVE_FIELDS)
        elif areas.task(current) != area_id:
            return CommandPolicy(action, area, sensitive, Outcome.DENY), row
        return CommandPolicy(action, area, sensitive, decide(context, action, area, sensitive=sensitive)), row

    def _confirm(self, row, if_match):
        if if_match is None:
            raise HTTPException(428, "Read the item and explicitly confirm with its ETag in If-Match")
        if if_match != resource_etag(row):
            raise HTTPException(412, "If-Match must be the exact current strong resource ETag")

    def _references(self, values):
        for name, model in _LINKS.items():
            _reference(self.session, model, values.get(name))

    def _validate_area(self, links, row=None):
        """Check prospective links before editing the row or its descendants."""
        areas = _EffectiveAreas(self.session)
        if self.model is Task:
            areas.task(links)
            return

        if self.model is Project:
            project_areas = ({links.get("category_id")} - {None}) | areas.goal(links.get("goal_id"))
            areas.single(project_areas)
            if row is None:
                return
            areas.projects[row.id] = project_areas
            affected_tasks = Task.project_id == row.id
        elif self.model is Goal and row is not None:
            areas.goals[row.id] = links.get("category_id")
            project_ids = self.session.scalars(select(Project.id).where(Project.goal_id == row.id)).all()
            for project_id in project_ids:
                areas.single(areas.project(project_id))
            affected_tasks = or_(Task.project_id.in_(project_ids), Task.goal_id == row.id)
        else:
            return

        query = select(Task).where(affected_tasks).execution_options(populate_existing=True)
        for task in self.session.scalars(query):
            areas.task({name: getattr(task, name) for name in _LINKS})

    def _insert(self, values, origin):
        self._references(values)
        self._validate_area(values)
        row = self.model(**values)
        if isinstance(row, Task):
            row.source = _TASK_SOURCES[origin]
            if row.status == "done":
                row.completed_at = datetime.now(timezone.utc)
        self.session.add(row)
        return row

    def _validated_changes(self, row, values):
        changed = {key: value for key, value in values.items() if getattr(row, key) != value}
        self._references(changed)
        if _LINKS.keys() & changed.keys():
            links = {name: changed.get(name, getattr(row, name, None)) for name in _LINKS}
            self._validate_area(links, row)
        return changed

    def _update(self, row, values):
        changed = self._validated_changes(row, values)
        if isinstance(row, Task) and changed:
            now = datetime.now(timezone.utc)
            if "status" in changed:
                self.session.add(TaskStatusHistory(task_id=row.id, from_status=row.status,
                                                   to_status=changed["status"], changed_at=now))
                row.completed_at = now if changed["status"] == "done" else None
            row.version += 1
            row.updated_at = now
        for key, value in changed.items():
            setattr(row, key, value)

    def _delete(self, row):
        # SET NULL is a real task edit too: keep its version and audit time
        # in the same transaction as the explicitly confirmed parent deletion.
        link = {Category: "category_id", Goal: "goal_id", Project: "project_id"}.get(self.model)
        if link:
            linked_tasks = (select(Task).where(getattr(Task, link) == row.id)
                            .with_for_update().execution_options(populate_existing=True))
            tasks = self.session.scalars(linked_tasks).all()
            now = datetime.now(timezone.utc)
            for task in tasks:
                setattr(task, link, None)
                task.version += 1
                task.updated_at = now
        self.session.delete(row)
