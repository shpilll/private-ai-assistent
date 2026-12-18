"""Owner-only calendar writes and transaction-neutral calendar reads."""

from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.db.models import Category
from app.db.records import InvalidReference, RecordMissing
from app.knowledge.service import acquire_core_lock, resource_etag
from app.policy import ExecutionContext, Origin
from app.scheduling.calendar import capacity_for_day, day_window, interval_json, local_dates, open_event_cutoff
from app.scheduling.models import Availability, Event, SchedulingSettings
from app.scheduling.schemas import (
    AvailabilityBatch, AvailabilityPatch, AvailabilityView, CalendarDay, Diagnostic, EventInput, EventPatch,
    EventView, FullDayAvailability, Interval, SettingsPatch, SettingsView,
)


_SETTINGS_PATCH = TypeAdapter(SettingsPatch)
_EVENT_PATCH = TypeAdapter(EventPatch)
_AVAILABILITY_PATCH = TypeAdapter(AvailabilityPatch)


def _owner(context: ExecutionContext) -> None:
    if not isinstance(context, ExecutionContext) or context.origin is not Origin.OWNER_HTTP:
        raise HTTPException(403, 'Owner execution is required')


def _confirm(row, if_match: str | None) -> None:
    if if_match is None:
        raise HTTPException(428, 'Supply the current strong ETag in If-Match')
    if if_match != resource_etag(row):
        raise HTTPException(412, 'If-Match must be the exact current strong resource ETag')


def _patch_values(adapter: TypeAdapter, data) -> dict:
    try:
        return adapter.validate_python(data)
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_context=False, include_url=False, include_input=False)) from exc


def _change(row, values: dict) -> None:
    changed = {key: value for key, value in values.items() if getattr(row, key) != value}
    for key, value in changed.items():
        setattr(row, key, value)
    if changed:
        row.version += 1


def _positive_interval(start_at, end_at) -> None:
    if end_at is not None and start_at >= end_at:
        raise HTTPException(422, 'end_at must be later than start_at')


class ScheduleService:
    def __init__(self, session: Session):
        self.session = session

    @contextmanager
    def _write(self, context: ExecutionContext):
        _owner(context)
        try:
            yield
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise

    def _lock_owner(self, context: ExecutionContext) -> None:
        _owner(context)
        with self.session.no_autoflush:
            acquire_core_lock(self.session)

    def _record(self, model, record_id):
        row = self.session.get(model, record_id, populate_existing=True)
        if row is None:
            raise RecordMissing()
        return row

    def _settings(self) -> SchedulingSettings:
        return self._record(SchedulingSettings, 1)

    def _zone(self, settings: SchedulingSettings) -> ZoneInfo:
        if settings.timezone is None:
            raise HTTPException(409, detail=Diagnostic(
                code='timezone_required', message='Select an IANA timezone in scheduling settings',
            ).model_dump(mode='json'))
        return ZoneInfo(settings.timezone)

    def get_settings(self, *, context: ExecutionContext) -> tuple[SettingsView, str]:
        _owner(context)
        row = self._settings()
        return SettingsView.model_validate(row), resource_etag(row)

    def _settings_view(self) -> SettingsView:
        return SettingsView.model_validate(self._settings())

    def update_settings(self, data: SettingsPatch, *, context: ExecutionContext,
                        if_match: str | None) -> tuple[SettingsView, str]:
        with self._write(context):
            self._lock_owner(context)
            row = self._settings()
            _confirm(row, if_match)
            _change(row, _patch_values(_SETTINGS_PATCH, data))
            return SettingsView.model_validate(row), resource_etag(row)

    def _validate_event(self, start_at, end_at, category_id: int | None) -> None:
        _positive_interval(start_at, end_at)
        if category_id is not None and self.session.get(Category, category_id, populate_existing=True) is None:
            raise InvalidReference()

    def create_event(self, data: EventInput, *, context: ExecutionContext) -> tuple[EventView, str]:
        with self._write(context):
            return self.apply_event_create(data, context=context)

    def apply_event_create(self, data: EventInput, *, context: ExecutionContext) -> tuple[EventView, str]:
        """Create an event in the caller's transaction."""
        self._lock_owner(context)
        self._validate_event(data.start_at, data.end_at, data.category_id)
        row = Event(**data.model_dump())
        self.session.add(row)
        self.session.flush()
        return EventView.model_validate(row), resource_etag(row)

    def check_event_create(self, data: EventInput, *, context: ExecutionContext) -> None:
        _owner(context)
        self._validate_event(data.start_at, data.end_at, data.category_id)

    def get_event(self, record_id: int, *, context: ExecutionContext) -> tuple[EventView, str]:
        _owner(context)
        row = self._record(Event, record_id)
        return EventView.model_validate(row), resource_etag(row)

    def update_event(self, record_id: int, data: EventPatch, *, context: ExecutionContext,
                     if_match: str | None) -> tuple[EventView, str]:
        with self._write(context):
            return self.apply_event_update(record_id, data, context=context, if_match=if_match)

    def apply_event_update(self, record_id: int, data: EventPatch, *, context: ExecutionContext,
                           if_match: str | None) -> tuple[EventView, str]:
        """Check and update an event in the caller's transaction."""
        self._lock_owner(context)
        row, values = self._checked_event_changes(record_id, data, if_match)
        _change(row, values)
        self.session.flush()
        return EventView.model_validate(row), resource_etag(row)

    def check_event_update(self, record_id: int, data: EventPatch, *, context: ExecutionContext,
                           if_match: str | None) -> None:
        _owner(context)
        self._checked_event_changes(record_id, data, if_match)

    def _checked_event_changes(self, record_id, data, if_match):
        row = self._record(Event, record_id)
        _confirm(row, if_match)
        values = _patch_values(_EVENT_PATCH, data)
        self._validate_event(values.get('start_at', row.start_at), values.get('end_at', row.end_at),
                             values.get('category_id', row.category_id))
        return row, values

    def cancel_event(self, record_id: int, *, context: ExecutionContext, if_match: str | None) -> None:
        with self._write(context):
            self._lock_owner(context)
            row = self._record(Event, record_id)
            _confirm(row, if_match)
            _change(row, {'status': 'cancelled'})

    def _event_rows(self, start_at, end_at, *, scheduled_only: bool = False, limit: int | None = None,
                    open_ended_since: datetime | None = None) -> list[Event]:
        if open_ended_since is None:
            open_ended_since = start_at
        items = select(Event).where(
            Event.start_at < end_at,
            or_(Event.end_at > start_at, and_(Event.end_at.is_(None), Event.start_at >= open_ended_since)),
        )
        if scheduled_only:
            items = items.where(Event.status == 'scheduled')
        return list(self.session.scalars(
            items.order_by(Event.start_at, Event.id).limit(limit).execution_options(populate_existing=True),
        ))

    def _availability_rows(self, start_at, end_at) -> list[Availability]:
        return list(self.session.scalars(
            select(Availability).where(Availability.start_at < end_at, Availability.end_at > start_at)
            .order_by(Availability.start_at, Availability.id).execution_options(populate_existing=True),
        ))

    def _assert_compatible(self, candidates: list[Availability], *, replacing_id: int | None = None):
        existing = self._availability_rows(min(row.start_at for row in candidates), max(row.end_at for row in candidates))
        checked = [(row, {'id': row.id, 'state': row.state}) for row in existing if row.id != replacing_id]
        for index, row in enumerate(candidates):
            current = {'id': replacing_id, 'state': row.state} if replacing_id is not None else {
                'entry_index': index, 'state': row.state,
            }
            for previous, other in checked:
                overlap_start = max(previous.start_at, row.start_at)
                overlap_end = min(previous.end_at, row.end_at)
                if previous.state != row.state and overlap_start < overlap_end:
                    diagnostic = Diagnostic(
                        code='availability_conflict', message='Overlapping availability has different states',
                        metadata={**interval_json(overlap_start, overlap_end), 'entries': [other, current]},
                    )
                    raise HTTPException(409, detail={
                        'code': diagnostic.code, 'diagnostics': [diagnostic.model_dump(mode='json')],
                    })
            checked.append((row, current))

    def create_availability(self, batch: AvailabilityBatch, *, context: ExecutionContext) -> list[AvailabilityView]:
        with self._write(context):
            return self.apply_availability_create(batch, context=context)

    def apply_availability_create(self, batch: AvailabilityBatch, *, context: ExecutionContext) -> list[AvailabilityView]:
        """Create the ordered availability entries in the caller's transaction."""
        self._lock_owner(context)
        rows = self._availability_candidates(batch)
        self.session.add_all(rows)
        self.session.flush()
        return [AvailabilityView.model_validate(row) for row in rows]

    def check_availability_create(self, batch: AvailabilityBatch, *, context: ExecutionContext) -> None:
        _owner(context)
        self._availability_candidates(batch)

    def _availability_candidates(self, batch):
        zone = None
        rows = []
        for entry in batch.entries:
            if isinstance(entry, FullDayAvailability):
                if zone is None:
                    zone = self._zone(self._settings())
                window = day_window(entry.local_date, zone)
                row = Availability(state=entry.state, local_date=entry.local_date, timezone=zone.key,
                                   start_at=window.start_at, end_at=window.end_at)
            else:
                row = Availability(state=entry.state, start_at=entry.start_at, end_at=entry.end_at)
            rows.append(row)
        self._assert_compatible(rows)
        return rows

    def get_availability(self, record_id: int, *, context: ExecutionContext) -> tuple[AvailabilityView, str]:
        _owner(context)
        row = self._record(Availability, record_id)
        return AvailabilityView.model_validate(row), resource_etag(row)

    def _availability_changes(self, row: Availability, values: AvailabilityPatch) -> dict:
        changes = {'state': values.get('state', row.state)}
        timed = {'start_at', 'end_at'} & values.keys()
        if 'local_date' in values:
            if timed:
                raise HTTPException(422, 'Use a local_date or start_at and end_at')
            zone = self._zone(self._settings())
            window = day_window(values['local_date'], zone)
            changes.update(start_at=window.start_at, end_at=window.end_at,
                           local_date=values['local_date'], timezone=zone.key)
        elif timed:
            if row.local_date is not None and len(timed) != 2:
                raise HTTPException(422, 'Supply both timestamps to replace a full-day entry with a timed interval')
            changes.update(start_at=values.get('start_at', row.start_at), end_at=values.get('end_at', row.end_at),
                           local_date=None, timezone=None)
        return changes

    def update_availability(self, record_id: int, data: AvailabilityPatch, *, context: ExecutionContext,
                            if_match: str | None) -> tuple[AvailabilityView, str]:
        with self._write(context):
            return self.apply_availability_update(record_id, data, context=context, if_match=if_match)

    def apply_availability_update(self, record_id: int, data: AvailabilityPatch, *, context: ExecutionContext,
                                  if_match: str | None) -> tuple[AvailabilityView, str]:
        """Check and update an availability entry in the caller's transaction."""
        self._lock_owner(context)
        row, values = self._checked_availability_changes(record_id, data, if_match)
        _change(row, values)
        self.session.flush()
        return AvailabilityView.model_validate(row), resource_etag(row)

    def check_availability_update(self, record_id: int, data: AvailabilityPatch, *, context: ExecutionContext,
                                  if_match: str | None) -> None:
        _owner(context)
        self._checked_availability_changes(record_id, data, if_match)

    def _checked_availability_changes(self, record_id, data, if_match):
        row = self._record(Availability, record_id)
        _confirm(row, if_match)
        values = self._availability_changes(row, _patch_values(_AVAILABILITY_PATCH, data))
        start_at, end_at = values.get('start_at', row.start_at), values.get('end_at', row.end_at)
        _positive_interval(start_at, end_at)
        self._assert_compatible([Availability(state=values['state'], start_at=start_at, end_at=end_at)],
                                replacing_id=row.id)
        return row, values

    def delete_availability(self, record_id: int, *, context: ExecutionContext, if_match: str | None) -> None:
        with self._write(context):
            self._lock_owner(context)
            row = self._record(Availability, record_id)
            _confirm(row, if_match)
            self.session.delete(row)

    def _range(self, start: date, end: date) -> tuple[list[date], list[Interval], SchedulingSettings, ZoneInfo]:
        days = local_dates(start, end)
        # Read all inputs before another owner mutation can change the snapshot.
        # A caller that also writes acquires the exclusive core lock first.
        with self.session.no_autoflush:
            acquire_core_lock(self.session, shared=True)
        settings = self._settings()
        zone = self._zone(settings)
        return days, [day_window(day, zone) for day in days], settings, zone

    def list_events(self, start: date, end: date, *, context: ExecutionContext) -> list[EventView]:
        _owner(context)
        _, windows, _, _ = self._range(start, end)
        return [EventView.model_validate(row) for row in self._event_rows(windows[0].start_at, windows[-1].end_at)]

    def read_events(self, window: Interval, *, context: ExecutionContext, limit: int):
        """Return a bounded ordered page of schedule records with their resource tags."""
        _owner(context)
        rows = self._event_rows(window.start_at, window.end_at, limit=limit)
        return [(EventView.model_validate(row), resource_etag(row)) for row in rows]

    def has_preceding_open_event(self, start_at: datetime, *, context: ExecutionContext) -> bool:
        """Check whether an unresolved scheduled event started before the requested interval."""
        _owner(context)
        query = select(Event.id).where(Event.status == 'scheduled', Event.end_at.is_(None), Event.start_at < start_at)
        return bool(self.session.scalar(select(query.exists())))

    def read_capacity(self, window: Interval, *, context: ExecutionContext, diagnostic_limit: int,
                      exact_zone: ZoneInfo | None = None):
        """Calculate capacity using the complete geometry inside the requested window."""
        _owner(context)
        acquire_core_lock(self.session, shared=True)
        open_ended_since = None
        open_event_end = None
        if exact_zone is not None:
            # The next local midnight is at most 24 wall hours after the start.
            # Two UTC offsets each have magnitude below 24 hours, so a preceding
            # open event more than 72 real hours back cannot extend into this window.
            lookback = min(timedelta(days=3), window.start_at - datetime.min.replace(tzinfo=UTC))
            open_ended_since = window.start_at - lookback
            open_event_end = partial(open_event_cutoff, window_start=window.start_at, zone=exact_zone)
        events = [EventView.model_validate(row) for row in
                  self._event_rows(window.start_at, window.end_at, scheduled_only=True,
                                   open_ended_since=open_ended_since)]
        rows = self._availability_rows(window.start_at, window.end_at)
        availability = [AvailabilityView.model_validate(row) for row in rows]
        free, unknown, diagnostics = capacity_for_day(window, events, availability, diagnostic_limit=diagnostic_limit,
                                                      open_event_end=open_event_end)
        return rows, free, unknown, diagnostics

    def list_availability(self, start: date, end: date, *, context: ExecutionContext) -> list[AvailabilityView]:
        _owner(context)
        _, windows, _, _ = self._range(start, end)
        return [AvailabilityView.model_validate(row) for row in
                self._availability_rows(windows[0].start_at, windows[-1].end_at)]

    def calendar_day(self, local_date: date, *, context: ExecutionContext,
                     diagnostic_limit: int | None = None) -> CalendarDay:
        return self.calendar_days(local_date, local_date, context=context, diagnostic_limit=diagnostic_limit)[0]

    def calendar_days(self, start: date, end: date, *, context: ExecutionContext,
                      diagnostic_limit: int | None = None) -> list[CalendarDay]:
        _owner(context)
        return self._calendar_days(start, end, diagnostic_limit=diagnostic_limit)

    def _calendar_days(self, start: date, end: date, *, diagnostic_limit: int | None = None) -> list[CalendarDay]:
        days, windows, settings, zone = self._range(start, end)
        settings_view = SettingsView.model_validate(settings)
        events = [EventView.model_validate(row) for row in
                  self._event_rows(windows[0].start_at, windows[-1].end_at, scheduled_only=True)]
        availability = [AvailabilityView.model_validate(row) for row in
                        self._availability_rows(windows[0].start_at, windows[-1].end_at)]
        calendars = []
        for day, window in zip(days, windows, strict=True):
            day_events = [row for row in events if row.start_at < window.end_at and (
                row.end_at > window.start_at if row.end_at is not None else row.start_at >= window.start_at
            )]
            day_availability = [row for row in availability if row.start_at < window.end_at and row.end_at > window.start_at]
            free, unknown, diagnostics = capacity_for_day(window, day_events, day_availability,
                                                          diagnostic_limit=diagnostic_limit)
            calendars.append(CalendarDay(
                local_date=day, timezone=zone.key, window=window, free=free, unknown=unknown,
                events=day_events, availability=day_availability, diagnostics=diagnostics, settings=settings_view,
            ))
        return calendars
