"""Transaction-neutral daily plan snapshots, edits, and guarded transitions."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from itertools import islice
import json
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.db.models import Category, Goal, OperationAudit, Project, Task, TaskStatusHistory
from app.db.records import RecordMissing
from app.knowledge.service import acquire_core_lock, resource_etag
from app.planning.engine import DraftContent, ManualPlacement, RankTask, generate_draft, validate_manual_plan
from app.planning.models import DailyPlan
from app.planning.ranking import utc_clock
from app.planning.schemas import (
    ActiveBase, CapturedContext, CurrentTaskStatus, DraftMode, DraftReplacement, PlanConflicts, PlanDependencies,
    PlanProposalSnapshot, PlanView, RevisionSummary,
)
from app.policy import ExecutionContext, Origin, ScheduledPlanGrant, has_scheduled_plan_grant
from app.scheduling.schemas import CalendarDay, Diagnostic
from app.scheduling.service import ScheduleService


def _owner(context: ExecutionContext) -> None:
    if not isinstance(context, ExecutionContext) or context.origin is not Origin.OWNER_HTTP:
        raise HTTPException(403, 'Owner execution context required')


def _digest(value) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def _problem(status: int, code: str, message: str, *, diagnostics: Iterable[Diagnostic] = ()) -> HTTPException:
    return HTTPException(status, detail={
        'code': code, 'message': message, 'diagnostics': [entry.model_dump(mode='json') for entry in diagnostics],
    })


def _confirm(tag: str, if_match: str | None) -> None:
    if if_match is None:
        raise HTTPException(428, 'Supply the current strong ETag in If-Match')
    if if_match != tag:
        raise HTTPException(412, 'If-Match must be the exact current strong resource ETag')


def elapsed_slot_diagnostics(plan: DailyPlan, *, now: datetime) -> tuple[Diagnostic, ...]:
    """Check timed slots against the live UTC clock, independently of captured inputs."""
    clock = utc_clock(now)
    content = DraftContent.model_validate(plan.content)
    return tuple(
        Diagnostic(code='slot_elapsed', message='The scheduled slot has ended',
                   metadata={'task_id': item.task_id, 'scheduled_end': item.scheduled_end.isoformat()})
        for item in content.items if item.scheduled_end is not None and item.scheduled_end <= clock
    )


@dataclass(frozen=True)
class _PlanInputs:
    calendar: CalendarDay
    tasks: dict[int, RankTask]
    ambiguous_tasks: set[int]
    dependencies: PlanDependencies

    def material_digest(self) -> str:
        return _digest([
            self.calendar.settings.model_dump(mode='json', exclude={'version'}),
            self.calendar.window.model_dump(mode='json'),
            [entry.model_dump(mode='json') for entry in self.calendar.free],
            [entry.model_dump(mode='json') for entry in self.calendar.unknown],
            sorted({(event.start_at.isoformat(), event.end_at.isoformat() if event.end_at is not None else '')
                    for event in self.calendar.events}),
            [task.model_dump(mode='json', exclude={'title'}) for task in self.tasks.values()],
            sorted(self.ambiguous_tasks),
        ])


class PlanService:
    def __init__(self, session: Session):
        self.session = session
        self.schedule = ScheduleService(session)

    def generate_draft(self, local_date: date, *, context: ExecutionContext, items: DraftReplacement | None = None,
                       require_active: bool = False, now: datetime | None = None) -> tuple[PlanView, str]:
        """Flush a draft in the caller's transaction, optionally based on an active revision."""
        _owner(context)
        self._lock()
        base = self._base(local_date)
        base_active = base.revision if base is not None and base.status == 'active' else None
        if require_active and base_active is None:
            raise RecordMissing()
        return self._create_draft(local_date, base, items, now)

    def _create_draft(self, local_date: date, base: ActiveBase | None, items: DraftReplacement | None,
                      now: datetime | None) -> tuple[PlanView, str]:
        base_active = base.revision if base is not None and base.status == 'active' else None
        latest = self.session.scalar(select(func.max(DailyPlan.revision)).where(DailyPlan.local_date == local_date))
        row = DailyPlan(local_date=local_date, revision=(latest or 0) + 1, base_active_revision=base_active)
        self._set_draft_content(row, base, items, now)
        self.session.add(row)
        self.session.flush()
        return self._view(row)

    def generate_scheduled_morning(self, local_date: date, *, context: ExecutionContext,
                                   now: datetime) -> PlanView | None:
        if not has_scheduled_plan_grant(context, ScheduledPlanGrant.DRAFT, local_date):
            raise HTTPException(403, 'Scheduled morning grant required')
        self._lock()
        exists = self.session.scalar(select(DailyPlan.id).where(
            DailyPlan.local_date == local_date, DailyPlan.status.in_(('draft', 'active')),
        ).limit(1))
        if exists is not None:
            return None
        view, _ = self._create_draft(local_date, self._base(local_date), None, now)
        return view

    def adaptation_fingerprint(self, local_date: date) -> str | None:
        """Check active-plan conflicts without running the planner."""
        self._lock(shared=True)
        base = self._base(local_date)
        if base is None or base.status != 'active':
            return None
        row = self._by_id(base.id)
        content = DraftContent.model_validate(row.content)
        captured = self._captured(row)
        inputs = self._inputs(local_date, {item.task_id for item in content.items}, mode=captured.mode)
        material = inputs.material_digest()
        if material == captured.material_digest:
            return None
        # Older plans have exact dependency hashes but no material projection.
        # Use the same conflict detection as the owner's plan view for those revisions.
        if not any(self._conflict_diagnostics(inputs, captured, content)):
            return None
        return _digest([base.id, base.version, material])

    def prepare_scheduled_adaptation(self, local_date: date, *, context: ExecutionContext, fingerprint: str,
                                     now: datetime) -> PlanProposalSnapshot | None:
        if not has_scheduled_plan_grant(context, ScheduledPlanGrant.ADAPT, local_date):
            raise HTTPException(403, 'Scheduled adaptation grant required')
        self._lock()
        try:
            current = self.adaptation_fingerprint(local_date)
        except HTTPException as error:
            if error.status_code not in (409, 422):
                raise
            return None
        if current != fingerprint:
            return None
        view, tag = self._create_draft(local_date, self._base(local_date), None, now)
        return self._proposal_snapshot(self._by_id(view.id), if_match=tag)

    def replace_draft(self, local_date: date, revision: int, data: DraftReplacement, *, context: ExecutionContext,
                      if_match: str | None, now: datetime | None = None,
                      plan_id: int | None = None) -> tuple[PlanView, str]:
        """Flush one checked full replacement in the caller's transaction."""
        _owner(context)
        self._lock()
        row, base = self._checked_draft(local_date, revision, if_match, plan_id)
        self._set_draft_content(row, base, data, now)
        row.version += 1
        self.session.flush()
        return self._view(row)

    def check_draft_replacement(self, local_date: date, revision: int, *, context: ExecutionContext,
                                if_match: str, plan_id: int) -> None:
        """Check the exact reviewed draft and the active baseline captured with it."""
        _owner(context)
        self._lock(shared=True)
        self._checked_draft(local_date, revision, if_match, plan_id)

    def _checked_draft(self, local_date, revision, if_match, plan_id):
        row = self._revision(local_date, revision)
        if plan_id is not None and row.id != plan_id:
            raise RecordMissing()
        _confirm(self._view(row)[1], if_match)
        self._require_draft(row)
        base = self._base(local_date)
        self._require_base(self._captured(row).active_base, base)
        return row, base

    def get_active(self, local_date: date, *, context: ExecutionContext) -> tuple[PlanView, str]:
        _owner(context)
        self._lock(shared=True)
        return self._view(self._active(local_date))

    def list_revisions(self, local_date: date, *, context: ExecutionContext) -> list[RevisionSummary]:
        _owner(context)
        rows = self.session.scalars(
            select(DailyPlan).where(DailyPlan.local_date == local_date).order_by(DailyPlan.revision.desc())
            .execution_options(populate_existing=True),
        )
        return [RevisionSummary.model_validate(row) for row in rows]

    def get_revision(self, local_date: date, revision: int, *, context: ExecutionContext) -> tuple[PlanView, str]:
        _owner(context)
        self._lock(shared=True)
        return self._view(self._revision(local_date, revision))

    def conflicts(self, local_date: date, *, context: ExecutionContext,
                  diagnostic_limit: int | None = None) -> PlanConflicts:
        _owner(context)
        self._lock(shared=True)
        row = self._active(local_date)
        content = DraftContent.model_validate(row.content)
        captured = self._captured(row)
        try:
            current = self._inputs(local_date, {item.task_id for item in content.items}, mode=captured.mode,
                                   diagnostic_limit=diagnostic_limit)
        except HTTPException as error:
            if error.status_code not in (409, 422):
                raise
            return PlanConflicts(plan_id=row.id, local_date=local_date, revision=row.revision, diagnostics=(
                Diagnostic(code='calendar_unavailable', message='The current settings cannot produce this local day',
                           metadata={'detail': error.detail}),
            ))

        diagnostics = tuple(islice(self._conflict_diagnostics(current, captured, content), diagnostic_limit))
        return PlanConflicts(plan_id=row.id, local_date=local_date, revision=row.revision, diagnostics=diagnostics)

    def _conflict_diagnostics(self, current, captured, content):
        yield from current.calendar.diagnostics
        yield from self._dependency_changes(captured.dependencies, current.dependencies)
        for item in content.items:
            task = current.tasks.get(item.task_id)
            if task is None:
                yield Diagnostic(code='task_missing', message='A planned task was deleted',
                                 metadata={'task_id': item.task_id})
            elif task.status != item.status:
                yield Diagnostic(code='task_status_changed', message='A planned task changed status',
                                 metadata={'task_id': item.task_id, 'current_status': task.status})
            if item.scheduled_start is not None and not any(
                free.start_at <= item.scheduled_start and item.scheduled_end <= free.end_at
                for free in current.calendar.free
            ):
                yield Diagnostic(code='slot_no_longer_free', message='A planned slot is no longer known free',
                                 metadata={'task_id': item.task_id})

    def close(self, local_date: date, revision: int, *, context: ExecutionContext,
              if_match: str | None) -> tuple[PlanView, str]:
        """Flush an owner's reviewed closure and its audit in the caller's transaction."""
        _owner(context)
        self._lock()
        row = self._revision(local_date, revision)
        _confirm(self._view(row)[1], if_match)
        if row.status != 'active':
            raise _problem(409, 'plan_not_active', 'Only an active revision can be closed')
        row.status = 'closed'
        row.closed_at = datetime.now(UTC)
        row.version += 1
        self.session.add(OperationAudit(
            request_id=context.request_id, origin=context.origin.value, actor_class='owner',
            operation='plan_close', object_type='daily_plan', object_id=row.id, result='applied',
        ))
        self.session.flush()
        return self._view(row)

    def get_draft_for_proposal(self, plan_id: int | None = None, *, context: ExecutionContext, if_match: str | None,
                               local_date: date | None = None, revision: int | None = None) -> PlanProposalSnapshot:
        """Check exact draft, source inputs, and active baseline without committing.

        The caller is the owner proposal service. This acquires the exclusive
        core lock so the checked snapshot can be sealed in the same transaction.
        Supply a plan ID, its date and revision, or both to verify the address.
        """
        _owner(context)
        self._lock()
        if plan_id is None:
            if local_date is None or revision is None:
                raise ValueError('Supply a plan ID or both the date and revision')
            row = self._revision(local_date, revision)
        else:
            row = self._by_id(plan_id)
            if ((local_date is not None and row.local_date != local_date)
                    or (revision is not None and row.revision != revision)):
                raise RecordMissing()
        return self._proposal_snapshot(row, if_match=if_match)

    def _proposal_snapshot(self, row: DailyPlan, *, if_match: str | None) -> PlanProposalSnapshot:
        self._require_draft(row)
        if if_match is None:
            raise HTTPException(428, 'Supply the current strong ETag in If-Match')
        captured = self._captured(row)
        base = self._base(row.local_date)
        self._require_base(captured.active_base, base)
        view, tag = self._view(row)
        settings = self.schedule._settings_view()
        if settings != captured.dependencies.settings:
            raise _problem(409, 'plan_inputs_changed', 'Review the draft after scheduling settings change',
                           diagnostics=(Diagnostic(code='settings_changed', message='Scheduling settings changed'),))
        current = self._inputs(row.local_date, {item.task_id for item in view.items}, mode=captured.mode)
        changes = self._dependency_changes(captured.dependencies, current.dependencies)
        if changes:
            raise _problem(409, 'plan_inputs_changed', 'Review the draft after planning inputs change',
                           diagnostics=changes)
        _confirm(tag, if_match)
        return PlanProposalSnapshot(
            plan_id=row.id, local_date=row.local_date, revision=row.revision, etag=tag,
            dependency_digest=_digest(current.dependencies.model_dump(mode='json')), active_base=base,
        )

    def _set_draft_content(self, row: DailyPlan, base: ActiveBase | None,
                           items: DraftReplacement | None, now: datetime | None) -> None:
        if items is not None and not isinstance(items, DraftReplacement):
            raise TypeError('Use a validated DraftReplacement')
        clock = datetime.now(UTC) if now is None else utc_clock(now)
        mode: DraftMode = 'automatic' if items is None else 'manual'
        requested = {entry.task_id for entry in items.items} if items is not None else set()
        inputs = self._inputs(row.local_date, requested, mode=mode)
        missing = sorted(requested - inputs.tasks.keys())
        if missing:
            raise _problem(422, 'unknown_plan_task', 'Each plan item must reference an existing task',
                           diagnostics=(Diagnostic(code='task_missing', message='A requested task does not exist',
                                                   metadata={'task_ids': missing}),))
        if items is None:
            content = generate_draft(inputs.calendar, inputs.tasks.values(), now=clock)
        else:
            result = validate_manual_plan(inputs.calendar, (
                ManualPlacement(task=inputs.tasks[item.task_id], scheduled_start=item.scheduled_start,
                                scheduled_end=item.scheduled_end)
                for item in items.items
            ), now=clock)
            if result.content is None:
                raise _problem(409, 'invalid_plan_items', 'The replacement has conflicting plan items',
                               diagnostics=result.diagnostics)
            content = result.content
        ambiguous = sorted(inputs.ambiguous_tasks & {item.task_id for item in content.items})
        if ambiguous:
            warning = Diagnostic(code='ambiguous_task_area', message='Some tasks have conflicting historical area links',
                                 metadata={'task_ids': ambiguous})
            content = content.model_copy(update={'diagnostics': (*content.diagnostics, warning)})

        row.timezone = content.timezone
        row.content = content.model_dump(mode='json')
        row.captured_context = CapturedContext(
            mode=mode, dependencies=inputs.dependencies, active_base=base, material_digest=inputs.material_digest(),
        ).model_dump(mode='json')

    def _inputs(self, local_date: date, selected: set[int], *,
                mode: DraftMode, diagnostic_limit: int | None = None) -> _PlanInputs:
        calendar = self.schedule._calendar_days(local_date, local_date, diagnostic_limit=diagnostic_limit)[0]
        zone = ZoneInfo(calendar.timezone)
        history = (select(TaskStatusHistory.task_id, func.max(TaskStatusHistory.changed_at).label('completed_at'))
                   .where(TaskStatusHistory.to_status == 'done').group_by(TaskStatusHistory.task_id).subquery())
        completed_at = func.greatest(Task.completed_at, history.c.completed_at)
        scope = Task.id.in_(selected)
        if mode == 'automatic':
            # Include every potentially eligible deferred task independently of the clock.
            scope = or_(scope, Task.status.in_(('todo', 'in_progress')),
                        and_(Task.status == 'deferred', Task.deferred_until.is_not(None)))
        query = (select(Task, scope, completed_at).outerjoin(history, history.c.task_id == Task.id)
                 .where(or_(scope, completed_at.is_not(None)))
                 .order_by(Task.id).execution_options(populate_existing=True))
        records = self.session.execute(query).all()
        projects = self._linked(Project, {task.project_id for task, _, _ in records})
        goals = self._linked(Goal, {task.goal_id for task, _, _ in records} | {p.goal_id for p in projects.values()})

        def area_ids(task: Task) -> set[int]:
            project = projects.get(task.project_id)
            goal = goals.get(task.goal_id)
            project_goal = goals.get(project.goal_id) if project is not None else None
            return {record.category_id for record in (task, project, goal, project_goal) if record is not None} - {None}

        linked = [(task, area_ids(task)) for task, in_scope, _ in records if in_scope]
        used_areas = {area for _, ids in linked for area in ids}
        areas = self._linked(Category, used_areas)
        completions = {}
        for task, _, last in records:
            if last is None:
                continue
            ids = area_ids(task)
            if len(ids) == 1 and (area_id := next(iter(ids))) in used_areas:
                if area_id not in completions or completions[area_id] < last:
                    completions[area_id] = last

        tasks, fingerprints, ambiguous = {}, {}, set()
        for task, ids in linked:
            if len(ids) > 1:
                ambiguous.add(task.id)
            area_id = next(iter(ids)) if len(ids) == 1 else None
            last = completions.get(area_id)
            model = RankTask(
                task_id=task.id, title=task.title, status=task.status, priority=task.priority,
                area_priority=areas[area_id].strategic_priority if area_id is not None else None,
                due_date=task.due_date, due_at=task.due_at, deferred_until=task.deferred_until,
                estimated_minutes=task.estimated_minutes, last_area_completion=last.astimezone(zone).date() if last else None,
            )
            tasks[task.id] = model
            fingerprints[str(task.id)] = _digest([
                task.version, task.category_id, task.goal_id, task.project_id, model.model_dump(mode='json'),
            ])
        used_projects = {task.project_id for task, _ in linked} - {None}
        used_goals = ({task.goal_id for task, _ in linked} | {projects[id_].goal_id for id_ in used_projects}) - {None}
        dependencies = PlanDependencies(
            settings=calendar.settings, window=calendar.window,
            events={str(event.id): event.version for event in calendar.events},
            availability={str(entry.id): entry.version for entry in calendar.availability},
            tasks=fingerprints, projects={str(id_): resource_etag(projects[id_]) for id_ in used_projects},
            goals={str(id_): resource_etag(goals[id_]) for id_ in used_goals},
            areas={str(id_): resource_etag(area) for id_, area in areas.items()},
            completions={str(id_): completed for id_, completed in completions.items()},
        )
        return _PlanInputs(calendar, tasks, ambiguous, dependencies)

    def _linked(self, model, ids: set[int | None]) -> dict:
        if not (ids := ids - {None}):
            return {}
        rows = self.session.scalars(select(model).where(model.id.in_(ids)).execution_options(populate_existing=True))
        return {row.id: row for row in rows}

    @staticmethod
    def _dependency_changes(before: PlanDependencies, after: PlanDependencies) -> list[Diagnostic]:
        fields = (
            ('settings', 'Scheduling settings changed'),
            ('window', 'The local day boundaries changed'),
            ('events', 'Fixed event records changed within the local day'),
            ('availability', 'Availability records changed within the local day'),
            ('tasks', 'Candidate or planned tasks changed'),
            ('projects', 'Projects linked to planning tasks changed'),
            ('goals', 'Goals linked to planning tasks changed'),
            ('areas', 'Areas linked to planning tasks changed'),
            ('completions', 'The most recent task completion in a planning area changed'),
        )
        return [Diagnostic(code=f'{field}_changed', message=message) for field, message in fields
                if getattr(before, field) != getattr(after, field)]

    def _lock(self, *, shared: bool = False) -> None:
        with self.session.no_autoflush:
            acquire_core_lock(self.session, shared=shared)

    def _revision(self, local_date: date, revision: int) -> DailyPlan:
        return self._required(select(DailyPlan).where(DailyPlan.local_date == local_date, DailyPlan.revision == revision))

    def _by_id(self, plan_id: int) -> DailyPlan:
        return self._required(select(DailyPlan).where(DailyPlan.id == plan_id))

    def _active(self, local_date: date) -> DailyPlan:
        return self._required(select(DailyPlan).where(DailyPlan.local_date == local_date, DailyPlan.status == 'active'))

    def _required(self, query) -> DailyPlan:
        row = self.session.scalars(query.execution_options(populate_existing=True)).one_or_none()
        if row is None:
            raise RecordMissing()
        return row

    def _base(self, local_date: date) -> ActiveBase | None:
        row = self.session.scalar(
            select(DailyPlan).where(DailyPlan.local_date == local_date, DailyPlan.status.in_(('active', 'closed')))
            .order_by(DailyPlan.revision.desc()).limit(1).execution_options(populate_existing=True),
        )
        return ActiveBase.model_validate(row) if row is not None else None

    @staticmethod
    def _captured(row: DailyPlan) -> CapturedContext:
        return CapturedContext.model_validate(row.captured_context)

    @staticmethod
    def _require_draft(row: DailyPlan) -> None:
        if row.status != 'draft':
            raise _problem(409, 'plan_not_draft', 'Only draft revisions can be edited or proposed')

    @staticmethod
    def _require_base(expected: ActiveBase | None, current: ActiveBase | None) -> None:
        if expected != current:
            raise _problem(409, 'active_plan_changed', 'The active plan baseline changed after this draft was created')

    def _view(self, row: DailyPlan) -> tuple[PlanView, str]:
        content = DraftContent.model_validate(row.content)
        task_ids = [item.task_id for item in content.items]
        statuses = dict(self.session.execute(select(Task.id, Task.status).where(Task.id.in_(task_ids))).tuples().all())
        live = tuple(CurrentTaskStatus(task_id=id_, status=statuses.get(id_), missing=id_ not in statuses)
                     for id_ in task_ids)
        view = PlanView(
            **content.model_dump(exclude={'local_date', 'timezone'}),
            **RevisionSummary.model_validate(row).model_dump(),
            current_task_statuses=live,
        )
        tag = _digest([resource_etag(row), [task.model_dump(mode='json') for task in live]])
        return view, f'"{tag}"'
