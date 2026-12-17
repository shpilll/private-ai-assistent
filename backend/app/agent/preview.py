"""Verify exact structured action previews against live, read-only state."""

from typing import Annotated

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent.actions import TRACKER_ACTIONS, CommandAction
from app.agent.read_tools import _time_zone
from app.agent.tools import Tool, ToolIssue
from app.db.models import Category, Goal, Project, Task
from app.db.records import InvalidReference, RecordMissing
from app.knowledge.service import CoreService, Operation, acquire_core_lock
from app.memory.service import MemoryService
from app.planning.models import DailyPlan
from app.planning.service import PlanService, elapsed_slot_diagnostics
from app.scheduling.schemas import FullDayAvailability
from app.scheduling.service import ScheduleService


class PrepareCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    actions: Annotated[tuple[CommandAction, ...], Field(min_length=1, max_length=8)]


_CORE_OPERATIONS = {
    "create_task": (Task, Operation.CREATE),
    "propose_task": (Task, Operation.CREATE),
    "update_task": (Task, Operation.UPDATE),
    "complete_task": (Task, Operation.UPDATE),
    "propose_task_deletion": (Task, Operation.DELETE),
    "create_goal": (Goal, Operation.CREATE),
    "update_goal": (Goal, Operation.UPDATE),
    "create_project": (Project, Operation.CREATE),
    "update_project": (Project, Operation.UPDATE),
}


def _confirm(tag, expected):
    if tag != expected:
        raise HTTPException(412, "Supply the current exact strong ETag")


def _links(db, data, fields):
    for key, model in fields:
        target = data.get(key)
        if target is not None and db.get(model, target) is None:
            raise InvalidReference()


def _core(db, context, action):
    model, operation = _CORE_OPERATIONS[action.operation]
    service = CoreService(db, model)
    if operation is Operation.CREATE:
        cmd = service.prepare(operation, values=action.data.model_dump())
        service.review_owner_command(cmd, context, if_match=None)
        return
    values = {"status": "done"} if action.operation == "complete_task" else getattr(action, "data", None)
    cmd = service.prepare(operation, record_id=action.target_id, values=values)
    service.review_owner_command(cmd, context, if_match=action.if_match)


def _schedule(db, context, action):
    service = ScheduleService(db)
    if action.operation == "create_event":
        service.check_event_create(action.data, context=context)
    elif action.operation == "update_event":
        service.check_event_update(action.target_id, action.data, context=context, if_match=action.if_match)
    elif action.operation == "set_availability":
        if any(isinstance(entry, FullDayAvailability) for entry in action.data.entries):
            _time_zone(db, context)
        service.check_availability_create(action.data, context=context)
    else:
        if "local_date" in action.data:
            _time_zone(db, context)
        service.check_availability_update(action.target_id, action.data, context=context, if_match=action.if_match)


def _plan(db, context, action, now):
    service = PlanService(db)
    if action.operation == "generate_daily_plan":
        _time_zone(db, context)
        return
    if action.operation == "propose_plan_revision" and action.mode == "adaptation":
        active, tag = service.get_active(action.local_date, context=context)
        if active.id != action.target_id or active.revision != action.revision:
            raise RecordMissing()
        _confirm(tag, action.if_match)
        _time_zone(db, context)
    elif action.operation == "propose_plan_revision":
        draft = service.get_draft_for_proposal(action.target_id, context=context, if_match=action.if_match,
                                               local_date=action.local_date, revision=action.revision)
        if elapsed_slot_diagnostics(db.get(DailyPlan, draft.plan_id), now=now):
            raise HTTPException(409, "Review the draft after scheduled slots end")
    else:
        service.check_draft_replacement(action.local_date, action.revision, context=context,
                                        if_match=action.if_match, plan_id=action.target_id)
        _time_zone(db, context)
    if action.data is not None:
        for item in action.data.items:
            start, end = item.scheduled_start, item.scheduled_end
            if (start is not None or end is not None) and (start is None or end is None or start >= end):
                raise ToolIssue("clarification", "exact_interval_required",
                                "Supply both timestamps for each timed plan item in chronological order.")
        requested = {item.task_id for item in action.data.items}
        if requested != set(db.scalars(select(Task.id).where(Task.id.in_(requested)))):
            raise InvalidReference()


def _memory(db, context, action):
    service = MemoryService(db)
    if action.operation == "propose_memory_deletion":
        service.review_delete(action.target_id, context=context, if_match=action.if_match)
        return
    if action.operation == "update_memory":
        view, tag = service.get(action.target_id, context=context)
        _confirm(tag, action.if_match)
        if view.kind != action.data["kind"]:
            raise HTTPException(422, "Memory kind cannot be changed")
    elif action.operation == "update_note":
        _, tag = service.get_note(action.target_id, context=context)
        _confirm(tag, action.if_match)
    values = action.data.model_dump() if isinstance(action.data, BaseModel) else action.data
    _links(db, values, (("category_id", Category), ("project_id", Project)))


def preview_tool(engine, context, now):
    def execute(args, *, budget):
        with Session(engine, autoflush=False) as db:
            acquire_core_lock(db)
            for action in args.actions:
                budget.remaining_timeout()
                name = action.operation
                if name in TRACKER_ACTIONS:
                    TRACKER_ACTIONS[name].check(db, action, context, now=lambda: now)
                elif name in _CORE_OPERATIONS:
                    _core(db, context, action)
                elif name in ("create_event", "update_event", "set_availability", "update_availability"):
                    _schedule(db, context, action)
                elif name in ("generate_daily_plan", "update_draft_plan", "propose_plan_revision"):
                    _plan(db, context, action, now)
                elif name in ("save_note", "update_note", "save_memory", "update_memory", "propose_memory_deletion"):
                    _memory(db, context, action)
                else:
                    raise HTTPException(422, "Unsupported operation")
        # Preserve omitted patch fields and normalize DTO dates and instants for structured execution.
        return args.model_dump(mode="json", exclude_unset=True)

    return Tool(
        "Prepare exact proposed actions for the owner to review. Supply existing IDs and current strong ETags. "
        "Preparing actions applies no changes. Retrieve exact targets first. Clarify any ambiguous instruction.",
        PrepareCommand, execute,
    )
