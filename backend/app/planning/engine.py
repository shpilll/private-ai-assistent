"""Deterministic draft placement over a versioned calendar snapshot."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, TypeAdapter

from app.knowledge.schemas import Estimate, LinkId, TaskStatus, Title
from app.planning.ranking import RankExplanation, RankingWeights, RankTask, eligible, rank_tasks, score_task, utc_clock
from app.scheduling.schemas import (
    AvailabilityView, CalendarDay, Diagnostic, EventView, Interval, PositiveMinutes, ReserveMinutes, UtcTimestamp,
)


__all__ = [
    'DraftContent', 'DraftMetrics', 'ManualPlacement', 'ManualPlanResult', 'PlanItem',
    'RankingWeights', 'RankTask', 'generate_draft', 'rank_tasks', 'validate_manual_plan',
]

_ZERO = timedelta()
_DEFAULT_RESERVE_MINUTES = 30
_DEFAULT_WEIGHTS = RankingWeights()
_LIMIT = TypeAdapter(PositiveMinutes)
_RESERVE = TypeAdapter(ReserveMinutes)

Placement = Literal[
    'auto', 'manual', 'unknown_duration', 'insufficient_capacity', 'no_contiguous_slot', 'owner_unscheduled',
]


class PlanItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    task_id: LinkId
    title: Title
    status: TaskStatus
    estimated_minutes: Estimate | None
    due_date: date | None
    due_at: UtcTimestamp | None
    scheduled_start: UtcTimestamp | None
    scheduled_end: UtcTimestamp | None
    explanation: RankExplanation
    placement: Placement


class DraftMetrics(BaseModel):
    model_config = ConfigDict(frozen=True)

    day_minutes: float
    known_free_minutes: float
    unknown_minutes: float
    fixed_minutes: float
    daily_limit_minutes: int | None
    reserve_minutes: int
    task_budget_minutes: float
    scheduled_minutes: float
    remaining_budget_minutes: float


class DraftContent(BaseModel):
    model_config = ConfigDict(frozen=True)

    local_date: date
    timezone: str
    reference_at: UtcTimestamp
    window: Interval
    known_free: tuple[Interval, ...]
    unknown: tuple[Interval, ...]
    fixed_events: tuple[EventView, ...]
    availability: tuple[AvailabilityView, ...]
    items: tuple[PlanItem, ...]
    metrics: DraftMetrics
    diagnostics: tuple[Diagnostic, ...]


class ManualPlacement(BaseModel):
    model_config = ConfigDict(frozen=True)

    task: RankTask
    scheduled_start: UtcTimestamp | None = None
    scheduled_end: UtcTimestamp | None = None


class ManualPlanResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    content: DraftContent | None
    diagnostics: tuple[Diagnostic, ...]


@dataclass(frozen=True)
class _Capacity:
    reference: datetime
    free: tuple[Interval, ...]
    unknown: tuple[Interval, ...]
    fixed_time: timedelta
    limit: int | None
    reserve: int
    task_budget: timedelta


def _minutes(duration: timedelta) -> float:
    return duration / timedelta(minutes=1)


def _duration(intervals: Iterable[Interval]) -> timedelta:
    return sum((slot.end_at - slot.start_at for slot in intervals), _ZERO)


def _clip_union(intervals: Iterable[tuple[datetime, datetime]], start: datetime, end: datetime) -> tuple[Interval, ...]:
    """Count overlapping occupancy once and keep endpoints within the day."""
    result: list[Interval] = []
    for left, right in sorted(intervals):
        left, right = max(left, start), min(right, end)
        if left >= right:
            continue
        if result and result[-1].end_at >= left:
            previous = result.pop()
            left, right = previous.start_at, max(previous.end_at, right)
        result.append(Interval(start_at=left, end_at=right))
    return tuple(result)


def _capacity(calendar: CalendarDay, now: datetime) -> _Capacity:
    start, end = calendar.window.start_at, calendar.window.end_at
    reference = max(utc_clock(now), start)
    free = _clip_union(((slot.start_at, slot.end_at) for slot in calendar.free), reference, end)
    unknown = _clip_union(((slot.start_at, slot.end_at) for slot in calendar.unknown), reference, end)
    fixed = _clip_union(
        ((event.start_at, event.end_at) for event in calendar.events
         if event.status == 'scheduled' and event.end_at is not None),
        start, end,
    )
    settings = calendar.settings
    limit = _LIMIT.validate_python(settings.daily_limit_minutes) if settings.daily_limit_minutes is not None else None
    reserve = (_RESERVE.validate_python(settings.reserve_minutes)
               if settings.reserve_minutes is not None else _DEFAULT_RESERVE_MINUTES)
    fixed_time = _duration(fixed)
    budget = _duration(free) - timedelta(minutes=reserve)
    if limit is not None:
        budget = min(budget, timedelta(minutes=limit) - fixed_time)
    return _Capacity(reference, free, unknown, fixed_time, limit, reserve, max(budget, _ZERO))


def _rankable_slots(capacity: _Capacity) -> tuple[Interval, ...]:
    if not capacity.task_budget:
        return ()
    return tuple(
        Interval(start_at=slot.start_at, end_at=slot.start_at + min(capacity.task_budget, slot.end_at - slot.start_at))
        for slot in capacity.free
    )


def _item(task: RankTask, explanation: RankExplanation, placement: Placement, slot: Interval | None = None) -> PlanItem:
    return PlanItem(
        task_id=task.task_id, title=task.title, status=task.status, estimated_minutes=task.estimated_minutes,
        due_date=task.due_date, due_at=task.due_at, explanation=explanation, placement=placement,
        scheduled_start=slot.start_at if slot else None, scheduled_end=slot.end_at if slot else None,
    )


def _task_diagnostic(code: str, message: str, task_id: int) -> Diagnostic:
    return Diagnostic(code=code, message=message, metadata={'task_id': task_id})


def _summarize(
    calendar: CalendarDay,
    capacity: _Capacity,
    items: list[PlanItem],
    *,
    additional: Iterable[Diagnostic] = (),
) -> DraftContent:
    diagnostics = [entry.model_copy(deep=True) for entry in calendar.diagnostics]
    diagnostics.extend(additional)
    unknown_minutes = _minutes(_duration(capacity.unknown))
    if capacity.unknown:
        diagnostics.append(Diagnostic(
            code='unknown_availability', message='Some remaining availability is unknown',
            metadata={'unknown_minutes': unknown_minutes},
        ))
    fixed_minutes = _minutes(capacity.fixed_time)
    if capacity.limit is not None and capacity.fixed_time > timedelta(minutes=capacity.limit):
        diagnostics.append(Diagnostic(
            code='fixed_workload_exceeded', message='Known fixed events already exceed the daily workload limit',
            metadata={'fixed_minutes': fixed_minutes, 'daily_limit_minutes': capacity.limit},
        ))

    scheduled = _ZERO
    urgent_unmet: list[int] = []
    for item in items:
        if item.estimated_minutes is None:
            diagnostics.append(_task_diagnostic(
                'unknown_task_duration', 'The task estimate is unknown', item.task_id,
            ))
        overdue = item.explanation.deadline_state == 'overdue'
        if overdue:
            diagnostics.append(_task_diagnostic('overdue_task', 'The task deadline has passed', item.task_id))
        after_deadline = False
        short_slot = False
        if item.scheduled_start is not None and item.scheduled_end is not None:
            elapsed = item.scheduled_end - item.scheduled_start
            scheduled += elapsed
            if item.estimated_minutes is not None:
                shortfall = timedelta(minutes=item.estimated_minutes) - elapsed
                short_slot = shortfall > _ZERO
                if short_slot:
                    diagnostics.append(Diagnostic(
                        code='slot_estimate_shortfall', message='The scheduled slot is shorter than the task estimate',
                        metadata={'task_id': item.task_id, 'estimated_minutes': item.estimated_minutes,
                                  'scheduled_minutes': _minutes(elapsed), 'shortfall_minutes': _minutes(shortfall)},
                    ))
            after_deadline = (
                item.scheduled_end > item.due_at if item.due_at is not None
                else item.due_date is not None and calendar.local_date > item.due_date
            )
            if after_deadline:
                diagnostics.append(_task_diagnostic(
                    'slot_after_deadline', 'The scheduled slot ends after the task deadline', item.task_id,
                ))
        if item.explanation.urgent and (item.scheduled_end is None or short_slot or (after_deadline and not overdue)):
            urgent_unmet.append(item.task_id)
    if urgent_unmet:
        diagnostics.append(Diagnostic(
            code='urgent_overload', message='Some urgent tasks have missing, short, or late slots',
            metadata={'task_ids': urgent_unmet},
        ))

    return DraftContent(
        local_date=calendar.local_date, timezone=calendar.timezone, reference_at=capacity.reference,
        window=calendar.window.model_copy(), known_free=capacity.free, unknown=capacity.unknown,
        fixed_events=tuple(event.model_copy(deep=True) for event in calendar.events if event.status == 'scheduled'),
        availability=tuple(entry.model_copy(deep=True) for entry in calendar.availability),
        items=tuple(items), diagnostics=tuple(diagnostics),
        metrics=DraftMetrics(
            day_minutes=_minutes(calendar.window.end_at - calendar.window.start_at),
            known_free_minutes=_minutes(_duration(capacity.free)), unknown_minutes=unknown_minutes,
            fixed_minutes=fixed_minutes, daily_limit_minutes=capacity.limit, reserve_minutes=capacity.reserve,
            task_budget_minutes=_minutes(capacity.task_budget), scheduled_minutes=_minutes(scheduled),
            remaining_budget_minutes=_minutes(capacity.task_budget - scheduled),
        ),
    )


def generate_draft(
    calendar: CalendarDay,
    tasks: Iterable[RankTask],
    *,
    now: datetime,
    weights: RankingWeights = _DEFAULT_WEIGHTS,
) -> DraftContent:
    """Place ranked estimated tasks, earliest fit first, within one elapsed-time budget."""
    capacity = _capacity(calendar, now)
    ranked = rank_tasks(
        tasks, local_date=calendar.local_date, reference_at=capacity.reference.astimezone(ZoneInfo(calendar.timezone)),
        free=_rankable_slots(capacity), weights=weights,
    )
    budget = capacity.task_budget
    free = list(capacity.free)
    items: list[PlanItem] = []
    for row in ranked:
        task = row.task
        if task.estimated_minutes is None:
            items.append(_item(task, row.explanation, 'unknown_duration'))
            continue
        duration = timedelta(minutes=task.estimated_minutes)
        if duration > budget:
            items.append(_item(task, row.explanation, 'insufficient_capacity'))
            continue
        for index, interval in enumerate(free):
            if duration > interval.end_at - interval.start_at:
                continue
            end = interval.start_at + duration
            slot = Interval(start_at=interval.start_at, end_at=end)
            if end == interval.end_at:
                free.pop(index)
            else:
                free[index] = Interval(start_at=end, end_at=interval.end_at)
            budget -= duration
            items.append(_item(task, row.explanation, 'auto', slot))
            break
        else:
            items.append(_item(task, row.explanation, 'no_contiguous_slot'))
    return _summarize(calendar, capacity, items)


def _slot_conflict(
    calendar: CalendarDay, capacity: _Capacity, slot: Interval, occupied: list[tuple[int, Interval]], task_id: int,
) -> Diagnostic | None:
    if not (calendar.window.start_at <= slot.start_at < slot.end_at <= calendar.window.end_at):
        return _task_diagnostic('slot_outside_free', 'The slot must stay within the local planning day', task_id)
    if slot.start_at < capacity.reference:
        return _task_diagnostic('slot_in_past', 'The slot starts before the planning reference', task_id)
    if not any(free.start_at <= slot.start_at and slot.end_at <= free.end_at for free in capacity.free):
        return _task_diagnostic('slot_outside_free', 'The slot must stay within known free time', task_id)
    for other_id, other in occupied:
        if slot.start_at < other.end_at and other.start_at < slot.end_at:
            return Diagnostic(
                code='slot_overlap', message='The slot overlaps another timed task',
                metadata={'task_id': task_id, 'other_task_id': other_id},
            )
    return None


def validate_manual_plan(
    calendar: CalendarDay,
    placements: Iterable[ManualPlacement],
    *,
    now: datetime,
    weights: RankingWeights = _DEFAULT_WEIGHTS,
) -> ManualPlanResult:
    """Validate a full ordered replacement. A conflicting batch has no proposed content."""
    capacity = _capacity(calendar, now)
    reference = capacity.reference.astimezone(ZoneInfo(calendar.timezone))
    longest = max((slot.end_at - slot.start_at for slot in _rankable_slots(capacity)), default=_ZERO)
    occupied: list[tuple[int, Interval]] = []
    items: list[PlanItem] = []
    notes: list[Diagnostic] = []
    errors: list[Diagnostic] = []
    seen: set[int] = set()
    for placement in placements:
        task, start, end = placement.task, placement.scheduled_start, placement.scheduled_end
        if task.task_id in seen:
            errors.append(_task_diagnostic('duplicate_task', 'The task appears more than once', task.task_id))
            continue
        seen.add(task.task_id)

        timed = start is not None or end is not None
        placeable = eligible(task, capacity.reference)
        if task.status in ('done', 'cancelled') or timed and not placeable:
            errors.append(_task_diagnostic('ineligible_task', 'The task status prevents this placement', task.task_id))
            continue

        explanation = score_task(task, reference, capacity.reference, longest, weights)
        if not timed:
            if not placeable:
                notes.append(_task_diagnostic(
                    'ineligible_task', 'The task requires owner review before it can be scheduled', task.task_id,
                ))
            items.append(_item(task, explanation, 'owner_unscheduled'))
            continue
        if start is None or end is None or start >= end:
            errors.append(_task_diagnostic('invalid_slot', 'A slot needs both endpoints in time order', task.task_id))
            continue

        slot = Interval(start_at=start, end_at=end)
        conflict = _slot_conflict(calendar, capacity, slot, occupied, task.task_id)
        if conflict is not None:
            errors.append(conflict)
            continue
        occupied.append((task.task_id, slot))
        items.append(_item(task, explanation, 'manual', slot))

    scheduled = _duration(slot for _, slot in occupied)
    if scheduled > capacity.task_budget:
        errors.append(Diagnostic(
            code='workload_exceeded', message='The planned slots exceed the workload budget after reserve and fixed events',
            metadata={'scheduled_minutes': _minutes(scheduled), 'task_budget_minutes': _minutes(capacity.task_budget)},
        ))
    if errors:
        return ManualPlanResult(content=None, diagnostics=tuple(errors))
    content = _summarize(calendar, capacity, items, additional=notes)
    return ManualPlanResult(content=content, diagnostics=content.diagnostics)
