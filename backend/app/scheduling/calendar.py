"""Local day boundaries and conservative calendar interval arithmetic."""

from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from app.scheduling.schemas import AvailabilityView, Diagnostic, EventView, Interval


def _local_midnight(day: date, zone: ZoneInfo) -> tuple[datetime, bool]:
    wall = datetime.combine(day, time.min)
    first = wall.replace(tzinfo=zone).astimezone(UTC)
    second = wall.replace(tzinfo=zone, fold=1).astimezone(UTC)
    if first.astimezone(zone).replace(tzinfo=None) == wall:
        # Some fallbacks revisit the previous date after midnight has already occurred.
        disjoint = (first != second and second.astimezone(zone).replace(tzinfo=None) == wall
                    and (second - datetime.resolution).astimezone(zone).date() < day)
        return first, disjoint

    # A clock change can skip midnight. Find the first real instant of the
    # new local date between the offsets on either side of the change.
    low, high = sorted((first, second))
    while high - low > datetime.resolution:
        middle = low + (high - low) // 2
        if middle.astimezone(zone).date() < day:
            low = middle
        else:
            high = middle
    return high, False


def day_window(day: date, zone: ZoneInfo) -> Interval:
    try:
        start, start_disjoint = _local_midnight(day, zone)
        end, end_disjoint = _local_midnight(day + timedelta(days=1), zone)
    except (OverflowError, ValueError) as exc:
        raise HTTPException(422, 'Local date is outside the supported datetime range') from exc
    if start_disjoint or end_disjoint:
        raise HTTPException(422, detail=Diagnostic(
            code='disjoint_local_day', message='This local date spans disjoint intervals in the selected timezone',
            metadata={'local_date': day.isoformat(), 'timezone': zone.key},
        ).model_dump(mode='json'))
    if end <= start:
        raise HTTPException(422, detail=Diagnostic(
            code='nonexistent_local_day', message='This local date does not exist in the selected timezone',
            metadata={'local_date': day.isoformat(), 'timezone': zone.key},
        ).model_dump(mode='json'))
    return Interval(start_at=start, end_at=end)


def local_dates(start: date, end: date) -> list[date]:
    days = (end - start).days + 1
    if not 1 <= days <= 31:
        raise HTTPException(422, 'Use an inclusive range of 1 to 31 local days in chronological order')
    return [start + timedelta(days=i) for i in range(days)]


def interval_json(start: datetime, end: datetime) -> dict:
    return Interval(start_at=start, end_at=end).model_dump(mode='json')


class UnresolvedOpenEventEnd(Exception):
    pass


def open_event_cutoff(start_at: datetime, *, window_start: datetime, zone: ZoneInfo) -> datetime:
    """Resolve the end of the event's start day if it can affect the requested interval."""
    try:
        day = start_at.astimezone(zone).date()
        midnight = datetime.combine(day + timedelta(days=1), time.min)
        # If both interpretations of the next midnight precede the request, even
        # a repeated or skipped midnight cannot create uncertainty in its window.
        latest_end = max(midnight.replace(tzinfo=zone, fold=fold).astimezone(UTC) for fold in (0, 1))
        if latest_end <= window_start:
            return latest_end
        bounds = day_window(day, zone)
    except (HTTPException, OverflowError, ValueError):
        raise UnresolvedOpenEventEnd() from None
    if not bounds.start_at <= start_at < bounds.end_at:
        raise UnresolvedOpenEventEnd()
    return bounds.end_at


def capacity_for_day(
    window: Interval, events: list[EventView], availability: list[AvailabilityView], *,
    diagnostic_limit: int | None = None,
    open_event_end: Callable[[datetime], datetime] | None = None,
) -> tuple[list[Interval], list[Interval], list[Diagnostic]]:
    """Sweep the clipped half-open intervals in UTC with busy taking precedence."""
    changes: dict[datetime, Counter] = defaultdict(Counter)
    changes[window.start_at]
    changes[window.end_at]
    diagnostics: list[Diagnostic] = []

    def mark(state: str, start: datetime, end: datetime):
        start = max(start, window.start_at)
        end = min(end, window.end_at)
        changes[start][state] += 1
        changes[end][state] -= 1

    for row in availability:
        mark(row.state, row.start_at, row.end_at)

    fixed: list[EventView] = []
    for row in events:
        if row.end_at is None:
            end = min(window.end_at, open_event_end(row.start_at)) if open_event_end else window.end_at
            start = max(row.start_at, window.start_at)
            if end <= start:
                continue
            mark('unknown', start, end)
            if diagnostic_limit is None or len(diagnostics) < diagnostic_limit:
                diagnostics.append(Diagnostic(
                    code='open_ended_event', message='The rest of the start day has uncertain capacity',
                    metadata={'event_id': row.id, **interval_json(start, end)},
                ))
            continue
        mark('busy', row.start_at, row.end_at)
        if diagnostic_limit is None or len(diagnostics) < diagnostic_limit:
            fixed = [previous for previous in fixed if previous.end_at > row.start_at]
            remaining = None if diagnostic_limit is None else diagnostic_limit - len(diagnostics)
            for previous in fixed[:remaining]:
                diagnostics.append(Diagnostic(
                    code='overlapping_events', message='Two scheduled events overlap',
                    metadata={'event_ids': [previous.id, row.id], **interval_json(
                        max(row.start_at, window.start_at), min(previous.end_at, row.end_at, window.end_at),
                    )},
                ))
            fixed.append(row)

    free: list[Interval] = []
    unknown: list[Interval] = []
    active: Counter = Counter()
    for start, end in pairwise(sorted(changes)):
        active.update(changes[start])
        if active['busy']:
            continue
        segments = free if active['free'] and not active['unknown'] else unknown
        if segments and segments[-1].end_at == start:
            start = segments.pop().start_at
        segments.append(Interval(start_at=start, end_at=end))
    return free, unknown, diagnostics
