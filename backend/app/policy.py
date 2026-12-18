"""Trusted execution contexts and the core mutation policy."""

from collections.abc import Iterable
from dataclasses import InitVar, dataclass, field
from datetime import date
from enum import StrEnum
from typing import Literal
from uuid import UUID, uuid4


class Action(StrEnum):
    TASK_CREATE = "task_create"
    TASK_UPDATE = "task_update"
    TASK_DELETE = "task_delete"
    CORE_CREATE = "core_create"
    CORE_UPDATE = "core_update"
    CORE_DELETE = "core_delete"
    AREA_POLICY_UPDATE = "area_policy_update"
    PLAN_ACTIVATE = "plan_activate"


class ScheduledPlanGrant(StrEnum):
    DRAFT = "plan_draft"
    ADAPT = "plan_adapt"


class Outcome(StrEnum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


class Origin(StrEnum):
    OWNER_HTTP = "owner_http"
    AGENT = "agent"
    SCHEDULED = "scheduled"
    APPROVAL = "approval"


_TASK_ACTIONS = frozenset({Action.TASK_CREATE, Action.TASK_UPDATE, Action.TASK_DELETE})
SCHEDULED_PLAN_ACTOR = "plan_worker"
_CONTEXT_ISSUER = object()


@dataclass(frozen=True, slots=True)
class AreaPolicy:
    id: int
    active: bool
    autonomy_level: Literal["L0", "L1", "L2"]


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    request_id: UUID
    origin: Origin
    actor: str
    allowed_actions: frozenset[Action | ScheduledPlanGrant]
    allowed_area_ids: frozenset[int]
    _issuer: InitVar[object]
    _approval: "_Approval | None" = field(default=None, repr=False)
    _planning_day: date | None = field(default=None, repr=False)

    def __post_init__(self, _issuer: object) -> None:
        if _issuer is not _CONTEXT_ISSUER:
            raise TypeError("Execution contexts must be issued by trusted backend code")

    @property
    def proposal_id(self) -> UUID | None:
        return self._approval.proposal_id if self._approval is not None else None


@dataclass(frozen=True, slots=True)
class _Approval:
    proposal_id: UUID
    original: ExecutionContext
    action: Action
    area_id: int | None
    sensitive: bool


def _issue_owner_context() -> ExecutionContext:
    """Called by the HTTP middleware after authentication and origin checks."""
    return ExecutionContext(uuid4(), Origin.OWNER_HTTP, "owner", frozenset(), frozenset(), _CONTEXT_ISSUER)


def issue_scoped_context(
    *, origin: Origin, actor: str, allowed_actions: Iterable[Action], allowed_area_ids: Iterable[int],
    request_id: UUID | None = None,
) -> ExecutionContext:
    """Issue a non-owner context from backend-owned identity and grants."""
    if origin is not Origin.AGENT and origin is not Origin.SCHEDULED:
        raise ValueError("A scoped context needs a non-owner origin")
    if not isinstance(actor, str) or not actor.strip() or actor in {"owner", "approval_executor"}:
        raise ValueError("A scoped context needs a non-owner actor")
    actions = frozenset(allowed_actions)
    area_ids = frozenset(allowed_area_ids)
    if any(not isinstance(action, Action) for action in actions):
        raise ValueError("Action grants must be registered actions")
    if any(type(area_id) is not int or area_id <= 0 for area_id in area_ids):
        raise ValueError("Area grants must be positive area IDs")
    if request_id is not None and not isinstance(request_id, UUID):
        raise ValueError("Request ID must be a UUID")
    return ExecutionContext(request_id or uuid4(), origin, actor, actions, area_ids, _CONTEXT_ISSUER)


def _issue_scheduled_plan_context(grant: ScheduledPlanGrant, local_date: date, *, request_id: UUID) -> ExecutionContext:
    """Issue a worker capability for one operation and local day."""
    if not isinstance(grant, ScheduledPlanGrant) or type(local_date) is not date or not isinstance(request_id, UUID):
        raise ValueError("A scheduled planning grant needs an operation, local day, and request ID")
    return ExecutionContext(request_id, Origin.SCHEDULED, SCHEDULED_PLAN_ACTOR, frozenset({grant}), frozenset(),
                            _CONTEXT_ISSUER, _planning_day=local_date)


def has_scheduled_plan_grant(context: ExecutionContext, grant: ScheduledPlanGrant, local_date: date) -> bool:
    return (isinstance(context, ExecutionContext) and context.origin is Origin.SCHEDULED
            and context.actor == SCHEDULED_PLAN_ACTOR and context._planning_day == local_date
            and isinstance(grant, ScheduledPlanGrant) and context.allowed_actions == {grant}
            and not context.allowed_area_ids)


def issue_approved_context(
    *, approver: ExecutionContext, original: ExecutionContext, proposal_id: UUID, action: Action,
    area: AreaPolicy | None, sensitive: bool = False,
) -> ExecutionContext:
    """Bind execution to the operation recorded by the trusted proposal service."""
    if not isinstance(approver, ExecutionContext) or approver.origin is not Origin.OWNER_HTTP:
        raise ValueError("Only the authenticated owner can approve a proposal")
    if not isinstance(proposal_id, UUID):
        raise ValueError("Proposal ID must be a UUID")
    if (not isinstance(original, ExecutionContext) or original.origin is Origin.APPROVAL
            or decide(original, action, area, sensitive=sensitive) is Outcome.DENY):
        raise ValueError("The original context cannot propose this operation under current policy")

    area_id = area.id if area is not None else None
    approval = _Approval(proposal_id, original, action, area_id, sensitive)
    area_ids = frozenset({area_id}) if area_id is not None else frozenset()
    return ExecutionContext(approver.request_id, Origin.APPROVAL, "approval_executor", frozenset({action}),
                            area_ids, _CONTEXT_ISSUER, approval)


def decide(
    context: ExecutionContext, action: Action, area: AreaPolicy | None, *, sensitive: bool = False,
) -> Outcome:
    if not isinstance(context, ExecutionContext) or not isinstance(action, Action):
        return Outcome.DENY
    if context.origin is Origin.OWNER_HTTP:
        return Outcome.REQUIRE_APPROVAL if sensitive or action is Action.PLAN_ACTIVATE else Outcome.ALLOW
    if context.origin is Origin.APPROVAL:
        approval = context._approval
        area_id = area.id if area is not None else None
        if (approval is None or action is not approval.action or area_id != approval.area_id
                or sensitive != approval.sensitive
                or decide(approval.original, action, area, sensitive=sensitive) is Outcome.DENY):
            return Outcome.DENY
        return Outcome.ALLOW

    if (action not in _TASK_ACTIONS or action not in context.allowed_actions or area is None
            or type(area.id) is not int or area.id not in context.allowed_area_ids
            or area.active is not True or area.autonomy_level not in {"L1", "L2"}):
        return Outcome.DENY
    if action is Action.TASK_CREATE and area.autonomy_level == "L2" and not sensitive:
        return Outcome.ALLOW
    return Outcome.REQUIRE_APPROVAL
