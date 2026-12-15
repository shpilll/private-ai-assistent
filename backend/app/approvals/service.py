"""Submit scoped task workflows and resolve durable owner decisions."""

from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from unicodedata import normalize
from uuid import UUID

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import TypeAdapter
from sqlalchemy import and_, func, literal_column, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.approvals.schemas import Decision, PlanResult, ProposalView, Reason, SubmissionResult, TASK_OPERATIONS, TaskResult
from app.db.models import Category, Goal, OperationAudit, Project, Proposal, Task, WorkflowReceipt
from app.db.records import InvalidReference, RecordMissing
from app.knowledge.service import CoreCommand, CoreService, acquire_core_lock, resolve_task_area
from app.planning.models import DailyPlan
from app.planning.schemas import DraftReplacement, PlanProposalSnapshot
from app.planning.service import PlanService, elapsed_slot_diagnostics
from app.policy import Action, ExecutionContext, Origin, Outcome, issue_approved_context, issue_scoped_context

_PROPOSAL_TTL = timedelta(minutes=10)
_SCOPED_ORIGINS = {Origin.AGENT, Origin.SCHEDULED}
_TASK_LINKS = ("category_id", "project_id", "goal_id")
_EXPECTED_FAILURES = (RecordMissing, InvalidReference, HTTPException)
_REASON = TypeAdapter(Reason)


def _require_owner(context: ExecutionContext) -> None:
    if not isinstance(context, ExecutionContext) or context.origin is not Origin.OWNER_HTTP:
        raise HTTPException(403, "Owner execution context required")


def _digest(data) -> str:
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def _payload(command: CoreCommand) -> dict:
    return jsonable_encoder(dict(command.values), custom_encoder={
        datetime: lambda value: value.astimezone(timezone.utc).isoformat(),
    })


def _request_digest(context: ExecutionContext, command: CoreCommand, payload: dict, reason: str) -> str:
    return _digest([
        context.actor, sorted(context.allowed_actions), sorted(context.allowed_area_ids),
        command.action, command.record_id, payload, reason,
    ])


def _proposal_digest(row: Proposal, *, request_digest: str | None = None) -> str:
    """Bind the immutable proposal, using the original seal format for task rows."""
    data = {
        "id": str(row.id),
        "request_id": str(row.request_id),
        "origin": row.origin,
        "actor": row.actor,
        "allowed_actions": row.allowed_actions,
        "allowed_area_ids": row.allowed_area_ids,
        "operation": row.operation,
        "target_id": row.target_id,
        "area_id": row.area_id,
        "payload": row.payload,
        "reason": row.reason,
        "expected_versions": row.expected_versions,
        "created_at": row.created_at.astimezone(timezone.utc).isoformat(),
        "expires_at": row.expires_at.astimezone(timezone.utc).isoformat(),
    }
    if row.operation == Action.PLAN_ACTIVATE:
        # A reviewed revision and an adaptation may produce the same kind of snapshot.
        data["request_digest"] = request_digest
    return _digest(data)


def _scenario_key(context: ExecutionContext, command: CoreCommand, area_id: int) -> str | None:
    if command.action is not Action.TASK_CREATE:
        return None
    values = command.values
    title = " ".join(normalize("NFKC", values["title"]).casefold().split())
    return _digest([context.origin, context.actor, area_id, values["project_id"], values["goal_id"], title])


def _submission_result(receipt: WorkflowReceipt) -> SubmissionResult:
    status = "applied" if receipt.task_id is not None else "pending"
    return SubmissionResult(status, receipt.task_id, receipt.proposal_id)


def _proposal_view(row: Proposal, now: datetime) -> ProposalView:
    status = "expired" if row.status == "pending" and row.expires_at <= now else row.status
    result = None
    if row.result_plan_id is not None:
        result = PlanResult(plan_id=row.result_plan_id)
    elif row.result_task_id is not None:
        result = TaskResult(task_id=row.result_task_id)
    return ProposalView(
        id=row.id, operation=row.operation, target_id=row.target_id, area_id=row.area_id,
        payload=row.payload, reason=row.reason, origin=row.origin, status=status,
        created_at=row.created_at, expires_at=row.expires_at, decided_at=row.decided_at,
        result=result,
    )


class ProposalService:
    def __init__(self, session: Session):
        self.session = session
        self.core = CoreService(session, Task)

    def submit(self, action: Action, *, context: ExecutionContext, target_id: int | None = None,
               values: Mapping | None = None, reason: str = "") -> SubmissionResult:
        """Submit one backend-issued command in a dedicated transaction."""
        if not isinstance(context, ExecutionContext) or context.origin not in _SCOPED_ORIGINS:
            raise HTTPException(403, "Scoped execution context required")
        if not isinstance(action, Action) or action not in TASK_OPERATIONS:
            raise HTTPException(403, "Operation is outside the scoped task registry")
        command = self.core.prepare(TASK_OPERATIONS[action], record_id=target_id, values=values)
        reason = _REASON.validate_python(reason)
        payload = _payload(command)
        digest = _request_digest(context, command, payload, reason)

        with self.session.begin():
            acquire_core_lock(self.session)
            key = (context.origin.value, context.request_id)
            receipt = self.session.get(WorkflowReceipt, key, with_for_update=True, populate_existing=True)
            if receipt is not None:
                if receipt.digest != digest:
                    raise HTTPException(409, "Workflow request ID was already used with different input")
                return _submission_result(receipt)

            policy = self.core.assess(command, context)
            if policy.outcome is Outcome.DENY or policy.area is None:
                raise HTTPException(403, "Operation is outside the authorized policy")
            if policy.outcome is Outcome.REQUIRE_APPROVAL and not reason:
                raise HTTPException(422, "A reason is required for a proposal")

            area_id = policy.area.id
            scenario_key = _scenario_key(context, command, area_id)
            receipt = WorkflowReceipt(origin=key[0], request_id=key[1], digest=digest, scenario_key=scenario_key)
            if policy.outcome is Outcome.ALLOW:
                task_id = self._active_task(scenario_key, area_id)
                receipt.task_id = task_id if task_id is not None else self.core._apply(command, context).id
            else:
                self._seal_proposal(
                    context, receipt, action=action, target_id=command.record_id, area_id=area_id,
                    payload=payload, reason=reason, versions=self._versions(command, area_id),
                    created_at=datetime.now(timezone.utc),
                )
            self.session.add(receipt)
            return _submission_result(receipt)

    def propose_plan(self, local_date: date, revision: int, *, context: ExecutionContext,
                     if_match: str | None, reason: str) -> ProposalView:
        """Seal an existing reviewed draft in a dedicated transaction."""
        return self._propose_plan(local_date, context=context, reason=reason, revision=revision, if_match=if_match)

    def propose_adaptation(self, local_date: date, *, context: ExecutionContext, reason: str,
                           items: DraftReplacement | None = None) -> ProposalView:
        """Generate and seal the next draft in a single transaction."""
        return self._propose_plan(local_date, context=context, reason=reason, items=items)

    def _propose_plan(self, local_date: date, *, context: ExecutionContext, reason: str,
                      revision: int | None = None, if_match: str | None = None,
                      items: DraftReplacement | None = None) -> ProposalView:
        _require_owner(context)
        reason = _REASON.validate_python(reason)
        if not reason:
            raise HTTPException(422, "A reason is required for a proposal")
        request = (["adaptation", items.model_dump(mode="json") if items is not None else None]
                   if revision is None else ["reviewed_revision", revision, if_match])
        digest = _digest([context.actor, Action.PLAN_ACTIVATE, local_date.isoformat(), request, reason])
        with self.session.begin():
            acquire_core_lock(self.session)
            key = (context.origin.value, context.request_id)
            receipt = self.session.get(WorkflowReceipt, key, with_for_update=True, populate_existing=True)
            if receipt is not None:
                if receipt.digest != digest:
                    raise HTTPException(409, "Workflow request ID was already used with different input")
                row = self._get_proposal(receipt.proposal_id)
                if ((row.origin, row.request_id) != key or row.operation != Action.PLAN_ACTIVATE
                        or receipt.proposal_digest != _proposal_digest(row, request_digest=digest)):
                    raise HTTPException(409, "Plan proposal receipt does not match the saved proposal")
                return _proposal_view(row, datetime.now(timezone.utc))

            plans = PlanService(self.session)
            if revision is None:
                draft, tag = plans.generate_draft(local_date, context=context, items=items, require_active=True)
                snapshot = plans.get_draft_for_proposal(draft.id, context=context, if_match=tag)
            else:
                snapshot = plans.get_draft_for_proposal(
                    context=context, if_match=if_match, local_date=local_date, revision=revision,
                )
            plan = self.session.get(DailyPlan, snapshot.plan_id)
            created_at = datetime.now(timezone.utc)
            if elapsed := elapsed_slot_diagnostics(plan, now=created_at):
                raise HTTPException(409, detail={
                    "code": "plan_slots_elapsed", "message": "Review the draft after scheduled slots end",
                    "diagnostics": [entry.model_dump(mode="json") for entry in elapsed],
                })
            receipt = WorkflowReceipt(origin=key[0], request_id=key[1], digest=digest)
            row = self._seal_proposal(
                context, receipt, action=Action.PLAN_ACTIVATE, target_id=snapshot.plan_id, area_id=None,
                payload=snapshot.model_dump(mode="json"), reason=reason, versions={}, created_at=created_at,
            )
            self.session.add(receipt)
            return _proposal_view(row, datetime.now(timezone.utc))

    def _seal_proposal(self, context: ExecutionContext, receipt: WorkflowReceipt, *, action: Action,
                       target_id: int | None, area_id: int | None, payload: dict, reason: str,
                       versions: dict[str, str], created_at: datetime) -> Proposal:
        row = Proposal(
            request_id=context.request_id, origin=context.origin.value, actor=context.actor,
            allowed_actions=sorted(context.allowed_actions), allowed_area_ids=sorted(context.allowed_area_ids),
            operation=action.value, target_id=target_id, area_id=area_id, payload=payload,
            reason=reason, expected_versions=versions, status="pending",
            created_at=created_at, expires_at=created_at + _PROPOSAL_TTL,
        )
        self.session.add(row)
        self.session.flush()
        receipt.proposal_id = row.id
        receipt.proposal_digest = _proposal_digest(row, request_digest=receipt.digest)
        return row

    def list(self, *, context: ExecutionContext, offset: int = 0, limit: int = 50) -> list[ProposalView]:
        _require_owner(context)
        query = (select(Proposal).order_by(Proposal.created_at.desc(), Proposal.id.desc())
                 .offset(offset).limit(limit).execution_options(populate_existing=True))
        rows = self.session.scalars(query).all()
        now = datetime.now(timezone.utc)
        return [_proposal_view(row, now) for row in rows]

    def get(self, proposal_id: UUID, *, context: ExecutionContext) -> ProposalView:
        _require_owner(context)
        row = self._get_proposal(proposal_id)
        return _proposal_view(row, datetime.now(timezone.utc))

    def decide(self, proposal_id: UUID, decision: Decision, *, context: ExecutionContext) -> ProposalView:
        """Commit a terminal decision together with any approved effect and audit."""
        _require_owner(context)
        if not isinstance(decision, Decision):
            raise ValueError("A registered owner decision is required")
        with self.session.begin():
            acquire_core_lock(self.session)
            row = self._get_proposal(proposal_id, lock=True)
            if row.status != "pending":
                return _proposal_view(row, datetime.now(timezone.utc))

            if decision is Decision.REJECT:
                row.status = "expired" if row.expires_at <= datetime.now(timezone.utc) else "rejected"
            elif (receipt := self._sealed_receipt(row)) is None:
                row.status = "conflict"
            elif row.expires_at <= datetime.now(timezone.utc):
                row.status = "expired"
            elif row.operation != Action.PLAN_ACTIVATE:
                self._approve_task(row, receipt, context)
            elif (snapshot := self._verified_plan(row, context)) is None:
                row.status = "conflict"
            else:
                plan = self.session.get(DailyPlan, snapshot.plan_id)
                approved_at = datetime.now(timezone.utc)
                if row.expires_at <= approved_at:
                    row.status = "expired"
                elif elapsed_slot_diagnostics(plan, now=approved_at):
                    row.status = "conflict"
                else:
                    executor = issue_approved_context(
                        approver=context, original=context, proposal_id=row.id,
                        action=Action.PLAN_ACTIVATE, area=None, sensitive=True,
                    )
                    if snapshot.active_base is not None and snapshot.active_base.status == "active":
                        previous = self.session.get(DailyPlan, snapshot.active_base.id)
                        previous.status = "superseded"
                        previous.version += 1
                        # Free the partial unique active index entry before promoting its successor.
                        self.session.flush()
                    plan.status = "active"
                    plan.approved_at = approved_at
                    plan.version += 1
                    self.session.add(OperationAudit(
                        request_id=executor.request_id, origin=executor.origin.value,
                        actor_class="approval_executor", operation=Action.PLAN_ACTIVATE.value,
                        object_type="daily_plan", object_id=plan.id, result="applied",
                    ))
                    row.status = "approved"
                    row.result_plan_id = plan.id

            row.decided_at = datetime.now(timezone.utc)
            return _proposal_view(row, datetime.now(timezone.utc))

    def _get_proposal(self, proposal_id: UUID, *, lock: bool = False) -> Proposal:
        row = self.session.get(Proposal, proposal_id, with_for_update=lock, populate_existing=True)
        if row is None:
            raise RecordMissing()
        return row

    def _sealed_receipt(self, row: Proposal) -> WorkflowReceipt | None:
        receipt = self.session.get(WorkflowReceipt, (row.origin, row.request_id), populate_existing=True)
        if (receipt is None or receipt.proposal_id != row.id
                or receipt.proposal_digest != _proposal_digest(row, request_digest=receipt.digest)):
            return None
        return receipt

    def _approve_task(self, row: Proposal, receipt: WorkflowReceipt, approver: ExecutionContext) -> None:
        try:
            original = issue_scoped_context(
                origin=Origin(row.origin), actor=row.actor, request_id=row.request_id,
                allowed_actions=[Action(action) for action in row.allowed_actions],
                allowed_area_ids=row.allowed_area_ids,
            )
            command = self.core.prepare(TASK_OPERATIONS[Action(row.operation)], record_id=row.target_id,
                                        values=row.payload)
        except (ValueError, TypeError, KeyError):
            row.status = "conflict"
            return

        if (_payload(command) != row.payload
                or receipt.digest != _request_digest(original, command, row.payload, row.reason)):
            row.status = "conflict"
            return
        try:
            policy = self.core.assess(command, original)
            if (policy.outcome is Outcome.DENY or policy.area is None or policy.area.id != row.area_id
                    or self._versions(command, row.area_id) != row.expected_versions):
                row.status = "conflict"
                return
            if (receipt.scenario_key != _scenario_key(original, command, row.area_id)
                    or self._active_task(receipt.scenario_key, row.area_id) is not None):
                row.status = "conflict"
                return
            executor = issue_approved_context(
                approver=approver, original=original, proposal_id=row.id,
                action=policy.action, area=policy.area, sensitive=policy.sensitive,
            )
        except _EXPECTED_FAILURES:
            row.status = "conflict"
            return

        if row.expires_at <= datetime.now(timezone.utc):
            row.status = "expired"
            return
        try:
            # Expected domain failures leave the proposal transaction valid and
            # roll back any work that the core flushed before detecting them.
            with self.session.begin_nested():
                task = self.core._apply(command, executor)
                task_id = task.id
        except _EXPECTED_FAILURES as error:
            if isinstance(error.__cause__, SQLAlchemyError):
                raise error.__cause__ from None
            row.status = "conflict"
            return
        row.status = "approved"
        row.result_task_id = task_id

    def _verified_plan(self, row: Proposal, approver: ExecutionContext) -> PlanProposalSnapshot | None:
        # Compare the persisted owner marker to the authenticated single owner.
        if (row.origin != Origin.OWNER_HTTP or row.actor != approver.actor
                or row.allowed_actions or row.allowed_area_ids or row.area_id is not None or row.expected_versions):
            return None
        try:
            snapshot = PlanProposalSnapshot.model_validate(row.payload)
        except (ValueError, TypeError):
            return None
        if snapshot.plan_id != row.target_id or _digest(snapshot.model_dump(mode="json")) != _digest(row.payload):
            return None
        try:
            actual = PlanService(self.session).get_draft_for_proposal(
                snapshot.plan_id, context=approver, if_match=snapshot.etag,
                local_date=snapshot.local_date, revision=snapshot.revision,
            )
        except _EXPECTED_FAILURES as error:
            if isinstance(error.__cause__, SQLAlchemyError):
                raise error.__cause__ from None
            return None
        return actual if actual == snapshot else None

    def _versions(self, command: CoreCommand, area_id: int) -> dict[str, str]:
        """Capture the target and both current and prospective dependency paths."""
        versions = {}

        def read(model, record_id):
            version_column = literal_column(f"{model.__tablename__}.xmin::text")
            query = (select(model, version_column).where(model.id == record_id)
                     .execution_options(populate_existing=True))
            result = self.session.execute(query).one_or_none()
            if result is None:
                raise InvalidReference()
            row, version = result
            versions[f"{model.__tablename__}/{record_id}"] = version
            return row

        current = {}
        if command.record_id is not None:
            task = read(Task, command.record_id)
            current = {name: getattr(task, name) for name in _TASK_LINKS}
        read(Category, area_id)
        project_ids = {current.get("project_id"), command.values.get("project_id")} - {None}
        goal_ids = {current.get("goal_id"), command.values.get("goal_id")} - {None}
        for project_id in sorted(project_ids):
            goal_id = read(Project, project_id).goal_id
            if goal_id is not None:
                goal_ids.add(goal_id)
        for goal_id in sorted(goal_ids):
            read(Goal, goal_id)
        return versions

    def _active_task(self, scenario_key: str | None, area_id: int) -> int | None:
        if scenario_key is None:
            return None
        # Both direct writes and approved proposals use the same scenario key.
        query = (select(Task).select_from(WorkflowReceipt)
                 .outerjoin(Proposal, and_(Proposal.id == WorkflowReceipt.proposal_id, Proposal.status == "approved"))
                 .join(Task, Task.id == func.coalesce(WorkflowReceipt.task_id, Proposal.result_task_id))
                 .where(WorkflowReceipt.scenario_key == scenario_key, Task.status.not_in(("done", "cancelled")))
                 .distinct().order_by(Task.id).execution_options(populate_existing=True))
        for task in self.session.scalars(query):
            try:
                area = resolve_task_area(self.session, {name: getattr(task, name) for name in _TASK_LINKS})
            except (InvalidReference, HTTPException):
                # An owner may have changed an old task's links since the receipt was recorded.
                continue
            if area is not None and area.id == area_id:
                return task.id
        return None
