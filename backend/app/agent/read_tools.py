"""Bounded model-facing views over the owner read services."""

from datetime import datetime, timedelta
from itertools import islice
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, aliased

from app.agent.actions import ExactId
from app.agent.limits import truncate_utf8
from app.agent.tools import Search, Tool, ToolIssue
from app.approvals.service import ProposalService
from app.db.models import Category, Goal, Project, Task
from app.db.records import RecordMissing
from app.db.search import IndexStore
from app.knowledge.schemas import ProgressStatus, TaskStatus, Title
from app.knowledge.service import CoreService, acquire_core_lock, resource_etag
from app.memory.schemas import MemoryKind
from app.memory.service import MemoryService
from app.planning.schemas import RevisionNumber
from app.planning.service import PlanService
from app.rag.service import retrieve
from app.scheduling.calendar import day_window, local_dates
from app.scheduling.schemas import Interval, LocalDate, UtcTimestamp
from app.scheduling.service import ScheduleService


class ReadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Page(ReadArgs):
    offset: int = Field(0, strict=True, ge=0, le=10_000)
    limit: int = Field(12, strict=True, ge=1, le=50)


class Tasks(Page):
    status: TaskStatus | None = None
    title: Title | None = None
    area_id: ExactId | None = None
    goal_id: ExactId | None = None
    project_id: ExactId | None = None
    due_on: LocalDate | None = None


class TaskTarget(ReadArgs):
    id: ExactId | None = None
    title: Title | None = None

    @model_validator(mode="after")
    def one_target(self):
        if (self.id is None) == (self.title is None):
            raise ValueError("Supply exactly one ID or title")
        return self


class Areas(Page):
    active: bool | None = None


class Progress(Page):
    status: ProgressStatus | None = None
    category_id: ExactId | None = None


class Projects(Progress):
    goal_id: ExactId | None = None


class CalendarRange(ReadArgs):
    id: ExactId | None = None
    start_date: LocalDate | None = None
    end_date: LocalDate | None = None
    start_at: UtcTimestamp | None = None
    end_at: UtcTimestamp | None = None
    limit: int = Field(12, strict=True, ge=1, le=50)


class PlanDate(ReadArgs):
    local_date: LocalDate
    limit: int = Field(12, strict=True, ge=1, le=50)


class PlanTarget(PlanDate):
    revision: Annotated[RevisionNumber, Field(strict=True)] | None = None


class MemoryQuery(Page):
    id: ExactId | None = None
    note_id: ExactId | None = None
    kind: MemoryKind | None = None

    @model_validator(mode="after")
    def selection(self):
        if (self.id is not None and self.note_id is not None
                or self.kind is not None and (self.id is not None or self.note_id is not None)):
            raise ValueError("Supply a memory ID, a Note ID or a kind filter")
        return self


def _limit(args, budget):
    return min(args.limit, budget.max_tool_records)


def _fields(row, keys):
    if isinstance(row, BaseModel):
        return row.model_dump(mode="json", include=set(keys))
    result = {}
    for key in keys:
        value = getattr(row, key)
        result[key] = value.isoformat() if hasattr(value, "isoformat") else value
    return result


_TASK_FIELDS = ("id", "title", "status", "source", "priority", "due_date", "due_at", "category_id", "goal_id", "project_id")
_EVENT_FIELDS = ("id", "title", "status", "source", "start_at", "end_at")
_AVAILABILITY_FIELDS = ("id", "state", "start_at", "end_at", "local_date", "timezone")
_MEMORY_FIELDS = ("id", "kind", "title", "source", "note_id")


def _tagged(row, fields, etag=None):
    return {**_fields(row, fields), "etag": resource_etag(row) if etag is None else etag}


def _where_fields(stmt, model, args, fields):
    for name in fields:
        value = getattr(args, name)
        if value is not None:
            stmt = stmt.where(getattr(model, name) == value)
    return stmt


def _configured_zone(db, context):
    acquire_core_lock(db, shared=True)
    settings, _ = ScheduleService(db).get_settings(context=context)
    return ZoneInfo(settings.timezone) if settings.timezone is not None else None


def _time_zone(db, context):
    zone = _configured_zone(db, context)
    if zone is None:
        raise ToolIssue("clarification", "timezone_required",
                        "Set an IANA timezone for local dates or provide exact timestamps with UTC offsets.")
    return zone


def _windows(db, context, args):
    date_fields = (args.start_date, args.end_date)
    instant_fields = (args.start_at, args.end_at)
    try:
        if args.id is None and not any(instant_fields) and all(date_fields):
            zone = _time_zone(db, context)
            return [day_window(day, zone) for day in local_dates(*date_fields)]
        if (args.id is None and not any(date_fields) and all(instant_fields)
                and timedelta() < args.end_at - args.start_at <= timedelta(days=31)):
            return [Interval(start_at=args.start_at, end_at=args.end_at)]
    except HTTPException as error:
        if error.status_code != 422:
            raise
    raise ToolIssue("clarification", "exact_interval_required",
                    "Provide an ordered range of up to 31 local days or exact timestamps with UTC offsets.")


def _capacity_windows(db, service, context, args):
    windows = _windows(db, context, args)
    if args.start_at is None:
        for day in windows:
            yield day, day.start_at
        return

    span, = windows
    zone = _configured_zone(db, context)
    if zone is None:
        if service.has_preceding_open_event(span.start_at, context=context):
            raise ToolIssue("clarification", "timezone_required",
                            "Set an IANA timezone or give the earlier open event an exact end time.")
        yield span, span.start_at
        return

    first = span.start_at.astimezone(zone).date()
    last = (span.end_at - datetime.resolution).astimezone(zone).date()
    for offset in range((last - first).days + 1):
        day = day_window(first + timedelta(days=offset), zone)
        yield Interval(start_at=max(day.start_at, span.start_at),
                       end_at=min(day.end_at, span.end_at)), day.start_at


def _bounded_collections(limit, collections):
    """Spend one record allowance across all the named collections."""
    all_count = sum(len(records) for records in collections.values())
    output = {"truncated": all_count > limit}
    for key, records in collections.items():
        output[key] = records[:limit]
        limit -= len(output[key])
    return output


def _task_query(db, context, args):
    stmt = _where_fields(select(Task), Task, args, ("status", "goal_id", "project_id"))
    if args.title is not None:
        stmt = stmt.where(func.lower(Task.title) == func.lower(args.title))
    if args.area_id is not None:
        direct_goal, project_goal = aliased(Goal), aliased(Goal)
        stmt = (stmt.outerjoin(direct_goal, Task.goal_id == direct_goal.id)
                .outerjoin(Project, Task.project_id == Project.id).outerjoin(project_goal, Project.goal_id == project_goal.id))
        area_columns = (Task.category_id, direct_goal.category_id, Project.category_id, project_goal.category_id)
        stmt = stmt.where(or_(*(col == args.area_id for col in area_columns)),
                          and_(*(or_(col == args.area_id, col.is_(None)) for col in area_columns)))
    if args.due_on is not None:
        window = day_window(args.due_on, _time_zone(db, context))
        stmt = stmt.where(or_(and_(Task.due_at.is_(None), Task.due_date == args.due_on),
                              and_(Task.due_at >= window.start_at, Task.due_at < window.end_at)))
    return stmt


def _check_task_choices(rows, cap):
    if len(rows) > 1:
        raise ToolIssue("clarification", "ambiguous_task", "Multiple tasks match. Select a task by ID.",
                        choices=[_tagged(row, ("id", "title", "status", "due_date", "project_id"))
                                 for row in rows[:cap]], truncated=len(rows) > cap)


def _diagnostic(view):
    # Domain metadata can aggregate large lists and historical details. Keep IDs and times
    # that identify a conflict, together with the stable code.
    keys = ("event_id", "task_id", "start_at", "end_at", "current_status")
    data = {key: view.metadata[key] for key in keys if key in view.metadata}
    if view.code == "overlapping_events":
        data["event_ids"] = view.metadata["event_ids"]
    return {"code": view.code, **data}


def read_registry(engine, embeddings, context, clean, now):
    index = IndexStore(engine)

    def listing(model, keys, filters, *, etag=False):
        def execute(args, *, budget):
            limit = _limit(args, budget)
            with Session(engine) as db:
                stmt = _where_fields(select(model), model, args, filters)
                rows = db.scalars(stmt.order_by(model.id).offset(args.offset).limit(limit))
                return [_tagged(row, keys) if etag else _fields(row, keys) for row in rows]
        return execute

    def tasks(args, *, budget):
        with Session(engine) as db:
            stmt = _task_query(db, context, args).order_by(Task.id)
            cap = _limit(args, budget)
            if args.title is not None:
                # Check all exact matches before pagination can hide a duplicate.
                rows = db.scalars(stmt.limit(cap + 1)).all()
                _check_task_choices(rows, cap)
                return [_tagged(row, _TASK_FIELDS) for row in rows[args.offset:]]
            rows = db.scalars(stmt.offset(args.offset).limit(cap))
            return [_tagged(row, _TASK_FIELDS) for row in rows]

    def task(args, *, budget):
        with Session(engine) as db:
            if args.id is not None:
                return _tagged(CoreService(db, Task).get(args.id), _TASK_FIELDS)
            cap = budget.max_tool_records
            rows = db.scalars(select(Task).where(func.lower(Task.title) == func.lower(args.title))
                              .order_by(Task.id).limit(cap + 1)).all()
            if not rows:
                raise RecordMissing()
            _check_task_choices(rows, cap)
            return _tagged(rows[0], _TASK_FIELDS)

    def schedule(args, *, budget):
        with Session(engine) as db:
            service = ScheduleService(db)
            if args.id is not None and not any((args.start_date, args.end_date, args.start_at, args.end_at)):
                view, tag = service.get_event(args.id, context=context)
                return _tagged(view, _EVENT_FIELDS, tag)
            windows = _windows(db, context, args)
            span = Interval(start_at=windows[0].start_at, end_at=windows[-1].end_at)
            cap = _limit(args, budget)
            rows = service.read_events(span, context=context, limit=cap + 1)
            return {"events": [_tagged(view, _EVENT_FIELDS, tag) for view, tag in rows[:cap]],
                    "truncated": len(rows) > cap}

    def availability(args, *, budget):
        with Session(engine) as db:
            service = ScheduleService(db)
            if args.id is not None and not any((args.start_date, args.end_date, args.start_at, args.end_at)):
                view, tag = service.get_availability(args.id, context=context)
                return _tagged(view, _AVAILABILITY_FIELDS, tag)
            cap = _limit(args, budget)
            entries, free, unknown = {}, [], []
            for window, open_ended_since in _capacity_windows(db, service, context, args):
                budget.remaining_timeout()
                rows, open_, uncertain, _ = service.read_capacity(window, context=context, diagnostic_limit=0,
                                                                  open_ended_since=open_ended_since)
                for row in rows:
                    if len(entries) > cap:
                        break
                    if row.id not in entries:
                        entries[row.id] = _tagged(row, _AVAILABILITY_FIELDS)
                free.extend(slot.model_dump(mode="json") for slot in islice(open_, cap + 1 - len(free)))
                unknown.extend(slot.model_dump(mode="json") for slot in islice(uncertain, cap + 1 - len(unknown)))
            return _bounded_collections(cap, {"free": free, "unknown": unknown, "entries": list(entries.values())})

    def plan(args, *, budget):
        with Session(engine) as db:
            service = PlanService(db)
            if args.revision is None:
                view, tag = service.get_active(args.local_date, context=context)
            else:
                view, tag = service.get_revision(args.local_date, args.revision, context=context)
            cap = _limit(args, budget)
            items = [_fields(item, ("task_id", "title", "status", "scheduled_start", "scheduled_end", "placement"))
                     for item in view.items[:cap + 1]]
            diagnostics = [_diagnostic(item) for item in view.diagnostics[:cap + 1]]
            return {
                **_tagged(view, ("id", "local_date", "revision", "status", "timezone", "base_active_revision"), tag),
                **_bounded_collections(cap, {"items": items, "diagnostics": diagnostics}),
            }

    def conflicts(args, *, budget):
        cap = _limit(args, budget)
        with Session(engine) as db:
            try:
                view = PlanService(db).conflicts(args.local_date, context=context, diagnostic_limit=cap + 1)
            except RecordMissing:
                window = day_window(args.local_date, _time_zone(db, context))
                _, _, _, diagnostics = ScheduleService(db).read_capacity(window, context=context, diagnostic_limit=cap + 1)
                found = {"source": "calendar"}
            else:
                diagnostics = view.diagnostics
                found = {"source": "active_plan", "plan_id": view.plan_id, "revision": view.revision}
            return {**found, "local_date": args.local_date.isoformat(), "truncated": len(diagnostics) > cap,
                    "diagnostics": [_diagnostic(item) for item in diagnostics[:cap]]}

    def pending(args, *, budget):
        with Session(engine) as db:
            views = ProposalService(db).list(context=context, offset=args.offset, limit=_limit(args, budget),
                                             pending_at=now)
            return [_fields(view, ("id", "operation", "target_id", "status", "expires_at")) for view in views]

    def memory(args, *, budget):
        with Session(engine) as db:
            service = MemoryService(db)
            if args.id is None and args.note_id is None:
                return [_fields(view, _MEMORY_FIELDS) for view in
                        service.list(context=context, offset=args.offset, limit=_limit(args, budget), kind=args.kind)]
            if args.note_id is not None:
                view, tag = service.get_note(args.note_id, context=context)
                return {**_tagged(view, ("id", "title", "revision"), tag), "kind": "note",
                        "snippet": truncate_utf8(clean(view.body), 800)}
            view, tag = service.get(args.id, context=context)
            value = getattr(view, "body", None) or getattr(view, "content", None) or getattr(view, "url", "")
            return {**_tagged(view, _MEMORY_FIELDS, tag), "snippet": truncate_utf8(clean(value), 800)}

    def search(args, *, budget):
        query = args.model_copy(update={"limit": _limit(args, budget), "question": clean(args.question)})
        hits = retrieve(index, embeddings, query,
                        embed=lambda inputs, **options: budget.embed(embeddings, inputs, **options))
        per_hit = min(800, budget.remaining_rag_bytes // max(1, len(hits)))
        return [{**{key: hit[key] for key in ("kind", "source_id", "title", "start", "distance", "url")},
                 "text": truncate_utf8(clean(hit["text"]), per_hit)} for hit in hits]

    return {
        "get_tasks": Tool("List tasks by status, exact title, effective area, direct goal/project or local due day. "
                          "An exact deadline takes precedence over a calendar due date.",
                          Tasks, tasks),
        "get_task": Tool("Read a task by ID or exact title. Use ID for ambiguous titles.", TaskTarget, task),
        "get_areas": Tool("List areas, optionally by active status.", Areas, listing(
            Category, ("id", "title", "active"), ("active",))),
        "get_goals": Tool("List goals by status or direct category.", Progress, listing(
            Goal, ("id", "title", "status", "category_id", "target_date"), ("status", "category_id"), etag=True)),
        "get_projects": Tool("List projects by status, direct category or goal.", Projects, listing(
            Project, ("id", "title", "status", "category_id", "goal_id"), ("status", "category_id", "goal_id"), etag=True)),
        "get_schedule": Tool("Read an event by ID or list events in an exact local-date or timestamp range.",
                             CalendarRange, schedule),
        "get_availability": Tool("Read an availability ID or get entries and capacity in an exact date or timestamp range.",
                                 CalendarRange, availability),
        "get_daily_plan": Tool("Read the active plan for a local date or specify a revision.", PlanTarget, plan),
        "get_pending_proposals": Tool("List pending, unexpired proposal IDs and operations.", Page, pending),
        "search_knowledge": Tool("Search indexed notes and documents, with source URLs and bounded snippets.", Search, search),
        "detect_schedule_conflicts": Tool("Read calendar and current active-plan diagnostic codes for one local day.",
                                          PlanDate, conflicts),
        "get_memory": Tool("List explicit memory or read one explicit memory or Note by ID.", MemoryQuery, memory),
    }
