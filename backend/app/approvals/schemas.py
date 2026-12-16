from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue, StringConstraints

from app.knowledge.service import Operation
from app.policy import Action


# CoreService.prepare selects the existing task create/patch DTOs and requires an empty delete payload.
TASK_OPERATIONS = {
    Action.TASK_CREATE: Operation.CREATE,
    Action.TASK_UPDATE: Operation.UPDATE,
    Action.TASK_DELETE: Operation.DELETE,
}

Reason = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
ProposalStatus = Literal["pending", "approved", "rejected", "expired", "conflict"]


class Decision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


class DecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TaskResult(BaseModel):
    task_id: int


class PlanResult(BaseModel):
    plan_id: int


class OwnerActionResult(BaseModel):
    object_type: Literal["task", "goal", "memory"]
    object_id: int


class ProposalView(BaseModel):
    id: UUID
    operation: Literal["task_create", "task_update", "task_delete", "plan_activate", "owner_action"]
    target_id: int | None
    area_id: int | None
    payload: dict[str, JsonValue]
    reason: str
    origin: Literal["agent", "scheduled", "owner_http"]
    status: ProposalStatus
    created_at: datetime
    expires_at: datetime
    decided_at: datetime | None
    result: TaskResult | PlanResult | OwnerActionResult | None


@dataclass(frozen=True, slots=True)
class SubmissionResult:
    status: Literal["pending", "applied"]
    task_id: int | None
    proposal_id: UUID | None
