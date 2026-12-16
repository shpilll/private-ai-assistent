"""Backend registry and validated inputs for direct owner actions."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from types import MappingProxyType
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, TypeAdapter, WrapSerializer, model_validator
from sqlalchemy.orm import Session

from app.approvals.schemas import Reason
from app.db.models import Goal, Project, Task
from app.knowledge.schemas import GoalInput, GoalPatch, LinkId, ProjectInput, ProjectPatch, TaskInput, TaskPatch
from app.knowledge.service import CoreService, Operation
from app.memory.schemas import MemoryChanges, MemoryData, NoteChanges, NoteData
from app.memory.service import MemoryService
from app.planning.schemas import DraftReplacement, RevisionNumber
from app.planning.service import PlanService
from app.policy import ExecutionContext, Origin
from app.scheduling.schemas import (
    AvailabilityBatch, AvailabilityPatch, EventInput, EventPatch, FullDayAvailability,
    LocalDate, TimedAvailability, UtcTimestamp,
)
from app.scheduling.service import ScheduleService


DIRECT_COMMAND_ORIGIN = Origin.OWNER_HTTP
ObjectType = Literal['task', 'goal', 'project', 'event', 'availability', 'daily_plan', 'memory', 'note']
ExactId = Annotated[LinkId, Field(strict=True)]
ExactETag = Annotated[str, Field(min_length=66, max_length=66, pattern=r'^"[0-9a-f]{64}"$')]
ReviewReason = Annotated[Reason, Field(min_length=1)]

_PATCH_FIELDS = {
    'category_id': TypeAdapter(ExactId | None),
    'goal_id': TypeAdapter(ExactId | None),
    'project_id': TypeAdapter(ExactId | None),
    'due_date': TypeAdapter(LocalDate | None),
    'target_date': TypeAdapter(LocalDate | None),
    'due_at': TypeAdapter(UtcTimestamp | None),
    'deferred_until': TypeAdapter(UtcTimestamp | None),
}


def _validate_patch_addresses(data):
    if isinstance(data, dict):
        return {key: _PATCH_FIELDS[key].validate_python(value) if key in _PATCH_FIELDS else value
                for key, value in data.items()}
    return data


def _serialize_patch(value, handler):
    return handler(dict(value))


type FrozenPatch[T] = Annotated[
    T, BeforeValidator(_validate_patch_addresses), AfterValidator(MappingProxyType), WrapSerializer(_serialize_patch),
]


class TaskData(TaskInput):
    model_config = ConfigDict(frozen=True)
    category_id: ExactId | None = None
    goal_id: ExactId | None = None
    project_id: ExactId | None = None
    due_date: LocalDate | None = None
    due_at: UtcTimestamp | None = None
    deferred_until: UtcTimestamp | None = None


class ProjectData(ProjectInput):
    model_config = ConfigDict(frozen=True)
    category_id: ExactId | None = None
    goal_id: ExactId | None = None


class GoalData(GoalInput):
    model_config = ConfigDict(frozen=True)
    category_id: ExactId | None = None
    target_date: LocalDate | None = None


class EventData(EventInput):
    model_config = ConfigDict(frozen=True)
    category_id: ExactId | None = None


class TimedAvailabilityData(TimedAvailability):
    model_config = ConfigDict(frozen=True)


class FullDayAvailabilityData(FullDayAvailability):
    model_config = ConfigDict(frozen=True)


class AvailabilityData(AvailabilityBatch):
    model_config = ConfigDict(frozen=True)
    entries: Annotated[tuple[TimedAvailabilityData | FullDayAvailabilityData, ...], Field(min_length=1, max_length=200)]


class _Action(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class _TargetedAction(_Action):
    target_id: ExactId
    if_match: ExactETag


class CreateTask(_Action):
    operation: Literal['create_task']
    data: TaskData


class UpdateTask(_TargetedAction):
    operation: Literal['update_task']
    data: FrozenPatch[TaskPatch]


class CompleteTask(_TargetedAction):
    operation: Literal['complete_task']


class CreateGoal(_Action):
    operation: Literal['create_goal']
    data: GoalData


class CreateProject(_Action):
    operation: Literal['create_project']
    data: ProjectData


class UpdateProject(_TargetedAction):
    operation: Literal['update_project']
    data: FrozenPatch[ProjectPatch]


class CreateEvent(_Action):
    operation: Literal['create_event']
    data: EventData


class UpdateEvent(_TargetedAction):
    operation: Literal['update_event']
    data: FrozenPatch[EventPatch]


class SetAvailability(_Action):
    operation: Literal['set_availability']
    data: AvailabilityData


class UpdateAvailability(_TargetedAction):
    operation: Literal['update_availability']
    data: FrozenPatch[AvailabilityPatch]


class GenerateDailyPlan(_Action):
    operation: Literal['generate_daily_plan']
    local_date: LocalDate


class UpdateDraftPlan(_TargetedAction):
    operation: Literal['update_draft_plan']
    local_date: LocalDate
    revision: Annotated[RevisionNumber, Field(strict=True)]
    data: DraftReplacement


class SaveNote(_Action):
    operation: Literal['save_note']
    data: NoteData


class UpdateNote(_TargetedAction):
    operation: Literal['update_note']
    data: FrozenPatch[NoteChanges]


class SaveMemory(_Action):
    operation: Literal['save_memory']
    data: MemoryData


class UpdateMemory(_TargetedAction):
    operation: Literal['update_memory']
    data: FrozenPatch[MemoryChanges]


class ProposeTask(_Action):
    operation: Literal['propose_task']
    reason: ReviewReason
    data: TaskData


class ProposeTaskDeletion(_TargetedAction):
    operation: Literal['propose_task_deletion']
    reason: ReviewReason


class UpdateGoal(_TargetedAction):
    operation: Literal['update_goal']
    reason: ReviewReason
    data: FrozenPatch[Annotated[GoalPatch, Field(min_length=1)]]


class ProposeMemoryDeletion(_TargetedAction):
    operation: Literal['propose_memory_deletion']
    reason: ReviewReason


class ProposePlanRevision(_TargetedAction):
    operation: Literal['propose_plan_revision']
    mode: Literal['reviewed_revision', 'adaptation']
    local_date: LocalDate
    revision: Annotated[RevisionNumber, Field(strict=True)]
    reason: ReviewReason
    data: DraftReplacement | None = None

    @model_validator(mode='after')
    def only_adaptation_has_items(self):
        if self.mode == 'reviewed_revision' and self.data is not None:
            raise ValueError('Only an adaptation can supply replacement items')
        return self


DirectAction = Annotated[
    CreateTask | UpdateTask | CompleteTask | CreateGoal | CreateProject | UpdateProject | CreateEvent | UpdateEvent
    | SetAvailability | UpdateAvailability | GenerateDailyPlan | UpdateDraftPlan
    | SaveNote | UpdateNote | SaveMemory | UpdateMemory,
    Field(discriminator='operation'),
]

OwnerProposalAction = Annotated[
    ProposeTask | ProposeTaskDeletion | UpdateGoal | ProposeMemoryDeletion, Field(discriminator='operation'),
]

CommandAction = Annotated[DirectAction | OwnerProposalAction | ProposePlanRevision, Field(discriminator='operation')]

OWNER_PROPOSAL_ACTIONS = MappingProxyType({
    'propose_task': ProposeTask,
    'propose_task_deletion': ProposeTaskDeletion,
    'update_goal': UpdateGoal,
    'propose_memory_deletion': ProposeMemoryDeletion,
})


class ObjectResult(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)

    object_id: int
    version: int | None = None
    revision: int | None = None


def _core_create(session, action, context, *, model):
    service = CoreService(session, model)
    command = service.prepare(Operation.CREATE, values=action.data.model_dump())
    row = service.apply(command, context)
    return (ObjectResult(object_id=row.id, version=getattr(row, 'version', None)),)


def _core_update(session, action, context, *, model, complete=False):
    service = CoreService(session, model)
    values = {'status': 'done'} if complete else action.data
    command = service.prepare(Operation.UPDATE, record_id=action.target_id, values=values)
    row = service.apply(command, context, if_match=action.if_match, require_if_match=True)
    return (ObjectResult(object_id=row.id, version=getattr(row, 'version', None)),)


def _create_event(session, action, context):
    view, _ = ScheduleService(session).apply_event_create(action.data, context=context)
    return (ObjectResult(object_id=view.id, version=view.version),)


def _update_event(session, action, context):
    view, _ = ScheduleService(session).apply_event_update(
        action.target_id, dict(action.data), context=context, if_match=action.if_match,
    )
    return (ObjectResult(object_id=view.id, version=view.version),)


def _set_availability(session, action, context):
    items = ScheduleService(session).apply_availability_create(action.data, context=context)
    return tuple(ObjectResult(object_id=item.id, version=item.version) for item in items)


def _update_availability(session, action, context):
    view, _ = ScheduleService(session).apply_availability_update(
        action.target_id, dict(action.data), context=context, if_match=action.if_match,
    )
    return (ObjectResult(object_id=view.id, version=view.version),)


def _generate_daily_plan(session, action, context):
    view, _ = PlanService(session).generate_draft(action.local_date, context=context)
    return (ObjectResult(object_id=view.id, version=view.version, revision=view.revision),)


def _update_draft_plan(session, action, context):
    view, _ = PlanService(session).replace_draft(
        action.local_date, action.revision, action.data, context=context, if_match=action.if_match,
        plan_id=action.target_id,
    )
    return (ObjectResult(object_id=view.id, version=view.version, revision=view.revision),)


def _save_note(session, action, context):
    view = MemoryService(session).apply_note_save(action.data, context=context)
    return (ObjectResult(object_id=view.id, version=view.version, revision=view.revision),)


def _update_note(session, action, context):
    view = MemoryService(session).apply_note_update(
        action.target_id, action.data, context=context, if_match=action.if_match,
    )
    return (ObjectResult(object_id=view.id, version=view.version, revision=view.revision),)


def _save_memory(session, action, context):
    view = MemoryService(session).apply_save(action.data, context=context)
    return (ObjectResult(object_id=view.id, version=view.version),)


def _update_memory(session, action, context):
    view = MemoryService(session).apply_update(
        action.target_id, action.data, context=context, if_match=action.if_match,
    )
    return (ObjectResult(object_id=view.id, version=view.version),)


@dataclass(frozen=True)
class DirectActionSpec:
    schema: type[_Action]
    object_type: ObjectType
    apply: Callable[[Session, DirectAction, ExecutionContext], tuple[ObjectResult, ...]]
    audited_by_domain: bool = False


DIRECT_ACTIONS = MappingProxyType({
    'create_task': DirectActionSpec(CreateTask, 'task', partial(_core_create, model=Task), True),
    'update_task': DirectActionSpec(UpdateTask, 'task', partial(_core_update, model=Task), True),
    'complete_task': DirectActionSpec(CompleteTask, 'task', partial(_core_update, model=Task, complete=True), True),
    'create_goal': DirectActionSpec(CreateGoal, 'goal', partial(_core_create, model=Goal), True),
    'create_project': DirectActionSpec(CreateProject, 'project', partial(_core_create, model=Project), True),
    'update_project': DirectActionSpec(UpdateProject, 'project', partial(_core_update, model=Project), True),
    'create_event': DirectActionSpec(CreateEvent, 'event', _create_event),
    'update_event': DirectActionSpec(UpdateEvent, 'event', _update_event),
    'set_availability': DirectActionSpec(SetAvailability, 'availability', _set_availability),
    'update_availability': DirectActionSpec(UpdateAvailability, 'availability', _update_availability),
    'generate_daily_plan': DirectActionSpec(GenerateDailyPlan, 'daily_plan', _generate_daily_plan),
    'update_draft_plan': DirectActionSpec(UpdateDraftPlan, 'daily_plan', _update_draft_plan),
    'save_note': DirectActionSpec(SaveNote, 'note', _save_note),
    'update_note': DirectActionSpec(UpdateNote, 'note', _update_note),
    'save_memory': DirectActionSpec(SaveMemory, 'memory', _save_memory),
    'update_memory': DirectActionSpec(UpdateMemory, 'memory', _update_memory),
})
