from datetime import date, datetime
from typing import Annotated, Literal

from typing_extensions import TypedDict
from pydantic import AwareDatetime, BeforeValidator, BaseModel, ConfigDict, Field, StringConstraints

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
LinkId = Annotated[int, Field(gt=0, le=2147483647)]
TaskStatus = Literal["inbox", "todo", "in_progress", "waiting", "deferred", "done", "cancelled"]
Priority = Literal["critical", "low", "normal", "high"]
ProgressStatus = Literal["active", "done", "cancelled"]
StrategicPriority = Annotated[int, Field(strict=True, ge=1, le=5)]
Estimate = Annotated[int, Field(strict=True, gt=0, le=2147483647)]
Autonomy = Literal["L0", "L1", "L2"]


def explicit_timestamp(value):
    # Pydantic otherwise converts epoch numbers (including numeric strings) to
    # UTC, despite the caller never supplying an explicit timezone offset.
    if not isinstance(value, datetime) and not (isinstance(value, str) and ":" in value):
        raise ValueError("An exact timestamp with an explicit timezone offset is required")
    return value


ExactTimestamp = Annotated[AwareDatetime, BeforeValidator(explicit_timestamp)]


class TitledInput(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    title: Title


class CategoryInput(TitledInput):
    strategic_priority: StrategicPriority = 3
    autonomy_level: Autonomy = "L0"
    active: bool = True


class ClassifiedInput(TitledInput):
    category_id: LinkId | None = None
    description: str = ""


class ProjectInput(ClassifiedInput):
    goal_id: LinkId | None = None
    status: ProgressStatus = "active"


class GoalInput(ClassifiedInput):
    target_date: date | None = None
    status: ProgressStatus = "active"
    success_criteria: str = ""


class TaskInput(ClassifiedInput):
    project_id: LinkId | None = None
    goal_id: LinkId | None = None
    status: TaskStatus = "todo"
    priority: Priority = "normal"
    due_date: date | None = None
    due_at: ExactTimestamp | None = None
    estimated_minutes: Estimate | None = None
    deferred_until: ExactTimestamp | None = None
    waiting_reason: str | None = None


class NoteInput(TitledInput):
    body: Annotated[str, Field(min_length=1)]
    project_id: LinkId | None = None
    category_id: LinkId | None = None


class CategoryView(CategoryInput):
    id: int


class TitlePatch(TypedDict, total=False):
    __pydantic_config__ = ConfigDict(extra="forbid")
    title: Title


class CategoryPatch(TitlePatch, total=False):
    strategic_priority: StrategicPriority
    autonomy_level: Autonomy
    active: bool


class ClassifiedPatch(TitlePatch, total=False):
    category_id: LinkId | None
    description: str


class ProjectView(ProjectInput):
    id: int


class ProjectPatch(ClassifiedPatch, total=False):
    goal_id: LinkId | None
    status: ProgressStatus


class GoalView(GoalInput):
    id: int


class GoalPatch(ClassifiedPatch, total=False):
    target_date: date | None
    status: ProgressStatus
    success_criteria: str


class TaskView(TaskInput):
    id: int
    completed_at: datetime | None
    version: int
    created_at: datetime | None
    updated_at: datetime | None
    source: Literal["legacy_unknown", "owner_direct", "agent", "scheduled", "approved_proposal"]


class TaskPatch(ClassifiedPatch, total=False):
    project_id: LinkId | None
    goal_id: LinkId | None
    status: TaskStatus
    priority: Priority
    due_date: date | None
    due_at: ExactTimestamp | None
    estimated_minutes: Estimate | None
    deferred_until: ExactTimestamp | None
    waiting_reason: str | None


class NoteView(NoteInput):
    id: int


class NotePatch(TitlePatch, total=False):
    body: Annotated[str, Field(min_length=1)]
    project_id: LinkId | None
    category_id: LinkId | None
