"""Pure task ranking, with explicit urgency and fit inputs."""

from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from app.knowledge.schemas import Estimate, LinkId, Priority, StrategicPriority, TaskStatus, Title
from app.scheduling.schemas import Interval, LocalDate, UtcTimestamp


class RankTask(BaseModel):
    model_config = ConfigDict(frozen=True)

    task_id: LinkId
    title: Title
    status: TaskStatus
    priority: Priority
    area_priority: StrategicPriority | None
    due_date: LocalDate | None
    due_at: UtcTimestamp | None
    deferred_until: UtcTimestamp | None
    estimated_minutes: Estimate | None
    last_area_completion: LocalDate | None


Weight = Annotated[int, Field(strict=True, ge=0)]


class RankingWeights(BaseModel):
    model_config = ConfigDict(frozen=True)

    priority: Weight = 3
    area: Weight = 2
    urgency: Weight = 6
    lateness: Weight = 1
    fit: Weight = 2
    stalled: Weight = 1


DeadlineState = Literal['overdue', 'due_today', 'due_soon', 'future', 'none']
Fit = Literal['fits', 'no_contiguous_slot', 'unknown_duration']


class RankExplanation(BaseModel):
    model_config = ConfigDict(frozen=True)

    score: int
    priority_score: int
    area_score: int
    urgency_score: int
    lateness_score: int
    fit_score: int
    stalled_score: int
    deadline_state: DeadlineState
    fit: Fit
    urgent: bool


class RankedTask(BaseModel):
    model_config = ConfigDict(frozen=True)

    task: RankTask
    explanation: RankExplanation


_PRIORITY = {'low': 1, 'normal': 2, 'high': 3, 'critical': 4}
_URGENCY = {'overdue': 4, 'due_today': 3, 'due_soon': 1, 'future': 0, 'none': 0}
_UTC_TIMESTAMP = TypeAdapter(UtcTimestamp)
_DEFAULT_WEIGHTS = RankingWeights()


def utc_clock(reference_at: datetime) -> datetime:
    if not isinstance(reference_at, datetime):
        raise ValueError('The planning clock must be an aware datetime')
    return _UTC_TIMESTAMP.validate_python(reference_at)


def eligible(task: RankTask, reference_at: datetime) -> bool:
    return task.status in ('todo', 'in_progress') or (
        task.status == 'deferred' and task.deferred_until is not None and task.deferred_until <= reference_at
    )


def _deadline(
    task: RankTask, reference_date: date, reference_at: datetime, reference_utc: datetime,
) -> tuple[DeadlineState, int]:
    if task.due_at is not None:
        if task.due_at < reference_utc:
            return 'overdue', 1 + (reference_utc - task.due_at).days
        try:
            due_local_date = task.due_at.astimezone(reference_at.tzinfo).date()
        except OverflowError:
            return 'future', 0
        days_until = (due_local_date - reference_date).days
    elif task.due_date is not None:
        days_until = (task.due_date - reference_date).days
        if days_until < 0:
            return 'overdue', -days_until
    else:
        return 'none', 0
    if days_until == 0:
        return 'due_today', 0
    if days_until <= 3:
        return 'due_soon', 0
    return 'future', 0


def score_task(
    task: RankTask,
    reference_at: datetime,
    reference_utc: datetime,
    longest: timedelta,
    weights: RankingWeights,
) -> RankExplanation:
    reference_date = reference_at.date()
    deadline_state, days_late = _deadline(task, reference_date, reference_at, reference_utc)
    if task.estimated_minutes is None:
        fit = 'unknown_duration'
    elif timedelta(minutes=task.estimated_minutes) <= longest:
        fit = 'fits'
    else:
        fit = 'no_contiguous_slot'

    stale_weeks = 0
    if task.last_area_completion is not None:
        stale_weeks = min(4, max(0, (reference_date - task.last_area_completion).days // 7))
    components = dict(
        priority_score=weights.priority * _PRIORITY[task.priority],
        area_score=weights.area * ((task.area_priority or 3) - 3),
        urgency_score=weights.urgency * _URGENCY[deadline_state],
        lateness_score=weights.lateness * min(7, days_late),
        fit_score=weights.fit * (fit == 'fits'),
        stalled_score=weights.stalled * stale_weeks,
    )
    return RankExplanation(
        **components, score=sum(components.values()), deadline_state=deadline_state, fit=fit,
        urgent=eligible(task, reference_utc) and (task.priority == 'critical' or deadline_state in ('overdue', 'due_today')),
    )


def _sort_key(row: RankedTask) -> tuple:
    task = row.task
    # Keep both deadline types ordered without assigning a wall time to a date.
    if task.due_at is not None:
        deadline = (0, task.due_at)
    elif task.due_date is not None:
        deadline = (1, task.due_date)
    else:
        deadline = (2, None)
    return -row.explanation.score, deadline, task.task_id


def rank_tasks(
    tasks: Iterable[RankTask],
    *,
    local_date: date,
    reference_at: datetime,
    free: Iterable[Interval],
    weights: RankingWeights = _DEFAULT_WEIGHTS,
) -> tuple[RankedTask, ...]:
    """Rank eligible tasks against known contiguous free intervals.

    Pass the effective reference in the owner's zone. Its local date determines
    deadline-day labels and completion recency. The requested date describes
    the free intervals and has no actionable fit once it has elapsed.
    Exact deadline and release comparisons use UTC instants. Task IDs must be unique.
    """
    reference_utc = utc_clock(reference_at)
    longest = timedelta()
    if reference_at.date() <= local_date:
        longest = max(
            (slot.end_at - max(slot.start_at, reference_utc) for slot in free),
            default=timedelta(),
        )

    seen: set[int] = set()
    ranked: list[RankedTask] = []
    for task in tasks:
        if task.task_id in seen:
            raise ValueError(f'Task ID {task.task_id} appears more than once')
        seen.add(task.task_id)
        if eligible(task, reference_utc):
            explanation = score_task(task, reference_at, reference_utc, longest, weights)
            ranked.append(RankedTask(task=task, explanation=explanation))
    return tuple(sorted(ranked, key=_sort_key))
