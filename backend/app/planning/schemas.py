"""Typed owner plan requests, responses, and approval snapshots."""

from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.approvals.schemas import Reason
from app.knowledge.schemas import LinkId, TaskStatus
from app.planning.engine import DraftContent
from app.scheduling.schemas import Diagnostic, Interval, SettingsView, UtcTimestamp


RevisionNumber = Annotated[int, Field(gt=0, le=2147483647)]
PlanStatus = Literal['draft', 'active', 'superseded', 'closed']
DraftMode = Literal['automatic', 'manual']


class NewDraftRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')


class DraftItemInput(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    task_id: Annotated[LinkId, Field(strict=True)]
    scheduled_start: UtcTimestamp | None = None
    scheduled_end: UtcTimestamp | None = None


class DraftReplacement(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    items: tuple[DraftItemInput, ...]


class PlanProposalRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    reason: Annotated[Reason, Field(min_length=1)]


class AdaptationRequest(PlanProposalRequest):
    items: tuple[DraftItemInput, ...] | None = None


class RevisionSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True, frozen=True)

    id: LinkId
    local_date: date
    timezone: str
    revision: RevisionNumber
    version: int
    status: PlanStatus
    base_active_revision: RevisionNumber | None
    created_at: UtcTimestamp
    approved_at: UtcTimestamp | None
    closed_at: UtcTimestamp | None


class CurrentTaskStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    task_id: LinkId
    status: TaskStatus | None
    missing: bool


class PlanView(RevisionSummary, DraftContent):
    current_task_statuses: tuple[CurrentTaskStatus, ...]


class PlanConflicts(BaseModel):
    model_config = ConfigDict(frozen=True)

    plan_id: LinkId
    local_date: date
    revision: RevisionNumber
    diagnostics: tuple[Diagnostic, ...]


class ActiveBase(BaseModel):
    """Most recent approved revision, including a closed baseline."""

    model_config = ConfigDict(from_attributes=True, frozen=True, extra='forbid')

    id: LinkId
    revision: RevisionNumber
    version: int
    status: Literal['active', 'closed']


class PlanDependencies(BaseModel):
    """Clock-independent inputs used by the planner, keyed by stable record IDs."""

    model_config = ConfigDict(frozen=True, extra='forbid')

    settings: SettingsView
    window: Interval
    events: dict[str, int]
    availability: dict[str, int]
    tasks: dict[str, str]
    projects: dict[str, str]
    goals: dict[str, str]
    areas: dict[str, str]
    completions: dict[str, UtcTimestamp]


class CapturedContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra='forbid')

    mode: DraftMode
    dependencies: PlanDependencies
    active_base: ActiveBase | None
    material_digest: str | None = None


class PlanProposalSnapshot(BaseModel):
    """Exact reviewed target plus independently checked dependencies and active baseline."""

    model_config = ConfigDict(frozen=True, extra='forbid')

    plan_id: LinkId
    local_date: date
    revision: RevisionNumber
    etag: str
    dependency_digest: str
    active_base: ActiveBase | None
