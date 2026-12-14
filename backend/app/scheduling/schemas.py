"""Scheduling input validation and calendar snapshots."""

from datetime import UTC, date, datetime
import re
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AfterValidator, AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, model_validator
from typing_extensions import TypedDict

from app.knowledge.schemas import LinkId, Title


_TIMESTAMP = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}'
                        r'(?:\.[0-9]{1,6})?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})')
_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')


def _absolute_timestamp(value):
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value) or value.endswith('-00:00'):
        raise ValueError('Use an RFC3339 timestamp with a known offset, including seconds')
    return value


def _utc(value: datetime) -> datetime:
    try:
        return value.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError('Timestamp is outside the UTC datetime range') from exc


def _date_only(value):
    if type(value) is date or isinstance(value, str) and _DATE.fullmatch(value):
        return value
    raise ValueError('Use a date in YYYY-MM-DD format')


def _iana_zone(value: str) -> str:
    if value in {'localtime', 'posixrules'} or value.startswith(('posix/', 'right/')):
        raise ValueError('Use an IANA timezone name')
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError('Use an IANA timezone name') from exc
    return value


UtcTimestamp = Annotated[AwareDatetime, BeforeValidator(_absolute_timestamp), AfterValidator(_utc)]
LocalDate = Annotated[date, BeforeValidator(_date_only)]
IanaZone = Annotated[str, Field(min_length=1, max_length=255), AfterValidator(_iana_zone)]
PositiveMinutes = Annotated[int, Field(strict=True, gt=0, le=2147483647)]
ReserveMinutes = Annotated[int, Field(strict=True, ge=0, le=2147483647)]
EventStatus = Literal['scheduled', 'cancelled']
AvailabilityState = Literal['free', 'busy', 'unknown']


class SettingsPatch(TypedDict, total=False):
    __pydantic_config__ = ConfigDict(extra='forbid')
    timezone: IanaZone | None
    daily_limit_minutes: PositiveMinutes | None
    reserve_minutes: ReserveMinutes | None


class SettingsView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    timezone: str | None
    daily_limit_minutes: int | None
    reserve_minutes: int | None
    version: int


class EventInput(BaseModel):
    model_config = ConfigDict(extra='forbid', from_attributes=True)

    title: Title
    description: str = ''
    category_id: LinkId | None = None
    start_at: UtcTimestamp
    end_at: UtcTimestamp | None = None
    status: EventStatus = 'scheduled'


class EventPatch(TypedDict, total=False):
    __pydantic_config__ = ConfigDict(extra='forbid')
    title: Title
    description: str
    category_id: LinkId | None
    start_at: UtcTimestamp
    end_at: UtcTimestamp | None
    status: EventStatus


class EventView(EventInput):
    id: int
    source: Literal['owner_direct']
    version: int


class Interval(BaseModel):
    start_at: UtcTimestamp
    end_at: UtcTimestamp


    @model_validator(mode='after')
    def positive_duration(self):
        if self.start_at >= self.end_at:
            raise ValueError('end_at must be later than start_at')
        return self


class TimedAvailability(Interval):
    model_config = ConfigDict(extra='forbid')

    state: AvailabilityState


class FullDayAvailability(BaseModel):
    model_config = ConfigDict(extra='forbid')

    state: AvailabilityState
    local_date: LocalDate


class AvailabilityBatch(BaseModel):
    model_config = ConfigDict(extra='forbid')

    entries: Annotated[list[TimedAvailability | FullDayAvailability], Field(min_length=1, max_length=200)]


class AvailabilityPatch(TypedDict, total=False):
    __pydantic_config__ = ConfigDict(extra='forbid')
    state: AvailabilityState
    start_at: UtcTimestamp
    end_at: UtcTimestamp
    local_date: LocalDate


class AvailabilityView(Interval):
    model_config = ConfigDict(from_attributes=True)

    id: int
    state: AvailabilityState
    local_date: date | None
    timezone: str | None
    version: int


class Diagnostic(BaseModel):
    code: str
    message: str
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class CalendarDay(BaseModel):
    local_date: date
    timezone: str
    window: Interval
    free: list[Interval]
    unknown: list[Interval]
    events: list[EventView]
    availability: list[AvailabilityView]
    diagnostics: list[Diagnostic]
    settings: SettingsView
